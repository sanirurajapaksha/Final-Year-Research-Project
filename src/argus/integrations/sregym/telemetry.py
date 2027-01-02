"""M1's live telemetry under SREGym: pod status, traces from Jaeger and error logs from Loki, as contract
records.

One `kubectl get pods,services` per namespace of the app, through SREGym's own proxy (kube.py), gives two
things. Pod status: a database sends no traces, so when it crashes this is often the only place that says
so. And the app's own addresses, to name them in the logs. A pod's spec can hold secrets, so only names,
states, restart counts and addresses are used, and the objects' text never reaches the run log.

Traces and logs come from the same read-only MCP tools SREGym gives every agent (mcp.py). The tools have
limits that shape what is read here:
- Jaeger's get_traces returns only the newest 20 traces that touch a service, so every service is asked
  for, and the traces they share are kept once.
- Loki's get_logs returns only the newest 100 lines of the whole answer, so one loud pod can hide the
  others. While an answer is full, the query repeats without its loudest pod.
- Loki's lines carry the MCP server's local time with no zone (UTC in SREGym's container, but not when
  the server runs on a laptop). log_time works the zone out.

An error counts as an error here when M2's own log reader says so, so both modules mean the same thing,
and secrets and IP addresses are redacted before anything is stored. The app's own addresses become names
first, as in M2's sweep, so an error says which service could not be reached.

A pod repeats one error many times, and M1 makes a signal of every error record, so only the first line of
each distinct error of a service is kept.

alert_time is when the collection finished. SREGym starts the agent with the fault already live and
gives no alert time. On a busy app the newest 20 traces cover less than a second, so an earlier
alert_time would leave them all outside M1's window.

Not collected yet: Prometheus metrics, and other Kubernetes objects such as Deployments. So a pod that runs
but isn't ready reads as Running, and a service scaled to zero has no pod to show.
"""

import ast
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from argus.context.filters import Thresholds
from argus.context.sdg import DEFAULT_LOOKBACK
from argus.contracts import K8sEntity, LogRecord, Span, SpanKind, TelemetryBatch
from argus.diagnosis.loop.logs import (
    ERROR_LEVELS,
    FAILURES,
    FATAL_LEVELS,
    IPV4,
    VARYING,
    error_line,
    parsed,
)
from argus.diagnosis.loop.sweep import YOUNG_S
from argus.diagnosis.prompts import clean
from argus.integrations.sregym import kube, mcp
from argus.integrations.sregym.runlog import RunLog

BUDGET_S = 120.0  # no new tool call after this long: the run has a time limit of its own
OBJECT_BUDGET_S = 20.0  # the Kubernetes objects' share. They are read first: one quick call per namespace
LOG_BUDGET_S = 45.0  # the logs' share. They are read next, so many slow trace calls can't use it up
CALL_TIMEOUT_S = 60.0
TRACE_MINUTES = int(DEFAULT_LOOKBACK.total_seconds() // 60)  # M1 uses no span older than this
LOG_MINUTES = 10  # as far back as M2's own log reads: a crash-looping pod may log only every 5 minutes
LOKI_LINES = 100  # the most lines one answer holds
MAX_LOG_ROUNDS = 30  # each leaves out one loud pod
# Time zones are a multiple of this away from UTC. A few, like Nepal's, are 15 minutes off that, but steps
# of 15 minutes would make a clock that is 5 minutes behind look like another zone.
ZONE_STEP = timedelta(minutes=30)
CLOCK_SKEW = timedelta(minutes=2)  # how far ahead of ours the server's clock may be
NEAR_UTC = timedelta(minutes=30)  # the time zones closest to UTC are an hour away from it
MESSAGE_CHARS = 300
HEAD_CHARS = 100  # of a longer message; the rest is its end, where a wrapped Go error has its cause
LINE_CHARS = 1_000_000  # more than Loki takes, so a line is cleaned whole before it is cut

MAX_RESTARTS = 2**31 - 1  # the most Kubernetes can count; M1 can't work with a number of any size

# A container waiting for one of these is only starting, unless nothing has changed for a while: a volume
# that can't be mounted leaves a pod here for good. M2's sweep calls a pod young for as long.
STARTING = {"ContainerCreating", "PodInitializing"}
STUCK_AFTER = timedelta(seconds=YOUNG_S)

# Kubernetes waits up to 5 minutes before it restarts a container that keeps crashing, and forgets its
# crashes once it has run for 10. So a container with many restarts that has run for less may crash again.
# One with few restarts most likely failed while the app was being deployed. Stage 1 draws the same line.
LOOP_RESTARTS = Thresholds().max_restarts
RECOVERED_AFTER = timedelta(minutes=10)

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

# Lines that only look like errors, seen on a healthy cluster: MongoDB's notice at every start, and the
# function calls in a Go crash dump ("zerolog.(*Logger).Panic.func1({0x96e6c3, 0x0})"). The dump's own
# "panic: ..." line, which gives the reason, is kept.
NOT_AN_ERROR = re.compile(
    r"Implicit TCP FastOpen unavailable"
    r"|^(?:panic|[\w./-]+\.[\w.()*\[\]-]*)\((?:\.\.\.|[{}\[\], ?]|0x[0-9a-f]+)*\)$"
)
NOTICE_CHARS = 500  # both are short; the pattern would be slow on a huge line

LOG_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[([^\]]*)\] (.*)$")
COLOR = re.compile(r"\x1b\[[0-9;]*m")  # terminal colors, which would hide a level word from the reader

# Kubernetes adds random endings to pod names, from letters and digits that can't spell a word.
_RANDOM = "[bcdfghjklmnpqrstvwxz2456789]"
POD_SUFFIX = re.compile(rf"(?:-{_RANDOM}{{6,10}}-{_RANDOM}{{5}}|-\d+|-{_RANDOM}{{5}})$")


def collect_telemetry(app: dict, log: RunLog) -> TelemetryBatch:
    """The app's pods, traces and error logs right now; M4 compresses them, then M1 reads them.

    A source that fails is skipped and logged, so the run goes on with what the others gave.
    """
    tools = _Tools(log)
    namespaces = app.get("namespaces") or [app["namespace"]]
    tools.allow(OBJECT_BUDGET_S)
    objects = {namespace: tools.objects(namespace) for namespace in namespaces}
    pods = _pods(objects)
    ip_names = _ip_names([item for items in objects.values() for item in items])
    tools.allow(LOG_BUDGET_S)
    logs, lines_read = _error_logs(tools, namespaces, ip_names)
    tools.allow(BUDGET_S)
    spans, services = _traces(tools)
    pods, logs, spans = (list(filter(_can_be_written, records)) for records in (pods, logs, spans))
    finished = datetime.now(UTC)
    log.write(
        "telemetry",
        pods=len(pods),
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
        records=[record.model_dump(mode="json") for record in [*pods, *spans, *logs]],
    )


def _can_be_written(record: K8sEntity | LogRecord | Span) -> bool:
    """False for a record with half a character in it (a lone surrogate): it has no UTF-8 form, so it would
    stop M4's compress and the run log."""
    try:
        record.model_dump_json()
    except ValueError:
        return False
    return True


class _CallFailed(RuntimeError):
    """A call that ran and reported a failure."""


class _Tools:
    """The calls of one collection: each is logged, and none starts after the time budget."""

    def __init__(self, log: RunLog) -> None:
        self.log = log
        self.started = time.monotonic()
        self.budget_s = BUDGET_S
        self.failed = 0
        self.out_of_time: set[str] = set()  # the servers with calls left out for lack of time

    def allow(self, seconds: float) -> None:
        """Give the next source this long from now, within the whole collection's budget."""
        self.budget_s = min(time.monotonic() - self.started + seconds, BUDGET_S)

    def call(self, server: str, tool: str, **arguments) -> str | None:
        """An MCP tool's text, or None when it failed or there was no time left to call it."""

        def ask(timeout_s: float) -> str:
            text = mcp.call_tool(server, tool, arguments, timeout_s=timeout_s)
            if TOOL_FAILURE.match(text):
                raise _CallFailed(text)
            return text

        return self._timed(server, tool, arguments, ask)

    def _timed(self, server: str, tool: str, arguments: dict, ask: Callable[[float], str]) -> str | None:
        left = self.budget_s - (time.monotonic() - self.started)
        if left <= 0:
            self.out_of_time.add(server)
            return None
        text, error = None, ""
        before = time.monotonic()
        try:
            text = ask(min(left, CALL_TIMEOUT_S))
        except (mcp.McpError, _CallFailed, OSError, UnicodeError) as exc:
            error = str(exc)[:MESSAGE_CHARS] or type(exc).__name__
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
        self._unreadable(server, tool, arguments, error)
        return []

    def objects(self, namespace: str) -> list:
        """The namespace's pods and Services as Kubernetes describes them, or an empty list."""
        arguments = {"namespace": namespace}

        def ask(timeout_s: float) -> str:
            command = f"kubectl get pods,services -n {namespace} -o json"
            ok, text = kube.run_kubectl(command, kube.SREGYM_CONTEXT, timeout_s)
            if not ok:
                raise _CallFailed(text)
            return text

        text = self._timed("kubernetes", "get_objects", arguments, ask)
        if text is None:
            return []
        try:
            items = json.loads(text)["items"]
            if isinstance(items, list):
                return items
            error = f"expected a list, got {type(items).__name__}"
        except (ValueError, LookupError, TypeError, RecursionError) as exc:
            error = f"unreadable: {type(exc).__name__}"
        self._unreadable("kubernetes", "get_objects", arguments, error)
        return []

    def _unreadable(self, server: str, tool: str, arguments: dict, error: str) -> None:
        self.failed += 1
        self.log.write("telemetry_unreadable", server=server, tool=tool, arguments=arguments, error=error)


# ---------- Kubernetes objects ----------


def _pods(objects: dict[str, list]) -> list[K8sEntity]:
    """The app's pods, except finished ones and those being deleted. A pod it can't read is left out."""
    found = []
    for namespace, items in objects.items():
        for item in items:
            try:
                pod = read_pod(item, namespace, datetime.now(UTC)) if item["kind"] == "Pod" else None
            except (LookupError, TypeError, AttributeError, ValueError, OverflowError):
                continue  # pydantic's errors are ValueErrors
            if pod is not None:
                found.append(pod)
    return found


def read_pod(item: dict, namespace: str, now: datetime) -> K8sEntity | None:
    """One pod as a contract record, or None when it says nothing about the app's health."""
    meta, status = item["metadata"], item["status"]
    service = service_of({"pod": meta["name"]})
    if meta.get("deletionTimestamp") or status["phase"] == "Succeeded" or NOT_THE_APP.match(service):
        return None
    containers = status.get("containerStatuses") or []
    restarts = sum(int(container.get("restartCount") or 0) for container in containers)
    return K8sEntity(
        service=service,
        name=meta["name"],
        namespace=namespace,
        resource="Pod",
        status=_pod_status(item, containers, now),
        restart_count=min(restarts, MAX_RESTARTS),
    )


def _pod_status(item: dict, containers: list[dict], now: datetime) -> str:
    """The state that says most about the pod, as the contract asks: what a container is stuck on, then how
    one ended, then the phase. A container that runs again counts as ended only if it may still be crashing:
    most apps restart a few times while they are being deployed."""
    status = item["status"]
    every = [*(status.get("initContainerStatuses") or []), *containers]
    states = [container.get("state") or {} for container in every]
    waiting = [state["waiting"].get("reason") for state in states if state.get("waiting")]
    ended = [state["terminated"] for state in states if state.get("terminated")]
    ended += [_last_exit(container) for container in every if _may_still_crash(container, now)]
    reasons = [reason for reason in waiting if reason and reason not in STARTING]
    reasons += [exit_["reason"] for exit_ in ended if exit_.get("reason") not in (None, "Completed")]
    if reasons:
        return reasons[0]
    starting = next((reason for reason in waiting if reason), None)
    if starting is None:
        return status["phase"]
    return f"Stuck in {starting}" if _is_stuck(item, now) else starting


def _last_exit(container: dict) -> dict:
    return (container.get("lastState") or {}).get("terminated") or {}


def _may_still_crash(container: dict, now: datetime) -> bool:
    """Did the container last end inside M1's window, or is it in a crash loop and not yet recovered?"""
    ended = _last_exit(container).get("finishedAt")
    if _within(DEFAULT_LOOKBACK, ended, now):
        return True
    running = (container.get("state") or {}).get("running") or {}
    looping = int(container.get("restartCount") or 0) > LOOP_RESTARTS
    return looping and _within(RECOVERED_AFTER, running.get("startedAt") or ended, now)


def _is_stuck(item: dict, now: datetime) -> bool:
    """Has nothing changed about a starting pod for a while? Its age alone doesn't say so: an old pod starts
    again when its node does. False when no time can be read."""
    conditions = item["status"].get("conditions") or []
    stamps = [item["metadata"].get("creationTimestamp")]
    stamps += [condition.get("lastTransitionTime") for condition in conditions]
    ages = [age for age in (_age(stamp, now) for stamp in stamps) if age is not None]
    return bool(ages) and min(ages) > STUCK_AFTER


def _within(window: timedelta, stamp: str | None, now: datetime) -> bool:
    age = _age(stamp, now)
    return age is not None and age <= window


def _age(stamp: str | None, now: datetime) -> timedelta | None:
    try:
        return now - datetime.fromisoformat(stamp)
    except (TypeError, ValueError, OverflowError):
        return None  # no time, or one that can't be read


def _ip_names(items: list) -> dict[str, str]:
    """The app's own addresses, as in M2's sweep: a Service's cluster IP is its name, a pod's IP is its
    workload's. A pod on the host network has its node's address, which other pods share, so it has none."""
    services, pods = {}, {}
    for item in items:
        try:
            name = item["metadata"]["name"]
            if item["kind"] == "Service":
                found, address = services, item["spec"].get("clusterIP")
            else:
                status = item["status"]
                found, address = pods, status.get("podIP")
                name = service_of({"pod": name})
                if address == status.get("hostIP"):
                    continue
        except (LookupError, TypeError, AttributeError):
            continue
        if isinstance(name, str) and isinstance(address, str):
            found[address] = name
    return pods | services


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


def _error_logs(
    tools: _Tools, namespaces: list[str], ip_names: dict[str, str]
) -> tuple[list[LogRecord], int]:
    """Each service's distinct errors, and how many different log lines were read to find them."""
    first: dict[tuple[str, str], LogRecord] = {}
    read: set[str] = set()
    loud: set[str] = set()
    for _ in range(MAX_LOG_ROUNDS):
        text = tools.call("loki", "get_logs", query=_query(namespaces, loud), last_n_minutes=LOG_MINUTES)
        now = datetime.now(UTC)
        lines = [match for match in map(LOG_LINE.match, (text or "").split("\n")) if match]
        pods: Counter[str] = Counter()
        for match in lines:
            labels = dict(pair.split("=", 1) for pair in match.group(2).split(", ") if "=" in pair)
            if labels.get("pod"):
                pods[labels["pod"]] += 1
            if match.group(0) in read:  # an earlier answer had it too
                continue
            read.add(match.group(0))
            service = service_of(labels)
            error = _log_record(match.group(1), service, match.group(3), now, ip_names)
            if error is None:
                continue
            key, record = (service, error[0]), error[1]
            if key not in first or record.timestamp < first[key].timestamp:
                first[key] = record
        if len(lines) < LOKI_LINES or not pods:  # that was everything
            break
        loud.add(pods.most_common(1)[0][0])
    return sorted(first.values(), key=lambda record: (record.timestamp, record.service)), len(read)


def _query(namespaces: list[str], loud: set[str]) -> str:
    chosen = f'namespace=~"{"|".join(namespaces)}"'
    if loud:
        chosen += f', pod!~"{"|".join(sorted(loud))}"'
    return f"{{{chosen}}} |~ `{ERROR_FILTER}`"


def service_of(labels: dict[str, str]) -> str:
    """The workload a log line came from: its pod's name without the endings Kubernetes adds. M2 names
    suspects by workload too. The `app` label is only a fallback: a Helm chart may give every pod the same."""
    pod = labels.get("pod", "")
    return POD_SUFFIX.sub("", pod) or labels.get("app") or labels.get("container") or ""


def _log_record(
    stamp: str, service: str, line: str, now: datetime, ip_names: dict[str, str]
) -> tuple[str, LogRecord] | None:
    """One Loki line as a contract record, with a key that lines of the same error share: they differ only
    in numbers, ids and quoted values, as in M2's sweep. None when the line isn't from the app, M2's reader
    doesn't call it an error, or it can't be read."""
    if not service or NOT_THE_APP.match(service):
        return None
    line = COLOR.sub("", line).strip()
    if len(line) <= NOTICE_CHARS and NOT_AN_ERROR.search(line):
        return None
    line = IPV4.sub(lambda address: ip_names.get(address[0], address[0]), line)
    try:
        error = error_line(line, now)
        if error is None:
            return None
        when = log_time(stamp, now)
        # error.text is cut for one line of M2's sweep, which can lose the cause at the end of a long error.
        message = " ".join(clean(parsed(line)[1], LINE_CHARS).split())
    except (ValueError, RecursionError):  # no real time, or JSON that is too deep or has an odd level
        return None
    severity = "FATAL" if error.level == "fatal" else "ERROR"
    record = LogRecord(service=service, severity=severity, message=_shortened(message), timestamp=when)
    return VARYING.sub("#", message.lower()), record


def _shortened(message: str) -> str:
    if len(message) <= MESSAGE_CHARS:
        return message
    return f"{message[:HEAD_CHARS]}...{message[HEAD_CHARS + 3 - MESSAGE_CHARS :]}"


def log_time(stamp: str, now: datetime) -> datetime:
    """A Loki line's time in UTC. The stamp has no zone, but the line was logged in the last LOG_MINUTES.
    So a stamp near now is already UTC, even if the server's clock is some minutes off. Any other is moved
    by the only whole number of ZONE_STEPs that brings it there."""
    local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    if abs(local - now) < NEAR_UTC:
        return local
    return local - ZONE_STEP * math.ceil((local - now - CLOCK_SKEW) / ZONE_STEP)
