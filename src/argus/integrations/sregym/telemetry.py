"""M1's live telemetry under SREGym: traces from Jaeger and error logs from Loki, as contract records.

It uses the same read-only MCP tools SREGym gives every agent (mcp.py). The tools have limits that
shape what is read here:
- Jaeger's get_traces returns only the newest 20 traces that touch a service, so every service is asked
  for, and the traces they share are kept once.
- Loki's get_logs returns only the newest 100 lines of the whole answer, so one loud pod can hide the
  others. The query repeats without the pods already seen until no new pod shows up.
- Loki's lines carry the MCP server's local time with no zone (UTC in SREGym's container, but not when
  the server runs on a laptop). log_time works the zone out.

An error counts as an error here when M2's own log reader says so, so both modules mean the same thing,
and secrets and IP addresses are redacted before anything is stored. A pod repeats one error many
times, and M1 makes a signal of every error record, so only the first line of each distinct error of a
service is kept.

alert_time is when the collection finished. SREGym starts the agent with the fault already live and
gives no alert time. On a busy app the newest 20 traces cover less than a second, so an earlier
alert_time would leave them all outside M1's window.

Not collected yet: pod status and Prometheus metrics.
"""

import ast
import math
import re
import time
from datetime import UTC, datetime, timedelta

from argus.context.sdg import DEFAULT_LOOKBACK
from argus.contracts import LogRecord, Span, SpanKind, TelemetryBatch
from argus.diagnosis.loop.logs import ERROR_LEVELS, FAILURES, FATAL_LEVELS, VARYING, error_line, parsed
from argus.diagnosis.prompts import clean
from argus.integrations.sregym import mcp
from argus.integrations.sregym.runlog import RunLog

BUDGET_S = 120.0  # no new tool call after this long: the run has a time limit of its own
LOG_BUDGET_S = 45.0  # the logs' share. They are read first, so many slow trace calls can't use it up
CALL_TIMEOUT_S = 60.0
TRACE_MINUTES = int(DEFAULT_LOOKBACK.total_seconds() // 60)  # M1 uses no span older than this
LOG_MINUTES = 10  # as far back as M2's own log reads: a crash-looping pod may log only every 5 minutes
MAX_LOG_ROUNDS = 10
# Time zones are a multiple of this away from UTC. A few, like Nepal's, are 15 minutes off that, but steps
# of 15 minutes would make a clock that is 5 minutes behind look like another zone.
ZONE_STEP = timedelta(minutes=30)
CLOCK_SKEW = timedelta(minutes=2)  # how far ahead of ours the server's clock may be
NEAR_UTC = timedelta(minutes=30)  # the time zones closest to UTC are an hour away from it
MESSAGE_CHARS = 300  # enough for a wrapped Go error, whose cause comes last

# Not part of the app: the load generators, which SREGym hides from agents, and Jaeger's own traces.
NOT_THE_APP = re.compile(r"^(?:load-?generator|locust-fetcher|wrk2-job|jaeger(?:-.*)?)$")

# The tools report a failure as ordinary text.
TOOL_FAILURE = re.compile(r"^(?:\[(?:ob|loki)_mcp\] Error|Query failed:)")

# What Loki filters on: every line M2's reader could call an error, and some it won't.
LEVEL_WORDS = "|".join(sorted(FATAL_LEVELS | ERROR_LEVELS))
ERROR_FILTER = (
    rf"(?i)(error|exception|\b({LEVEL_WORDS})\b|{'|'.join(FAILURES)}"
    r"|(level|lvl|severity)\W{1,4}[56]\d\b|\b[ef]\d{4} |^[ef], \[)"
)

LOG_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[([^\]]*)\] (.*)$")
COLOR = re.compile(r"\x1b\[[0-9;]*m")  # terminal colors, which would hide a level word from the reader

# Kubernetes adds random endings to pod names, from letters and digits that can't spell a word.
_RANDOM = "[bcdfghjklmnpqrstvwxz2456789]"
POD_SUFFIX = re.compile(rf"(?:-{_RANDOM}{{6,10}}-{_RANDOM}{{5}}|-\d+|-{_RANDOM}{{5}})$")


def collect_telemetry(app: dict, log: RunLog) -> TelemetryBatch:
    """The app's traces and error logs right now; M4 compresses them, then M1 reads them.

    A source that fails is skipped and logged, so the run goes on with what the other gave.
    """
    tools = _Tools(log)
    tools.budget_s = min(LOG_BUDGET_S, BUDGET_S)
    logs, lines_read = _error_logs(tools, app.get("namespaces") or [app["namespace"]])
    tools.budget_s = BUDGET_S
    spans, services = _traces(tools)
    logs, spans = list(filter(_can_be_written, logs)), list(filter(_can_be_written, spans))
    finished = datetime.now(UTC)
    log.write(
        "telemetry",
        spans=len(spans),
        traces=len({span.trace_id for span in spans}),
        services=services,
        newest_span=max((span.start_time for span in spans), default=None),
        log_records=len(logs),
        log_lines_read=lines_read,
        newest_log=max((record.timestamp for record in logs), default=None),
        failed_calls=tools.failed,
        out_of_time=sorted(tools.out_of_time),
        seconds=round(time.monotonic() - tools.started, 1),
    )
    return TelemetryBatch(
        source="sregym",
        collected_at=finished,
        alert_time=finished,
        records=[record.model_dump(mode="json") for record in [*spans, *logs]],
    )


def _can_be_written(record: LogRecord | Span) -> bool:
    """False for a record with half a character in it (a lone surrogate): it has no UTF-8 form, so it would
    stop M4's compress and the run log."""
    try:
        record.model_dump_json()
    except ValueError:
        return False
    return True


class _Tools:
    """The tool calls of one collection: each is logged, and none starts after the time budget."""

    def __init__(self, log: RunLog) -> None:
        self.log = log
        self.started = time.monotonic()
        self.budget_s = BUDGET_S
        self.failed = 0
        self.out_of_time: set[str] = set()  # the servers with calls left out for lack of time

    def call(self, server: str, tool: str, **arguments) -> str | None:
        """The tool's text, or None when it failed or there was no time left to call it."""
        left = self.budget_s - (time.monotonic() - self.started)
        if left <= 0:
            self.out_of_time.add(server)
            return None
        text, error = None, ""
        before = time.monotonic()
        try:
            text = mcp.call_tool(server, tool, arguments, timeout_s=min(left, CALL_TIMEOUT_S))
            if TOOL_FAILURE.match(text):
                text, error = None, text[:MESSAGE_CHARS]
        except mcp.McpError as exc:
            error = str(exc)[:MESSAGE_CHARS]
        if error:
            self.failed += 1
        self.log.write(
            "telemetry_call",
            server=server,
            tool=tool,
            arguments=arguments,
            ok=not error,
            chars=len(text or ""),
            ms=round((time.monotonic() - before) * 1000),
            error=error,
        )
        return text

    def call_list(self, server: str, tool: str, **arguments) -> list:
        """The same for a tool that prints a Python list, not JSON (SREGym's Jaeger tools): that list, or
        an empty one. literal_eval reads literals only, so it runs nothing from the text."""
        text = self.call(server, tool, **arguments)
        if text is None:
            return []
        try:
            value = ast.literal_eval(text)
            if isinstance(value, list):
                return value
            error = f"expected a list, got {type(value).__name__}"
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError) as exc:
            error = f"unreadable: {type(exc).__name__}"
        self.failed += 1
        self.log.write("telemetry_unreadable", server=server, tool=tool, arguments=arguments, error=error)
        return []


# ---------- traces ----------


def _traces(tools: _Tools) -> tuple[list[Span], list[str]]:
    """The newest spans of every service in Jaeger, each once, and the services asked for."""
    names = tools.call_list("jaeger", "get_services")
    services = sorted(name for name in names if isinstance(name, str) and not NOT_THE_APP.match(name))
    spans: dict[tuple[str, str], Span] = {}
    for service in services:
        for trace in tools.call_list("jaeger", "get_traces", service=service, last_n_minutes=TRACE_MINUTES):
            for span in read_trace(trace):
                spans[(span.trace_id, span.span_id)] = span
    return list(spans.values()), services


def read_trace(trace: dict) -> list[Span]:
    """One Jaeger trace as contract spans. A span it can't read is left out."""
    spans = []
    if not isinstance(trace, dict) or not isinstance(trace.get("spans"), list):
        return spans
    processes = trace.get("processes")
    for raw in trace["spans"]:
        try:
            service = processes[raw["processID"]]["serviceName"]
            if not NOT_THE_APP.match(service):
                spans.append(_span(raw, service))
        except (LookupError, TypeError, AttributeError, ValueError, OverflowError, OSError):
            continue  # pydantic's errors are ValueErrors; a time out of range can be an OSError
    return spans


def _span(raw: dict, service: str) -> Span:
    tags = {tag["key"]: tag["value"] for tag in raw.get("tags") or []}
    status = str(tags.get("otel.status_code", "")).upper()
    if str(tags.get("error", "")).lower() == "true":  # how OpenTracing clients mark a failed span
        status = "ERROR"
    kind = str(tags.get("span.kind", "")).upper()
    return Span(
        service=service,
        trace_id=raw["traceID"],
        span_id=raw["spanID"],
        parent_span_id=_parent(raw),
        operation=clean(raw["operationName"], MESSAGE_CHARS),  # can hold a URL, so a secret too
        span_kind=kind if kind in SpanKind.__members__ else SpanKind.INTERNAL,
        start_time=datetime.fromtimestamp(raw["startTime"] / 1_000_000, UTC),
        duration_ms=raw["duration"] / 1000,
        otel_status_code=status if status in ("OK", "ERROR") else "UNSET",
        http_status_code=_number(tags.get("http.response.status_code", tags.get("http.status_code"))),
        grpc_status_code=_number(tags.get("rpc.grpc.status_code")),
    )


def _parent(raw: dict) -> str | None:
    """The span that made this one: its CHILD_OF reference, else the one it follows from."""
    own = [ref for ref in raw.get("references") or [] if ref.get("traceID") == raw["traceID"]]
    own.sort(key=lambda ref: ref.get("refType") != "CHILD_OF")
    return own[0]["spanID"] if own else None


def _number(value) -> int | None:
    """A status code, which some clients write as text."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


# ---------- logs ----------


def _error_logs(tools: _Tools, namespaces: list[str]) -> tuple[list[LogRecord], int]:
    """Each service's distinct errors, and how many log lines were read to find them."""
    found: list[LogRecord] = []
    seen: set[str] = set()
    lines_read = 0
    for _ in range(MAX_LOG_ROUNDS):
        text = tools.call("loki", "get_logs", query=_query(namespaces, seen), last_n_minutes=LOG_MINUTES)
        now = datetime.now(UTC)
        lines = [match for match in map(LOG_LINE.match, (text or "").split("\n")) if match]
        pods = set()
        for match in lines:
            labels = dict(pair.split("=", 1) for pair in match.group(2).split(", ") if "=" in pair)
            if labels.get("pod"):
                pods.add(labels["pod"])
            record = _log_record(match.group(1), service_of(labels), match.group(3), now)
            if record is not None:
                found.append(record)
        lines_read += len(lines)
        if pods <= seen:  # nothing new: every pod with errors has been read
            break
        seen |= pods
    return _first_of_each(found), lines_read


def _query(namespaces: list[str], seen: set[str]) -> str:
    chosen = f'namespace=~"{"|".join(namespaces)}"'
    if seen:
        chosen += f', pod!~"{"|".join(sorted(seen))}"'
    return f"{{{chosen}}} |~ `{ERROR_FILTER}`"


def service_of(labels: dict[str, str]) -> str:
    """The workload a log line came from: its pod's name without the endings Kubernetes adds. M2 names
    suspects by workload too. The `app` label is only a fallback: a Helm chart may give every pod the same."""
    pod = labels.get("pod", "")
    return POD_SUFFIX.sub("", pod) or labels.get("app") or labels.get("container") or ""


def _log_record(stamp: str, service: str, line: str, now: datetime) -> LogRecord | None:
    """One Loki line as a contract record, or None when it isn't from the app, M2's reader doesn't call it
    an error, or its time is no real time."""
    line = COLOR.sub("", line).strip()
    error = error_line(line, now) if service and not NOT_THE_APP.match(service) else None
    if error is None:
        return None
    try:
        when = log_time(stamp, now)
    except ValueError:
        return None
    # error.text is cut for one line of M2's sweep, which can lose the cause at the end of a long error.
    message = " ".join(clean(parsed(line)[1], 2000).split())
    if len(message) > MESSAGE_CHARS:
        message = message[: MESSAGE_CHARS - 3] + "..."
    severity = "FATAL" if error.level == "fatal" else "ERROR"
    return LogRecord(service=service, severity=severity, message=message, timestamp=when)


def log_time(stamp: str, now: datetime) -> datetime:
    """A Loki line's time in UTC. The stamp has no zone, but the line was logged in the last LOG_MINUTES.
    So a stamp near now is already UTC, even if the server's clock is some minutes off. Any other is moved
    by the only whole number of ZONE_STEPs that brings it there."""
    local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    if abs(local - now) < NEAR_UTC:
        return local
    return local - ZONE_STEP * math.ceil((local - now - CLOCK_SKEW) / ZONE_STEP)


def _first_of_each(records: list[LogRecord]) -> list[LogRecord]:
    """Each service's distinct errors, oldest first: the first line of each. Lines of one error differ
    only in numbers, ids and quoted values, as in M2's sweep."""
    first: dict[tuple[str, str], LogRecord] = {}
    for record in sorted(records, key=lambda record: (record.timestamp, record.service)):
        first.setdefault((record.service, VARYING.sub("#", record.message.lower())), record)
    return list(first.values())
