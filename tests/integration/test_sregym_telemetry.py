"""M1's live telemetry under SREGym: what the tools print becomes contract records that M1 can use.

The replies are hand-written in the format of SREGym's own tools (mcp_server/jaeger_server.py and
loki_server.py): a printed Python list of Jaeger traces, and "[time] [labels] line" text from Loki.
Kubernetes objects are in the format of `kubectl get -o json`.
The incident is synthetic: geo can't reach its database, so search and frontend fail too.
"""

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from argus.context.service import build_context, build_report
from argus.contracts import Span, SpanKind
from argus.diagnosis.loop.logs import FAILURES
from argus.integrations.sregym import agent, kube, mcp, telemetry
from argus.integrations.sregym.runlog import RunLog
from argus.integrations.sregym.switches import Switches
from argus.orchestration.service import compress

APP = {"app_name": "Hotel Reservation", "namespace": "hotel-reservation"}
GEO_POD, SEARCH_POD = "geo-6b8d7f9c5-x2k4p", "search-7c9f8d6b4-q8w7z"
DB_ERROR = "geo: no reachable servers: dial tcp 10.96.0.20:27017: connect: connection refused"


def microseconds(when: datetime) -> int:
    return int(when.timestamp() * 1_000_000)


def jaeger_span(span_id, process, parent=None, kind="server", error=False, **tags):
    raw = {
        "traceID": "t1",
        "spanID": span_id,
        "operationName": f"op-{span_id}",
        "references": [],
        "startTime": microseconds(datetime.now(UTC) - timedelta(seconds=1)),
        "duration": 2500,
        "tags": [{"key": "span.kind", "type": "string", "value": kind}],
        "logs": [],
        "processID": process,
        "warnings": None,
    }
    if parent:
        raw["references"] = [{"refType": "CHILD_OF", "traceID": "t1", "spanID": parent}]
    if error:
        raw["tags"].append({"key": "error", "type": "bool", "value": True})
    raw["tags"] += [{"key": key.replace("__", "."), "value": value} for key, value in tags.items()]
    return raw


def failed_trace():
    names = {"p0": "load-generator", "p1": "frontend", "p2": "search", "p3": "geo"}
    return {
        "traceID": "t1",
        "processes": {key: {"serviceName": name, "tags": []} for key, name in names.items()},
        "spans": [
            jaeger_span("s0", "p0", kind="client"),
            jaeger_span("s1", "p1", "s0", error=True, http__status_code=500),
            jaeger_span("s2", "p2", "s1", error=True),
            jaeger_span("s3", "p3", "s2", error=True),
        ],
    }


def loki_line(pod, text, ago_s=30):
    when = (datetime.now(UTC) - timedelta(seconds=ago_s)).strftime("%Y-%m-%d %H:%M:%S")
    return f"[{when}] [app=hotel, namespace=hotel-reservation, pod={pod}, stream=stderr] {text}"


class Tools:
    """Stands in for mcp.call_tool. Loki answers like the real one: only pods the query doesn't exclude."""

    def __init__(self):
        self.calls = []
        services = ["load-generator", "jaeger-all-in-one", "search", "geo", "frontend"]
        self.jaeger = {"get_services": str(services)}
        self.traces = str([failed_trace()])
        self.lines = [(GEO_POD, loki_line(GEO_POD, f"ERROR {DB_ERROR}"))]
        self.fail = {}

    def __call__(self, server, tool, arguments, timeout_s=60.0):
        self.calls.append((server, tool, arguments))
        if server in self.fail:
            raise mcp.McpError(self.fail[server])
        if tool == "get_traces":
            return self.traces
        if server == "jaeger":
            return self.jaeger[tool]
        excluded = re.search(r'pod!~"([^"]*)"', arguments["query"])
        hidden = excluded.group(1).split("|") if excluded else []
        lines = [line for pod, line in self.lines if pod not in hidden][:100]  # the tool's limit
        return "\n".join(lines) or "No logs found matching the query."


def ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pod(name, *containers, phase="Running", init=(), **metadata):
    """One pod; with no containers given, it has one that runs."""
    containers = containers or ({"state": {"running": {}}, "restartCount": 0},)
    status = {"phase": phase, "containerStatuses": list(containers), "initContainerStatuses": list(init)}
    return {"kind": "Pod", "metadata": {"name": name, **metadata}, "status": status}


def waiting(reason, restarts=0):
    return {"state": {"waiting": {"reason": reason}}, "restartCount": restarts}


def restarted(reason, finished, restarts=1):
    last = {"terminated": {"reason": reason, "finishedAt": finished}}
    return {"state": {"running": {}}, "lastState": last, "restartCount": restarts}


def service(name, address):
    return {"kind": "Service", "metadata": {"name": name}, "spec": {"clusterIP": address}}


class Kubectl:
    """Stands in for kube.run_kubectl: `output` if set, else the objects of the namespace asked for."""

    def __init__(self):
        self.calls = []
        self.objects = {"hotel-reservation": [service("mongodb-geo", "10.96.0.20")]}
        self.ok, self.output = True, None

    def __call__(self, command, context, timeout_s=60.0):
        self.calls.append((command, context))
        namespace = command.split(" -n ")[1].split()[0]
        text = json.dumps({"kind": "List", "items": self.objects.get(namespace, [])})
        return self.ok, text if self.output is None else self.output


@pytest.fixture
def kubectl(monkeypatch):
    fake = Kubectl()
    monkeypatch.setattr(kube, "run_kubectl", fake)
    return fake


@pytest.fixture
def tools(monkeypatch, kubectl):
    fake = Tools()
    monkeypatch.setattr(mcp, "call_tool", fake)
    return fake


@pytest.fixture
def log(tmp_path):
    run_log = RunLog(tmp_path / "argus_runlog.jsonl")
    yield run_log
    run_log.close()


def events(log, name):
    lines = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
    return [line for line in lines if line["event"] == name]


def logs_in(batch):
    return [record for record in batch.records if record["kind"] == "log"]


def pods_in(batch):
    return [record for record in batch.records if record["kind"] == "k8s"]


# ---------- the whole way into M1 ----------


def test_m1_finds_the_failing_path_and_keeps_the_error(tools, log):
    context = build_context(compress(telemetry.collect_telemetry(APP, log)))
    assert context.failing_services == ["frontend", "geo", "search"]
    assert sorted(context.dependencies) == [("frontend", "search"), ("search", "geo")]
    assert context.entry_point == "frontend"  # not the load generator, which isn't part of the app
    assert context.symptoms == ["frontend op-s1 failed (HTTP 500)"]
    assert [(signal.service, signal.name) for signal in context.kept_signals] == [("geo", "log_error")]
    # The app's own address is shown by name, so M2 can follow the error to the database.
    assert "dial tcp mongodb-geo:27017: connect: connection refused" in context.kept_signals[0].evidence


def test_every_span_is_inside_m1s_window(tools, log):
    batch = telemetry.collect_telemetry(APP, log)
    starts = [datetime.fromisoformat(r["start_time"]) for r in batch.records if r["kind"] == "span"]
    assert batch.alert_time.tzinfo is not None
    assert len(starts) == 3  # one trace, though three services returned it
    assert all(batch.alert_time - timedelta(minutes=5) <= start <= batch.alert_time for start in starts)


def test_the_agent_collects_only_when_m1_is_on(tools, kubectl, log):
    switches = Switches(m1=True, m2=False, m3=True, m4=False, apply_fixes=False)
    assert agent.context_from_m1(switches, APP, log).kept_signals
    tools.calls.clear()
    off = Switches(m1=False, m2=False, m3=True, m4=False, apply_fixes=False)
    context = agent.context_from_m1(off, APP, log)
    assert context.kept_signals == [] and tools.calls == [] and len(kubectl.calls) == 1


# ---------- when a source fails ----------


def test_logs_still_arrive_without_jaeger(tools, log):
    tools.fail = {"jaeger": "connection refused"}
    batch = telemetry.collect_telemetry(APP, log)
    assert [record["kind"] for record in batch.records] == ["log"]
    assert events(log, "telemetry")[0]["failed_calls"] == 1
    errors = [event["error"] for event in events(log, "telemetry_call") if event["server"] == "jaeger"]
    assert errors == ["connection refused"]


def test_nothing_collected_is_said_out_loud(tools, log, capsys):
    tools.fail = {"jaeger": "down", "loki": "down"}
    switches = Switches(m1=True, m2=False, m3=True, m4=False, apply_fixes=False)
    assert agent.context_from_m1(switches, APP, log).kept_signals == []
    assert "WARNING: M1 is on but got no telemetry" in capsys.readouterr().out


@pytest.mark.parametrize("reply", ["[ob_mcp] Error querying get_services: 503", "[1, 2", "{'a': 1}", "f()"])
def test_a_bad_jaeger_reply_counts_as_a_failure(tools, log, reply):
    tools.jaeger["get_services"] = reply
    telemetry.collect_telemetry(APP, log)
    assert events(log, "telemetry")[0]["failed_calls"] == 1


def test_slow_traces_leave_time_for_the_logs(tools, log, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: clock[0])
    tools.jaeger["get_services"] = str([f"service-{n}" for n in range(30)])

    def slow(*args, **kwargs):
        clock[0] += 5
        return tools(*args, **kwargs)

    monkeypatch.setattr(mcp, "call_tool", slow)
    batch = telemetry.collect_telemetry(APP, log)
    assert {record["kind"] for record in batch.records} == {"log", "span"}
    assert events(log, "telemetry")[0]["out_of_time"] == ["jaeger"]


def test_the_run_log_says_which_source_ran_out_of_time(tools, log, monkeypatch):
    tools.lines *= 100  # a full answer, so there may be more to read
    clock = [0.0]
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: clock[0])

    def slow_loki(server, tool, arguments, timeout_s):
        if server == "loki":
            clock[0] += telemetry.LOG_BUDGET_S
        return tools(server, tool, arguments)

    monkeypatch.setattr(mcp, "call_tool", slow_loki)
    batch = telemetry.collect_telemetry(APP, log)
    assert {record["kind"] for record in batch.records} == {"log", "span"}
    assert events(log, "telemetry")[0]["out_of_time"] == ["loki"]


def test_a_hanging_loki_leaves_time_for_the_traces(tools, log, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: clock[0])

    def hang(server, tool, arguments, timeout_s):
        if server == "loki":
            clock[0] += timeout_s
            raise mcp.McpError("no answer in time")
        return tools(server, tool, arguments)

    monkeypatch.setattr(mcp, "call_tool", hang)
    assert len(telemetry.collect_telemetry(APP, log).records) == 3


def test_a_failure_inside_m1_does_not_end_the_run(tools, log, monkeypatch, capsys):
    def broken(compressed):
        raise RuntimeError(f"hunter{1 + 1}")  # the trace shows this line, not its result

    monkeypatch.setattr(agent, "build_context", broken)
    switches = Switches(m1=True, m2=False, m3=True, m4=False, apply_fixes=False)
    context = agent.context_from_m1(switches, APP, log)
    assert context.kept_signals == []
    (failure,) = events(log, "m1_failed")
    assert failure["error"] == "RuntimeError" and "broken" in failure["trace"][-1]
    assert "M1 failed (RuntimeError)" in capsys.readouterr().out
    assert "hunter2" not in log.path.read_text(encoding="utf-8")  # an error can quote the telemetry


def test_no_call_starts_after_the_time_budget(tools, kubectl, log, monkeypatch):
    monkeypatch.setattr(telemetry, "BUDGET_S", 0.0)
    assert telemetry.collect_telemetry(APP, log).records == []
    assert tools.calls == [] and kubectl.calls == []
    assert events(log, "telemetry")[0]["out_of_time"] == ["jaeger", "kubernetes", "loki"]


# ---------- traces ----------


def test_a_span_is_read_into_the_contract():
    trace = failed_trace()
    codes = {"http__status_code": "503", "rpc__grpc__status_code": 14}
    trace["spans"] = [jaeger_span("s1", "p1", kind="client", **codes)]
    (span,) = telemetry.read_trace(trace)
    assert isinstance(span, Span)
    assert (span.service, span.parent_span_id, span.span_kind) == ("frontend", None, SpanKind.CLIENT)
    assert (span.http_status_code, span.grpc_status_code, span.duration_ms) == (503, 14, 2.5)
    assert span.start_time.tzinfo is not None


@pytest.mark.parametrize(
    ("tags", "status"),
    [
        ({"otel__status_code": "ERROR"}, "ERROR"),
        ({"error": "true"}, "ERROR"),
        ({"error": False}, "UNSET"),
        ({"otel__status_code": "OK"}, "OK"),
        ({}, "UNSET"),
    ],
)
def test_span_status(tags, status):
    trace = failed_trace()
    trace["spans"] = [jaeger_span("s1", "p1")]
    trace["spans"][0]["tags"] += [{"key": k.replace("__", "."), "value": v} for k, v in tags.items()]
    assert telemetry.read_trace(trace)[0].otel_status_code == status


def test_an_unreadable_span_is_left_out():
    trace = failed_trace()
    trace["spans"][1]["processID"] = "nobody"
    del trace["spans"][2]["startTime"]
    assert [span.service for span in telemetry.read_trace(trace)] == ["geo"]
    assert telemetry.read_trace("not a trace") == []


@pytest.mark.parametrize("references", [["x"], [None], 5, [{"refType": "CHILD_OF", "traceID": "t1"}]])
def test_odd_references_cost_one_span_not_the_run(references):
    trace = failed_trace()
    trace["spans"][1]["references"] = references
    assert [span.service for span in telemetry.read_trace(trace)] == ["search", "geo"]


@pytest.mark.parametrize("spans", [5, "x", {"a": 1}, [5, None, "x", []], None])
def test_a_trace_without_real_spans_is_empty(spans):
    assert telemetry.read_trace({"spans": spans, "processes": {}}) == []
    assert telemetry.read_trace({"spans": [{"processID": "p1"}], "processes": spans}) == []
    assert telemetry.read_trace({"spans": [{"processID": 0}], "processes": ""}) == []


def test_half_a_character_costs_one_span_not_the_run(tools, log):
    trace = failed_trace()
    trace["spans"][2]["operationName"] = "op \ud800"
    tools.traces = str([trace])
    batch = telemetry.collect_telemetry(APP, log)
    assert [r["service"] for r in batch.records if r["kind"] == "span"] == ["frontend", "geo"]
    build_context(compress(batch))


def test_secrets_in_an_operation_name_are_redacted():
    trace = failed_trace()
    trace["spans"][1]["operationName"] = "GET /login?user=a&password=hunter2"
    assert "hunter2" not in telemetry.read_trace(trace)[0].operation


# ---------- logs ----------


def test_a_loud_pod_does_not_hide_a_quiet_one(tools, log):
    tools.lines = [(SEARCH_POD, loki_line(SEARCH_POD, "ERROR rpc error: Unavailable"))] * 150
    tools.lines.append((GEO_POD, loki_line(GEO_POD, f"ERROR {DB_ERROR}")))
    services = {record["service"] for record in logs_in(telemetry.collect_telemetry(APP, log))}
    assert services == {"search", "geo"}


def test_a_quiet_pods_older_errors_survive_a_loud_one(tools, log):
    # 99 lines of search and geo's newest line fill the first answer; geo's cause is one line older.
    tools.lines = [(SEARCH_POD, loki_line(SEARCH_POD, "ERROR rpc error: Unavailable", ago_s=1))] * 99
    tools.lines.append((GEO_POD, loki_line(GEO_POD, "ERROR request failed", ago_s=2)))
    tools.lines.append((GEO_POD, loki_line(GEO_POD, "FATAL no space left on device", ago_s=3)))
    messages = [record["message"] for record in logs_in(telemetry.collect_telemetry(APP, log))]
    assert "FATAL no space left on device" in messages
    assert events(log, "telemetry")[0]["log_lines_read"] == 3  # the same line read twice counts once


def test_a_short_answer_is_the_whole_answer(tools, log):
    telemetry.collect_telemetry(APP, log)
    assert len([call for call in tools.calls if call[0] == "loki"]) == 1


def test_the_load_generators_errors_are_not_the_apps(tools, log):
    pod = "wrk2-job-x2k4p"
    tools.lines.append((pod, loki_line(pod, "ERROR socket errors: connect 0, timed out")))
    assert [record["service"] for record in logs_in(telemetry.collect_telemetry(APP, log))] == ["geo"]


def test_one_error_repeated_is_one_record_with_its_first_time(tools, log):
    tools.lines = [
        (GEO_POD, loki_line(GEO_POD, f"ERROR request {n}: connection refused", ago_s=n)) for n in range(1, 60)
    ]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert record["message"].startswith("ERROR request 59")
    assert events(log, "telemetry")[0]["log_lines_read"] == 59


def test_secrets_and_addresses_are_redacted(tools, log):
    line = "ERROR login failed: mongodb://admin:hunter2@10.0.0.5:27017 password=hunter2"
    tools.lines = [(GEO_POD, loki_line(GEO_POD, line))]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert "hunter2" not in record["message"] and "10.0.0.5" not in record["message"]
    assert "hunter2" not in log.path.read_text(encoding="utf-8")


def test_the_cause_at_the_end_of_a_long_error_survives(tools, log):
    line = "ERROR " + "rpc error: code = Unavailable desc = transport: " * 4 + "no such host"
    tools.lines = [(GEO_POD, loki_line(GEO_POD, line))]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert record["message"].endswith("no such host")


def test_two_long_errors_with_different_causes_stay_two(tools, log):
    line = "ERROR rpc error: code = Unavailable desc = " + "transport: while dialing: " * 14
    tools.lines = [
        (GEO_POD, loki_line(GEO_POD, line + "connection refused", ago_s=9)),
        (GEO_POD, loki_line(GEO_POD, line + "no such host", ago_s=5)),
    ]
    messages = [record["message"] for record in logs_in(telemetry.collect_telemetry(APP, log))]
    assert [message.rsplit(": ", 1)[1] for message in messages] == ["connection refused", "no such host"]
    assert all(m.startswith("ERROR rpc error") and len(m) <= telemetry.MESSAGE_CHARS for m in messages)


def test_the_cause_of_a_huge_error_survives(tools, log):
    tools.lines = [(GEO_POD, loki_line(GEO_POD, "ERROR " + "frame " * 5000 + "no space left on device"))]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert record["message"].endswith("no space left on device")


@pytest.mark.parametrize(
    "line",
    [
        '{"error": ' + "[" * 100_000,  # too deep for json.loads
        '{"level": "\u00b2", "error": "x"}',  # a digit to str.isdigit, but not to int
        '{"level": "' + "9" * 5000 + '", "error": "x"}',  # more digits than int reads
    ],
)
def test_a_line_that_cannot_be_read_costs_itself_not_the_run(tools, log, line):
    tools.lines.append((SEARCH_POD, loki_line(SEARCH_POD, line)))
    assert [record["service"] for record in logs_in(telemetry.collect_telemetry(APP, log))] == ["geo"]


# ---------- the app's own addresses ----------


def test_an_address_the_app_does_not_own_stays_redacted(tools, log):
    tools.lines = [(GEO_POD, loki_line(GEO_POD, "ERROR dial tcp 203.0.113.9:443: connection refused"))]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert record["message"] == "ERROR dial tcp [ip]:443: connection refused"


def test_a_pods_address_becomes_its_workload_unless_it_is_its_nodes(tools, kubectl, log):
    def pod(name, address, node):
        return {"kind": "Pod", "metadata": {"name": name}, "status": {"podIP": address, "hostIP": node}}

    kubectl.objects["hotel-reservation"] = [
        pod(SEARCH_POD, "10.244.1.7", "172.18.0.2"),
        pod("agent-x2k4p", "172.18.0.2", "172.18.0.2"),  # on the host network: the node's address
    ]
    line = "ERROR 10.244.1.7:8082 and 172.18.0.2:10250 unavailable"
    tools.lines = [(GEO_POD, loki_line(GEO_POD, line))]
    (record,) = logs_in(telemetry.collect_telemetry(APP, log))
    assert record["message"] == "ERROR search:8082 and [ip]:10250 unavailable"


def test_every_namespace_of_the_app_is_read_from_sregyms_cluster(tools, kubectl, log):
    telemetry.collect_telemetry({**APP, "namespaces": ["one", "two"]}, log)
    assert kubectl.calls == [
        ("kubectl get pods,services -n one -o json", kube.SREGYM_CONTEXT),
        ("kubectl get pods,services -n two -o json", kube.SREGYM_CONTEXT),
    ]


def test_without_kubectl_the_rest_still_arrives(tools, kubectl, log):
    kubectl.ok, kubectl.output = False, "Error from server (Forbidden): services is forbidden"
    batch = telemetry.collect_telemetry(APP, log)
    assert {record["kind"] for record in batch.records} == {"log", "span"}
    assert "[ip]:27017" in logs_in(batch)[0]["message"]
    assert events(log, "telemetry")[0]["failed_calls"] == 1
    (call,) = [event for event in events(log, "telemetry_call") if event["server"] == "kubernetes"]
    assert (call["ok"], call["error"]) == (False, kubectl.output)


@pytest.mark.parametrize(
    "output", ["", "not json", "[1]", "5", '{"items": 5}', '{"items": null}', "{}", "[" * 100_000]
)
def test_an_unreadable_object_list_counts_as_a_failure(tools, kubectl, log, output):
    kubectl.output = output
    assert {r["kind"] for r in telemetry.collect_telemetry(APP, log).records} == {"log", "span"}
    assert events(log, "telemetry")[0]["failed_calls"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        5,
        None,
        [],
        {},
        {"kind": "Service"},
        {"kind": "Service", "metadata": 5, "spec": {"clusterIP": "10.0.0.1"}},
        {"kind": "Service", "metadata": {"name": None}, "spec": {"clusterIP": "10.96.0.20"}},
        {"kind": "Service", "metadata": {"name": "x"}, "spec": {"clusterIP": ["10.0.0.1"]}},
        {"kind": "Service", "metadata": {"name": "x"}, "spec": {"clusterIP": "None"}},
        {"kind": "Pod", "metadata": {"name": 5}, "status": {"podIP": "10.0.0.1"}},
        {"kind": "Pod", "metadata": {"name": "x-0"}, "status": None},
    ],
)
def test_an_odd_object_costs_at_most_itself(tools, kubectl, log, bad):
    kubectl.objects["hotel-reservation"] += [bad]
    assert "mongodb-geo:27017" in logs_in(telemetry.collect_telemetry(APP, log))[0]["message"]


def test_kubectl_that_cannot_run_is_a_failed_call(tools, log, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("kubectl")

    monkeypatch.setattr(kube, "run_kubectl", missing)
    batch = telemetry.collect_telemetry(APP, log)
    assert {record["kind"] for record in batch.records} == {"log", "span"}
    assert events(log, "telemetry")[0]["failed_calls"] == 1


def test_a_hanging_kubectl_leaves_the_logs_and_traces_their_time(tools, log, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(telemetry.time, "monotonic", lambda: clock[0])

    def hang(command, context, timeout_s):
        clock[0] += timeout_s
        return False, "timed out"

    monkeypatch.setattr(kube, "run_kubectl", hang)
    given = []

    def call(server, tool, arguments, timeout_s):
        given.append((server, timeout_s))
        return tools(server, tool, arguments)

    monkeypatch.setattr(mcp, "call_tool", call)
    batch = telemetry.collect_telemetry(APP, log)
    assert {record["kind"] for record in batch.records} == {"log", "span"}
    assert given[0] == ("loki", telemetry.LOG_BUDGET_S)


def test_the_run_log_never_holds_the_objects(tools, kubectl, log):
    item = pod(GEO_POD)
    item["spec"] = {"containers": [{"env": [{"name": "DB_PASSWORD", "value": "hunter2"}]}]}
    kubectl.objects["hotel-reservation"] += [item]
    batch = telemetry.collect_telemetry(APP, log)
    assert len(pods_in(batch)) == 1
    assert "hunter2" not in log.path.read_text(encoding="utf-8") + batch.model_dump_json()


@pytest.mark.parametrize(
    ("line", "severity"),
    [
        ("panic: runtime error: invalid memory address", "FATAL"),
        ('{"level":"error","msg":"could not reach cart"}', "ERROR"),
        ("\x1b[31mERROR\x1b[0m boom", "ERROR"),
        ('level=info msg="done" err=<nil>', None),
        ("GET /hotels 200", None),
        # Seen on a live cluster (shortened), then lines that look alike but are errors:
        (
            '{"s":"I", "c":"NETWORK", "msg":"Implicit TCP FastOpen unavailable. If it is required, set x."}',
            None,
        ),
        ("github.com/rs/zerolog.(*Logger).Panic.func1({0x96e6c3, 0x0})", None),
        ("github.com/rs/zerolog.(*Event).msg(0xc0000e2000, {0xc0000e40a0, 0x3e})", None),
        ("panic: no reachable servers", "FATAL"),
        ("panic(0x0)", None),
        ("rpc.Dial(tcp) error: connection refused", "ERROR"),
        ("search.Nearby() failed: timed out", "ERROR"),
    ],
)
def test_which_lines_are_errors(tools, log, line, severity):
    tools.lines = [(GEO_POD, loki_line(GEO_POD, line))]
    found = [record["severity"] for record in logs_in(telemetry.collect_telemetry(APP, log))]
    assert found == ([severity] if severity else [])


@pytest.mark.parametrize(
    "line",
    [
        *FAILURES,
        "2026-12-26 ERR boom",
        "java.net.ConnectException: x",
        '{"level":50,"msg":"x"}',
        "E1214 10:00:00.1 1 a.go:5] x",
        "E, [2026-12-14T10:00:00 #1] x",
        "FTL stopped",
    ],
)
def test_the_loki_filter_lets_every_kind_of_error_through(line):
    assert re.search(telemetry.ERROR_FILTER, line)


def test_the_loki_filter_drops_ordinary_lines():
    assert not re.search(telemetry.ERROR_FILTER, "GET /hotels 200 in 12ms, 3 results")


@pytest.mark.parametrize("zone_minutes", [0, 330, 60, -480])
@pytest.mark.parametrize("ago_s", [-60, 0, 30, 600])
def test_a_log_time_without_a_zone_becomes_utc(zone_minutes, ago_s):
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    logged = now - timedelta(seconds=ago_s)
    stamp = (logged + timedelta(minutes=zone_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    assert telemetry.log_time(stamp, now) == logged


@pytest.mark.parametrize("zone_minutes", [0, 330, 60, -480])
@pytest.mark.parametrize("behind_min", [3, 5, 15])
def test_a_server_clock_that_is_behind_keeps_its_own_time(zone_minutes, behind_min):
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    stamped = now - timedelta(minutes=10 + behind_min)
    stamp = (stamped + timedelta(minutes=zone_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    assert telemetry.log_time(stamp, now) == stamped


def test_a_line_with_an_impossible_time_is_left_out(tools, log):
    tools.lines.append((SEARCH_POD, f"[2026-13-45 99:99:99] [pod={SEARCH_POD}] ERROR boom"))
    assert [record["service"] for record in logs_in(telemetry.collect_telemetry(APP, log))] == ["geo"]


@pytest.mark.parametrize(
    ("labels", "service"),
    [
        ({"pod": GEO_POD, "app": "opentelemetry-demo"}, "geo"),
        ({"pod": "mongodb-geo-7d9f8c6b5d-zx2vb"}, "mongodb-geo"),
        ({"pod": "kafka-0"}, "kafka"),
        ({"pod": "agent-x2k4p"}, "agent"),
        ({"pod": "mongo-rates"}, "mongo-rates"),
        ({"app": "cart"}, "cart"),
        ({}, ""),
    ],
)
def test_the_service_is_the_pods_workload(labels, service):
    assert telemetry.service_of(labels) == service


# ---------- pods ----------


def test_a_crashed_database_without_traces_reaches_the_context(tools, kubectl, log):
    # geo's spans fail, but nothing in the traces names its database.
    kubectl.objects["hotel-reservation"] = [
        pod(GEO_POD),
        pod("mongodb-geo-7d9f8c6b5d-zx2vb", waiting("CrashLoopBackOff", 6)),
    ]
    context = build_context(compress(telemetry.collect_telemetry(APP, log)))
    kept = [(signal.service, signal.name) for signal in context.kept_signals]
    assert sorted(kept) == [("geo", "log_error"), ("mongodb-geo", "CrashLoopBackOff")]
    statuses = {node.name: node.k8s_status for node in context.nodes}
    assert (statuses["mongodb-geo"], statuses["geo"]) == ("CrashLoopBackOff", "Running")


def test_a_crashed_service_off_the_failing_path_reaches_the_context(tools, kubectl, log):
    # rate answered a request earlier, then crashed. search's failed call to it has no span of its own.
    earlier = failed_trace() | {"traceID": "t2"}
    earlier["processes"]["p3"]["serviceName"] = "rate"
    earlier["spans"] = [
        jaeger_span("s1", "p1") | {"traceID": "t2"},
        jaeger_span("s3", "p3") | {"traceID": "t2"},
    ]
    tools.traces = str([failed_trace(), earlier])
    kubectl.objects["hotel-reservation"] = [pod(GEO_POD), pod("rate-0", waiting("CrashLoopBackOff", 5))]
    report = build_report(compress(telemetry.collect_telemetry(APP, log)))
    assert "rate" in report.graph.services - report.graph.failing_path()
    assert ("rate", "CrashLoopBackOff") in [(s.service, s.name) for s in report.context.kept_signals]


@pytest.mark.parametrize(
    "stuck",
    [
        lambda: pod(
            "mongodb-geo-0", waiting("ContainerCreating"), phase="Pending", creationTimestamp=ago(hours=1)
        ),
        lambda: pod("mongodb-geo-0", restarted("Error", ago(seconds=320), restarts=8)),
    ],
    ids=["volume", "slow-loop"],
)
def test_a_database_that_crashes_slowly_or_never_starts_reaches_the_context(tools, kubectl, log, stuck):
    kubectl.objects["hotel-reservation"] = [pod(GEO_POD), stuck()]
    context = build_context(compress(telemetry.collect_telemetry(APP, log)))
    assert "mongodb-geo" in [signal.service for signal in context.kept_signals]


def starting(reason, created, *changed):
    item = pod("geo", waiting(reason), phase="Pending", creationTimestamp=created)
    item["status"]["conditions"] = [{"type": "Ready", "lastTransitionTime": stamp} for stamp in changed]
    return item


@pytest.mark.parametrize(
    ("item", "status"),
    [
        (lambda: starting("ContainerCreating", ago(minutes=3)), "Stuck in ContainerCreating"),
        (lambda: starting("PodInitializing", ago(hours=1), ago(minutes=3)), "Stuck in PodInitializing"),
        (lambda: starting("ContainerCreating", ago(minutes=1)), "ContainerCreating"),
        # An old pod that only just began to start: its node came back, or took it at last.
        (
            lambda: starting("ContainerCreating", ago(hours=1), ago(hours=1), ago(minutes=1)),
            "ContainerCreating",
        ),
        (lambda: starting("ContainerCreating", None), "ContainerCreating"),
        (lambda: starting("ContainerCreating", "yesterday", 5), "ContainerCreating"),
    ],
)
def test_a_starting_pod_is_stuck_when_nothing_changed_for_a_while(tools, kubectl, log, item, status):
    kubectl.objects["hotel-reservation"] = [item()]
    assert [record["status"] for record in pods_in(telemetry.collect_telemetry(APP, log))] == [status]


def ran_since(started, ended, restarts):
    container = restarted("Error", ended, restarts)
    container["state"]["running"]["startedAt"] = started
    return container


@pytest.mark.parametrize(
    ("container", "status"),
    [
        (lambda: ran_since(ago(seconds=20), ago(seconds=320), restarts=8), "Error"),
        (lambda: ran_since(ago(minutes=9), ago(minutes=14), restarts=8), "Error"),  # each run lasts a while
        # Kubernetes forgot its crashes
        (lambda: ran_since(ago(minutes=11), ago(minutes=16), restarts=8), "Running"),
        # It waited for its database
        (lambda: ran_since(ago(minutes=7), ago(minutes=8), restarts=3), "Running"),
        (lambda: ran_since(None, ago(minutes=9), restarts=8), "Error"),
        (lambda: ran_since("yesterday", ago(minutes=9), restarts=8), "Running"),
    ],
)
def test_a_crash_loop_lasts_until_the_container_has_recovered(tools, kubectl, log, container, status):
    kubectl.objects["hotel-reservation"] = [pod("geo", container())]
    assert [record["status"] for record in pods_in(telemetry.collect_telemetry(APP, log))] == [status]


def test_a_pod_is_read_into_the_contract(tools, kubectl, log):
    kubectl.objects["hotel-reservation"] = [pod(GEO_POD, waiting("ImagePullBackOff", 2), waiting("Error", 1))]
    (record,) = pods_in(telemetry.collect_telemetry(APP, log))
    assert record == {
        "kind": "k8s",
        "service": "geo",
        "name": GEO_POD,
        "namespace": "hotel-reservation",
        "resource": "Pod",
        "status": "ImagePullBackOff",
        "restart_count": 3,
        "replicas": None,
    }
    assert events(log, "telemetry")[0]["pods"] == 1


@pytest.mark.parametrize(
    ("item", "status"),
    [
        (lambda: pod("geo"), "Running"),
        (lambda: pod("geo", waiting("ContainerCreating"), phase="Pending"), "ContainerCreating"),
        (
            lambda: {"kind": "Pod", "metadata": {"name": "geo"}, "status": {"phase": "Pending"}},
            "Pending",
        ),  # no node for it
        (lambda: pod("geo", {"state": {"terminated": {"reason": "OOMKilled"}}}), "OOMKilled"),
        (lambda: pod("geo", {"state": {"terminated": {"reason": "Completed"}}}), "Running"),
        (lambda: pod("geo", restarted("OOMKilled", ago(minutes=2))), "OOMKilled"),
        (lambda: pod("geo", restarted("Error", ago(minutes=30))), "Running"),  # it recovered
        (lambda: pod("geo", restarted("Completed", ago(minutes=2))), "Running"),
        (lambda: pod("geo", restarted("Error", None)), "Running"),
        (
            lambda: pod("geo", waiting("PodInitializing"), init=[waiting("CrashLoopBackOff")]),
            "CrashLoopBackOff",
        ),
        # A healthy sidecar must not hide the container that fails, in either order.
        (lambda: pod("geo", {"state": {"running": {}}}, waiting("CrashLoopBackOff")), "CrashLoopBackOff"),
        (lambda: pod("geo", waiting("ContainerCreating"), waiting("ErrImagePull")), "ErrImagePull"),
        (
            lambda: pod("geo", restarted("Error", ago(minutes=1)), waiting("CrashLoopBackOff")),
            "CrashLoopBackOff",
        ),
        (
            lambda: {
                "kind": "Pod",
                "metadata": {"name": "geo"},
                "status": {"phase": "Failed", "reason": "Evicted"},
            },
            "Failed",
        ),
    ],
)
def test_pod_status(tools, kubectl, log, item, status):
    kubectl.objects["hotel-reservation"] = [item()]
    assert [record["status"] for record in pods_in(telemetry.collect_telemetry(APP, log))] == [status]


def test_pods_that_say_nothing_about_the_app_are_left_out(tools, kubectl, log):
    kubectl.objects["hotel-reservation"] = [
        pod("wrk2-job-x2k4p", waiting("CrashLoopBackOff")),
        pod("jaeger-6b8d7f9c5-x2k4p"),
        pod("setup-x2k4p", phase="Succeeded"),
        pod(SEARCH_POD, waiting("Error"), deletionTimestamp=ago(seconds=5)),
        pod(GEO_POD),
    ]
    assert [record["service"] for record in pods_in(telemetry.collect_telemetry(APP, log))] == ["geo"]


def test_a_pod_keeps_its_own_namespace(tools, kubectl, log):
    kubectl.objects = {"one": [pod("a-0")], "two": [pod("b-0")]}
    batch = telemetry.collect_telemetry({**APP, "namespaces": ["one", "two"]}, log)
    assert [(r["service"], r["namespace"]) for r in pods_in(batch)] == [("a", "one"), ("b", "two")]


@pytest.mark.parametrize(
    "bad",
    [
        5,
        None,
        [],
        {},
        {"kind": "Pod", "metadata": 5, "status": {}},
        {"kind": "Pod", "metadata": {"name": None}, "status": {"phase": "Running"}},
        {"kind": "Pod", "metadata": {"name": "x-0"}},
        {"kind": "Pod", "metadata": {"name": "x-0"}, "status": {"phase": "Running", "containerStatuses": 5}},
        {
            "kind": "Pod",
            "metadata": {"name": "x-0"},
            "status": {"phase": "Running", "containerStatuses": [5]},
        },
        {"kind": "Pod", "metadata": {"name": "x-0"}, "status": {"phase": 5}},
        pod("x-0", {"state": {"waiting": {"reason": 5}}}),
        pod("x-0", {"state": 5}),
        pod("x-0", {"state": {"running": {}}, "restartCount": "many"}),
        pod("x-0", {"state": {"running": {}}, "restartCount": 10**400}),
        pod("x-0", restarted("Error", "yesterday")),
        pod("x-0", restarted("Error", 5)),
        pod("x-\ud800"),
    ],
)
def test_an_odd_pod_costs_at_most_itself(tools, kubectl, log, bad):
    kubectl.objects["hotel-reservation"] = [bad, pod(GEO_POD, waiting("CrashLoopBackOff", 4))]
    batch = telemetry.collect_telemetry(APP, log)
    assert ("geo", "CrashLoopBackOff") in [(r["service"], r["status"]) for r in pods_in(batch)]
    build_context(compress(batch))


def test_pods_alone_still_reach_m1_and_the_console_says_so(tools, kubectl, log, capsys):
    tools.fail = {"jaeger": "down", "loki": "down"}
    kubectl.objects["hotel-reservation"] = [pod(GEO_POD, waiting("CrashLoopBackOff", 4))]
    switches = Switches(m1=True, m2=False, m3=True, m4=False, apply_fixes=False)
    context = agent.context_from_m1(switches, APP, log)
    assert [(signal.service, signal.name) for signal in context.kept_signals] == [("geo", "CrashLoopBackOff")]
    assert "WARNING: M1 got no traces and no error logs, only pod status" in capsys.readouterr().out


def test_healthy_pods_alone_are_no_different_from_m1_off(tools, kubectl, log, capsys):
    tools.fail = {"jaeger": "down", "loki": "down"}
    kubectl.objects["hotel-reservation"] = [pod(GEO_POD)]
    switches = Switches(m1=True, m2=False, m3=True, m4=False, apply_fixes=False)
    assert agent.context_from_m1(switches, APP, log).kept_signals == []
    assert "no different from one with M1 off" in capsys.readouterr().out
