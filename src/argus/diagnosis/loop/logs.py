"""LOGS step of the sweep: the errors in the app's own logs (read-only, no LLM).

Some faults leave every Kubernetes object looking healthy and show only in what the app writes: a
refused login, a bad config value, a full disk, a dependency that refuses connections. M1 sends these as
log signals, but in live runs it sends nothing, so with ARGUS_M2_SWEEP_LOGS on the sweep reads them.

What it reads: one pod per workload, the worst one. A container that crashed in the last few minutes
gives its crashed run (`--previous`), whose last lines say why it died; any other pod gives its last
LOG_TAIL lines from the last LOG_SINCE. Workloads with a problem now go first, at most MAX_LOG_READS
reads. A pod that never ran (a bad image, no node) has no logs and is skipped. When the crashed run's
logs are gone (the container was removed, as it is soon after a crash loop restarts it), the run now
is read instead: in a crash loop its lines say the same thing, a moment later. That read is one more.

What is no log line: the kubelet's own answer when it cannot give a container's logs ("unable to
retrieve container logs for containerd://..."), which comes back as the read's output, as if the app
had written it. It says nothing about the app, so it is dropped; a read with nothing else gave no logs.

What counts as an error: a line logged at error level or worse, the way loggers write it (ERROR, ERR,
ERRO, fail:, <error>, level=error, "level":50, E1214 ...), or a line that names a failure ("connection
refused", "no space left on device", "authentication failed", "failed to" ...). A line logged at info,
debug or trace level must name a specific failure: a generic word ("unavailable", "failed to", "cannot")
there is the app describing itself, as MongoDB's start-up notice "Implicit TCP FastOpen unavailable" is,
and counts only at warning level or on a line with no level. A stack frame is never an error, even when
a function in it is called Panic: the line that says why the process died is kept. Lines that differ
only in numbers, ids or quoted values are one error, counted. Each workload gets one line: its
worst error (fatal before error, a named failure before a bare level, the earliest first), how often and
how recently it was logged, and a second error if there is one.

Now or past: an error logged in the last LOG_NOW_S seconds is happening now, so it makes its workload a
suspect like any other problem now; an older one is past only. A crashed run's errors count as now while
its workload is unhealthy now. Among workloads, a fatal error comes before an error, since a process
that died is a cause more often than a symptom. Then the one whose errors started first comes first: a
failure spreads from where it starts to the callers that wait on it. The cluster's own lines about a
workload (a crash, pods not ready) come before its log lines.

Every kept line goes through prompts.clean before it is stored: secrets, tokens, passwords in URLs and
IP addresses are redacted, and the line is cut short. The app's own addresses are named first: a
Service's cluster IP or a pod's IP becomes that Service's or workload's name, so "dial tcp
10.96.0.20:27017: connection refused" says who could not be reached (mongodb-geo:27017), and the
adapter can follow it from the caller to the service it names. M2 keeps no raw log text, but SREGym's
run log (integrations/sregym) keeps the first 2000 characters of every read's output, logs included.
"""

import json
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime

from argus.diagnosis.loop.sweep import (
    CRASH_WINDOW_S,
    MESSAGE_CHARS,
    Finding,
    SweepReport,
    _age,
    _ago,
    _by_owner,
    _Pod,
    _pod_rank,
)
from argus.diagnosis.ports.base import ReadExecutor, guarded_run
from argus.diagnosis.prompts import clean

CURRENT = "kubectl logs {pod} -n {ns} -c {container} --tail={tail} --since={since} --timestamps"
PREVIOUS = "kubectl logs {pod} -n {ns} -c {container} --previous --tail={tail} --timestamps"
LOG_TAIL = 200  # lines per read
LOG_SINCE = "10m"  # how far back a running container's logs are read
LOG_NOW_S = 120  # an error logged this recently is happening now
MAX_LOG_READS = 30  # one read per workload, problems first
ERRORS_SHOWN = 2  # distinct errors in one workload's line
ERROR_CHARS = 120  # each error's text in that line
CLEAN_CHARS = 2000  # a log line is cleaned whole (up to this), then cut: a cut can't split a secret

# Levels as loggers write them: ERRO and FATA (logrus), ERR, FTL and PNC (zerolog), fail and crit (.NET).
FATAL_LEVELS = {"fatal", "fata", "ftl", "panic", "pani", "pnc", "dpanic"}
ERROR_LEVELS = {"error", "erro", "err", "eror", "fail", "critical", "crit", "severe", "alert", "emerg"}
WARN_LEVELS = {"warn", "warning", "wrn"}
# info and below: the app describing itself, so only a specific failure named there counts
QUIET_LEVELS = {"info", "inf", "notice", "debug", "dbg", "debu", "trace", "trc", "trac"}
OTHER_LEVELS = WARN_LEVELS | QUIET_LEVELS
# glog, Ruby and MongoDB write one letter: F and E are errors, W a warning, I and D quiet
LETTER_LEVELS = {"F": "fatal", "E": "error", "W": "other", "I": "quiet", "D": "quiet"}
MONGO_DEBUG = re.compile(r"d[1-5]")  # MongoDB's debug levels D1 to D5

# What `kubectl logs --timestamps` puts before each line: 2026-12-14T09:59:50.123456789Z
STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\s?")
APP_STAMP = re.compile(
    r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]?\s*"
)
TIME_FIELD = re.compile(r'^time="[^"]*"\s*')  # logrus's text format starts with its own time
GLOG = re.compile(r"^([IWEF])\d{4} \d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+\S+:\d+\]\s*")  # E1214 10:00:00.1 1 a.go:5]
RUBY = re.compile(r"^([DIWEF]), \[[^\]]*\]\s+\w+ -- [^:]*:\s*")  # E, [2026-12-14T10:00:00 #1] ERROR -- :
# MongoDB's text format (before 4.4), after its own time: "I  NETWORK  [main] ..." or "D1 COMMAND [conn1] ..."
MONGO_TEXT = re.compile(r"^([FEWID][1-5]?)\s+[A-Z_]+\s+\[[^\]]*\]\s*")
LEVEL_NAMES = "|".join(sorted(FATAL_LEVELS | ERROR_LEVELS | OTHER_LEVELS, key=len, reverse=True))
# level=error, "severity": "ERROR", lvl=50; a level word or pino's two digits, so "water level: 5" is no level
LEVEL_FIELD = re.compile(
    rf"(?i)(?<![\w.])(?:level|lvl|severity|loglevel)\s*[=:]\s*[\"']?({LEVEL_NAMES}|\d{{2}})(?![\w-])"
)
LEVEL_WORD = re.compile(rf"(?i)(?<![\w.-])({LEVEL_NAMES})(?![\w-])")
HEAD = 40  # loggers write the level near the start; a level word further on is part of the message
JSON_LEVELS = ("level", "lvl", "severity", "levelname", "loglevel", "log.level", "s")
JSON_MESSAGES = ("msg", "message", "log", "text")
JSON_ERRORS = ("error", "err", "exception", "error.message")

# With no level: a line that says it failed.
FATAL_TEXT = re.compile(r"(?i)(?<![\w-])(?:panic|fatal)(?![\w-])")
ERROR_TEXT = re.compile(r"(?i)(?<![\w-])(?:error|exception)(?![\w-])")
ERROR_NAME = re.compile(r"\b[A-Z]\w*(?:Error|Exception)\b")  # ValueError, java.net.ConnectException
NO_ERROR = re.compile(r"(?i)(?<![\w-])(?:error|err)\s*[=:]\s*(?:<nil>|nil|null|none|\"\"|'')")
# A stack frame: a qualified function call with its arguments (Go, Java), or a source file and line (Go's
# "/app/main.go:42 +0x1d", Python's 'File "/app/x.py", line 3'). Its words are names, not what happened.
FRAME = re.compile(
    r"^(?:at\s+)?[\w$-]+(?:[./](?:\(\*?[\w$]+\)|[\w$<>-]+))+\([^()]*\)(?:\s+\+0x[0-9a-f]+)?$"
    r"|^/?[\w./-]+\.(?:go|java|py|rb|js|ts|cs):\d+(?:\s+\+0x[0-9a-f]+)?$"
    r"|^File \"[^\"]+\", line \d+"
)
# A failure named in words: at warning level or with no level, any of these; at info level and below,
# only one not in GENERIC_FAILURES.
FAILURES = (
    # the network: a dependency that is down, unreachable or too slow
    "connection refused",
    "connection reset",
    "broken pipe",
    "no route to host",
    "network is unreachable",
    "no such host",
    "name resolution",
    "server misbehaving",
    "i/o timeout",
    "timed out",
    "deadline exceeded",
    "unavailable",
    # access: a refused login or a missing permission
    "not authorized",
    "unauthorized",
    "authentication failed",
    "authentication required",
    "auth failed",
    "access denied",
    "permission denied",
    "invalid credentials",
    "invalid password",
    # the disk, memory and files
    "no space left on device",
    "read-only file system",
    "disk quota exceeded",
    "out of memory",
    "cannot allocate memory",
    "too many open files",
    # certificates
    "x509",
    "certificate has expired",
    "unknown authority",
    # anything else the app says it could not do
    "failed to",
    "unable to",
    "could not",
    "cannot",
    "can't",
)
# Too general to count on a line logged at info level or below: an app says them about itself in passing.
GENERIC_FAILURES = ("unavailable", "failed to", "unable to", "could not", "cannot", "can't")


def _phrases(phrases) -> re.Pattern:
    return re.compile(r"(?i)(?<![\w-])(?:" + "|".join(re.escape(p) for p in phrases) + r")(?![\w-])")


FAILURE = _phrases(FAILURES)
SPECIFIC_FAILURE = _phrases(p for p in FAILURES if p not in GENERIC_FAILURES)
# What varies between lines of one error: quoted values, long hex ids and numbers.
VARYING = re.compile(r"\"[^\"]*\"|'[^']*'|\b[0-9a-f]{8,}\b|\d+", re.IGNORECASE)
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")  # the addresses prompts.clean redacts
# The kubelet's answer in place of logs it cannot give, a whole line: the container is gone, or its log file.
NO_LOGS = re.compile(
    r"^(?:unable to retrieve container logs for \S+://\S+"
    r'|failed to try resolving symlinks in path "/var/log/pods/[^"]*": .*)$'
)


@dataclass
class LogError:
    """One distinct error in a read's output."""

    level: str  # fatal or error
    named: bool  # it names a failure ("connection refused"), not just a level
    text: str  # its latest line: cleaned and cut short
    count: int
    first_s: float | None  # how long ago its first and its latest line were logged
    last_s: float | None


@dataclass
class _LogRead:
    workload: str
    command: str
    crashed: bool  # the run that crashed (--previous), not the one running now
    crashed_s: float | None  # when that run ended
    instead: str = ""  # a crashed run's read whose logs are gone gives way to this one: the run now


def log_findings(
    reads: ReadExecutor,
    namespace: str,
    pods: list[_Pod],
    found: list[Finding],
    report: SweepReport,
    ip_names: dict[str, str] | None = None,
) -> list[Finding]:
    """Read each workload's logs, problems first, and turn their errors into one finding per workload.
    `found`: the sweep's other findings, whose problems now decide the order. `ip_names`: the app's
    own addresses and whose they are. Each read is noted in the report; a failed one is skipped."""
    ranks: dict[str, int] = {}
    for f in found:
        if f.now:
            ranks[f.component] = min(ranks.get(f.component, f.rank), f.rank)
    made: list[tuple[float, Finding]] = []
    for read in plan(pods, ranks, namespace):
        output = _read_text(reads, read.command, report)
        if output is None and read.instead:  # the crashed run's logs are gone: the run now has its lines
            read = replace(read, command=read.instead, crashed=False, crashed_s=None, instead="")
            output = _read_text(reads, read.command, report)
        errors = error_lines(output, report.at, ip_names) if output is not None else []
        if output is not None:
            report.logs_read.add(read.workload)
        if errors:
            made.append(_finding(read, errors, read.workload in ranks))
    made.sort(key=lambda pair: (pair[1].rank, -pair[0]))  # within a rank, the earliest errors first
    return [f for _, f in made]


def plan(pods: list[_Pod], ranks: dict[str, int], namespace: str) -> list[_LogRead]:
    """One read per workload with a pod that has run: that pod's crashed run when one of its containers
    crashed in the last CRASH_WINDOW_S, else its recent lines. `ranks`: workloads with a problem now and
    how bad it is; they go first, worst first. Then crashes, then by name; at most MAX_LOG_READS. A
    crashed run's read carries the read of the run now, made only if the crashed run has no logs."""
    planned: list[_LogRead] = []
    for workload, group in _by_owner(pods).items():
        ran = [p for p in group if p.ran and p.containers]
        if not ran:
            continue  # never started: no logs to read
        pod = min(ran, key=_worst_pod)
        crashed = (
            bool(pod.restarted) and pod.last_restart_s is not None and pod.last_restart_s <= CRASH_WINDOW_S
        )
        command = (PREVIOUS if crashed else CURRENT).format(
            pod=pod.name,
            ns=namespace,
            container=pod.restarted if crashed else pod.containers[0],
            tail=LOG_TAIL,
            since=LOG_SINCE,
        )
        instead = ""
        if crashed:
            instead = CURRENT.format(
                pod=pod.name, ns=namespace, container=pod.restarted, tail=LOG_TAIL, since=LOG_SINCE
            )
        planned.append(_LogRead(workload, command, crashed, pod.last_restart_s, instead))
    planned.sort(key=lambda r: (ranks.get(r.workload, math.inf), not r.crashed, r.workload))
    return planned[:MAX_LOG_READS]


def _worst_pod(pod: _Pod) -> tuple:
    """A pod with a problem first (the worst), then the one that restarted last, then by name."""
    restarted = pod.last_restart_s if pod.last_restart_s is not None else math.inf
    return (pod.problem is None, _pod_rank(pod.problem), restarted, pod.name)


def _read_text(reads: ReadExecutor, command: str, report: SweepReport) -> str | None:
    """One log read's output, without the kubelet's answers in place of logs; None when it failed or
    gave no logs. The read is noted in the report either way."""
    result = guarded_run(reads, command)
    note, output = "", result.output if result.ok else None
    if not result.ok:
        first = result.output.strip().splitlines()[0] if result.output.strip() else "failed"
        note = clean(first, MESSAGE_CHARS)
    else:
        lines = result.output.splitlines()
        kept = [line for line in lines if not _no_logs(line)]
        if len(kept) < len(lines):
            output = "\n".join(kept) + "\n"
            if not any(line.strip() for line in kept):
                notice = next(line for line in lines if _no_logs(line))
                note, output = clean(f"no logs: {_body(notice)}", MESSAGE_CHARS), None
    report.reads.append({"what": "logs", "command": command, "ok": output is not None, "note": note})
    return output


def _body(line: str) -> str:
    """A line without the time `kubectl logs --timestamps` put before it."""
    return STAMP.sub("", line.strip(), count=1)


def _no_logs(line: str) -> bool:
    return bool(NO_LOGS.match(_body(line)))


def _finding(read: _LogRead, errors: list[LogError], unhealthy: bool) -> tuple[float, Finding]:
    """The workload's line, and how long ago the errors it shows started."""
    if read.crashed:
        shown, now = errors[:ERRORS_SHOWN], unhealthy
        listed = _listed(shown, when=False)  # all from the one run that crashed
        text = f"logged before its last crash: {listed}"
        if not now:
            text = f"past only: logged before a crash {_ago(read.crashed_s)} ago: {listed}"
    else:
        recent = [e for e in errors if e.last_s is not None and e.last_s <= LOG_NOW_S]
        now = bool(recent)
        shown = (recent or errors)[:ERRORS_SHOWN]
        text = f"{_kind(shown[0])} in its logs now: {_listed(shown)}"
        if not now:  # each error says when it was last logged
            text = f"past only: {_kind(shown[0])} in its logs: {_listed(shown)}"
    fatal = shown[0].level == "fatal"
    rank = (10 if fatal else 11) if now else 23
    started = max(e.first_s or 0.0 for e in shown)
    finding = Finding(read.workload, "log_fatal" if fatal else "log_error", text, now, rank)
    if now and not read.crashed:  # when the errors logged now began, and the latest one
        finding.started_s = max(e.first_s for e in recent if e.first_s is not None)
        finding.last_s = min(e.last_s for e in recent if e.last_s is not None)
    return started, finding


def _kind(error: LogError) -> str:
    return "fatal error" if error.level == "fatal" else "error"


def _listed(errors: list[LogError], when: bool = True) -> str:
    """ "dial tcp mongodb-geo:27017: connection refused (x37, last 12s ago); also: ..." """
    parts = []
    for e in errors:
        detail = f"x{e.count}" + (f", last {_ago(e.last_s)} ago" if when and e.last_s is not None else "")
        parts.append(f"{e.text} ({detail})")
    return "; also: ".join(parts)


# ---------- reading the lines ----------


def error_lines(output: str, now: datetime, ip_names: dict[str, str] | None = None) -> list[LogError]:
    """The distinct errors in one log read, worst first: fatal before error, a named failure before a
    bare level, then the one that started first. Lines of one error differ only in what VARYING matches."""
    groups: dict[str, LogError] = {}
    for raw in output.splitlines():
        line = error_line(raw, now, ip_names)
        if line is None:
            continue
        key = VARYING.sub("#", line.text.lower())
        group = groups.get(key)
        if group is None:
            groups[key] = line
            continue
        group.count += 1
        group.text = line.text  # the latest wording
        group.named = group.named or line.named
        if line.level == "fatal":
            group.level = "fatal"
        if line.last_s is not None:  # kubectl prints lines oldest first: this one is the latest
            group.last_s = line.last_s
            group.first_s = line.last_s if group.first_s is None else group.first_s
    return sorted(groups.values(), key=_worst_error)


def _worst_error(e: LogError) -> tuple:
    return (e.level != "fatal", not e.named, -(e.first_s if e.first_s is not None else 0.0))


def error_line(raw: str, now: datetime, ip_names: dict[str, str] | None = None) -> LogError | None:
    """One line of `kubectl logs --timestamps` as an error, or None when it is not one. `ip_names`:
    the app's own addresses, shown by name; every other address is redacted."""
    stamp = STAMP.match(raw)
    age = _age(stamp.group(1), now) if stamp else None
    level, message = parsed((raw[stamp.end() :] if stamp else raw).strip())
    message = message.strip()
    if not message or FRAME.match(message):
        return None
    if ip_names:
        message = IPV4.sub(lambda m: ip_names.get(m.group(0), m.group(0)), message)
    named = FAILURE.search(message) is not None
    if not level:
        plain = NO_ERROR.sub("", message)  # "err=<nil>" says there was no error
        if FATAL_TEXT.search(plain):
            level = "fatal"
        elif ERROR_TEXT.search(plain) or ERROR_NAME.search(plain) or named:
            level = "error"
        else:
            return None
    elif level in ("other", "quiet"):
        if not named:
            return None  # an info or warning line that names no failure
        if level == "quiet" and not SPECIFIC_FAILURE.search(message):
            return None  # an info line with only a generic word: the app describing itself
        level = "error"
    return LogError(level, named, _cut(clean(message, CLEAN_CHARS)), 1, age, age)


def parsed(body: str) -> tuple[str, str]:
    """(level, message) of one log line. The level is fatal, error, other (a warning) or quiet (info and
    below), or "" when the line has none; the message is the line without its own time, or a JSON line's
    message and error."""
    if body.startswith("{"):
        record = _json_line(body)
        if record is not None:
            return record
    for pattern in (GLOG, RUBY):
        match = pattern.match(body)
        if match:
            return _level(match.group(1)), body[match.end() :]
    body = TIME_FIELD.sub("", APP_STAMP.sub("", body, count=1), count=1)
    mongo = MONGO_TEXT.match(body)
    if mongo:
        return _level(mongo.group(1)), body[mongo.end() :]
    field = LEVEL_FIELD.search(body)
    if field:
        return _level(field.group(1)), body
    word = LEVEL_WORD.search(NO_ERROR.sub("", body)[:HEAD])  # the "err" of "err=<nil>" is no level
    return (_level(word.group(1)) if word else ""), body


def _json_line(body: str) -> tuple[str, str] | None:
    """A JSON log line's level and its message plus error; None when the line isn't a JSON object.
    With no level field, a non-empty error field makes it an error ("error": null does not). Its other
    fields are not shown, unless it is an error with no message at all: then the whole line is, cleaned."""
    try:
        record = json.loads(body)
    except RecursionError:  # nested deeper than Python's limit: no record and nothing to show
        return "", ""
    except ValueError:  # not JSON after all: read as a text line
        return None
    if not isinstance(record, dict):
        return None
    fields = {str(k).lower(): v for k, v in record.items()}
    raw = next((fields[k] for k in JSON_LEVELS if fields.get(k) not in (None, "")), None)
    message = next((str(fields[k]) for k in JSON_MESSAGES if fields.get(k)), "")
    error = next((str(fields[k]) for k in JSON_ERRORS if fields.get(k)), "")
    if error and error not in message:
        message = f"{message}: {error}" if message else error
    level = _level(str(raw)) if raw is not None else ("error" if error else "")
    return level, message or (body if level in ("fatal", "error") else "")


def _level(word: str) -> str:
    """fatal, error, other (a warning or a level not known) or quiet (info and below), from a level
    written as a word, a letter or a number (pino: 60 fatal, 50 error, 40 warn, 30 and below quiet)."""
    word = word.strip().lower()
    if word.isdecimal() and len(word) <= 3:  # "²" passes isdigit but not int; 5000 digits overflow int
        n = int(word)
        return "fatal" if n >= 60 else "error" if n >= 50 else "other" if n >= 40 else "quiet"
    if len(word) == 1:
        return LETTER_LEVELS.get(word.upper(), "other")
    if word in FATAL_LEVELS:
        return "fatal"
    if word in ERROR_LEVELS:
        return "error"
    return "quiet" if word in QUIET_LEVELS or MONGO_DEBUG.fullmatch(word) else "other"


def _cut(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= ERROR_CHARS else one_line[: ERROR_CHARS - 3] + "..."
