"""LOGS: the errors in a workload's own logs, as the sweep reads them (plain Python, no LLM)."""

from datetime import UTC, datetime, timedelta

import pytest

from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.loop.logs import (
    CURRENT,
    ERROR_CHARS,
    LOG_SINCE,
    LOG_TAIL,
    MAX_LOG_READS,
    PREVIOUS,
    error_line,
    error_lines,
    log_findings,
    plan,
)
from argus.diagnosis.loop.sweep import Finding, SweepReport, _Pod
from argus.diagnosis.ports.fakes import FakeReadExecutor

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def at(seconds_ago: float) -> str:
    """The prefix `kubectl logs --timestamps` puts on a line logged that long ago, in nanoseconds."""
    return (NOW - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "789Z "


def level(line: str) -> str | None:
    found = error_line(at(10) + line, NOW)
    return found.level if found else None


# ---------- which lines are errors ----------


@pytest.mark.parametrize(
    "line, expected",
    [
        # zerolog's console format, as Go services write it: ERR, FTL, INF
        ("2026-12-14T09:59:00Z ERR cmd/geo/main.go:55 > Failed to connect to mongodb-geo:27017", "error"),
        ("2026-12-14T09:59:00Z FTL cmd/geo/main.go:40 > Got error while connecting", "fatal"),
        ("2026-12-14T09:59:00Z INF cmd/geo/main.go:30 > Reading config...", None),
        # a C++ logger's <level>
        ("[2026-12-14 09:59:00.000000] <error>: (Handler.h:123:Compose) Failed to connect", "error"),
        ("[2026-12-14 09:59:00.000000] <info>: (Server.cpp:20) Starting the service", None),
        # logrus: level=..., and err=<nil> says there was no error
        ('time="2026-12-14T09:59:00Z" level=error msg="dial failed" error="connection refused"', "error"),
        ('time="2026-12-14T09:59:00Z" level=info msg="served" error=<nil>', None),
        ("served /geo in 3ms err=<nil>", None),  # no level at all, and no error either
        ("err=<nil> served /geo in 3ms", None),
        ("served /geo in 3ms err=<nil> error: connection refused", "error"),
        ("served /geo in 3ms error=<nil>", None),
        # the level is read from the first 40 characters, or from a level= field anywhere
        ('ts=2026-12-14T09:59:00.123Z caller=handler.go:51 level=info msg="ok, error count 0"', None),
        ("java.lang.IllegalArgumentException: unknown log level 'debug'", "error"),
        ("services/reservation/handler.go:88: reserve: fatal: inventory closed", "fatal"),
        ("dial tcp 10.96.0.20:27017: connect: connection refused", "error"),
        # JSON: a level field or pino's numbers; "error": null is no error
        ('{"level":"error","msg":"query failed","error":"not authorized on geo-db"}', "error"),
        ('{"level":"info","msg":"request done","error":null}', None),
        ('{"level":50,"msg":"payment failed"}', "error"),
        ('{"level":60,"msg":"cannot start"}', "fatal"),
        ('{"level":30,"msg":"ok"}', None),
        ('{"msg":"lookup done","err":"record missing"}', "error"),  # no level, but an error field
        ('{"level":"error","code":17}', "error"),  # no message at all
        # glog's letters
        ("E1214 09:59:00.000000       1 main.go:42] failed to sync cache", "error"),
        ("F1214 09:59:00.000000       1 main.go:42] invariant broken", "fatal"),
        ("I1214 09:59:00.000000       1 main.go:42] started", None),
        # MongoDB logs a refused login at info level, but it names a failure
        ('{"t":{"$date":"2026-12-14T09:59:00Z"},"s":"I","msg":"Authentication failed"}', "error"),
        ('{"t":{"$date":"2026-12-14T09:59:00Z"},"s":"I","msg":"Connection accepted"}', None),
        ('{"t":{"$date":"2026-12-14T09:59:00Z"},"s":"E","msg":"Disk write stalled"}', "error"),
        # a warning that names a failure is an error; an info line that only mentions errors is not
        ("WRN retrying in 5s: dial tcp 10.96.0.12:27017: connect: connection refused", "error"),
        ("INFO error count: 0", None),
        # no level: Go's panics and gRPC errors, Python's and Java's exceptions, not their stack frames
        ("panic: runtime error: invalid memory address or nil pointer dereference", "fatal"),
        ("goroutine 1 [running]:", None),
        ("rpc error: code = Unavailable desc = connection error", "error"),
        ("pymongo.errors.ServerSelectionTimeoutError: mongodb:27017: [Errno 111] refused", "error"),
        ("Traceback (most recent call last):", None),
        ('Exception in thread "main" java.lang.IllegalStateException: bad config', "error"),
        ("\tat com.example.Main.main(Main.java:10)", None),
        # nginx, .NET and Ruby; an access log line is no error
        ("2026/12/14 09:59:00 [error] 29#29: *1 connect() failed (111: Connection refused)", "error"),
        ('10.0.0.1 - - [14/Dec/2026:09:59:00 +0000] "GET / HTTP/1.1" 200 612', None),
        ("fail: Microsoft.AspNetCore.Server.Kestrel[13]", "error"),
        ("E, [2026-12-14T09:59:00.000000 #1] ERROR -- : SMTP send failed", "error"),
        # info and below must name a specific failure: a generic word there is the app describing itself
        (
            '{"t":{"$date":"2026-12-14T09:59:00Z"},"s":"I","c":"NETWORK","msg":"Implicit TCP FastOpen'
            ' unavailable. If TCP FastOpen is required, set tcpFastOpenServer"}',
            None,
        ),
        ("2026-12-14T09:59:00.000+0000 I  NETWORK  [main] Implicit TCP FastOpen unavailable.", None),
        ("2026-12-14T09:59:00.000+0000 D1 COMMAND  [conn1] could not find index, using a scan", None),
        ("2026-12-14T09:59:00Z INF cmd/geo/main.go:30 > Cache unavailable, using defaults", None),
        ('{"level":30,"msg":"could not find optional config, using defaults"}', None),
        # ... a specific failure at info level still counts, and so does a generic one at warning level
        ("2026-12-14T09:59:00.000+0000 I  ACCESS   [conn3] SASL authentication failed for admin", "error"),
        ("2026-12-14T09:59:00.000+0000 E  STORAGE  [initandlisten] WiredTiger write stalled", "error"),
        ("2026-12-14T09:59:00Z WRN geo service unavailable, retrying", "error"),
        ('{"level":40,"msg":"could not reach the cache"}', "error"),
        ("could not reach mongodb-geo:27017", "error"),  # no level: as before
        # a stack frame is never an error, even when a function in it is called Panic or fatal
        ("github.com/rs/zerolog.(*Logger).Panic.func1({0xc0001a2000, 0x1f})", None),
        ("\tgithub.com/rs/zerolog.(*Logger).Panic.func1(...)", None),
        ("main.main()", None),
        ("\t/go/src/hotel/cmd/geo/main.go:42 +0x1d", None),
        ("\tat com.example.Store.fatal(Store.java:10)", None),
        ('  File "/app/panic_handler.py", line 3, in fatal_exit', None),
        # ... but a message that only mentions a call is not a frame
        ("store.Save(order) cannot write (disk full)", "error"),
        ("db.Query(ctx) failed: not authorized on geo-db", "error"),
        # words that look like a level or a failure but aren't
        ("water level: 5 and rising", None),
        ("non-fatal: cache miss", None),
        ("", None),
    ],
)
def test_an_error_line_is_known_by_its_level_or_by_the_failure_it_names(line, expected):
    assert level(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        '{"msg": ' + "[" * 100_000 + "]" * 100_000 + "}",  # json.loads: RecursionError, not ValueError
        '{"error": ' + "[" * 100_000,  # the same, unclosed, with "error" where a level word could be read
        '{"level": "\u00b2", "error": "x"}',  # a digit to str.isdigit, but not to int
        '{"level": "' + "9" * 5000 + '", "msg": "ok"}',  # more digits than int reads
    ],
    ids=["deep", "deep-unclosed", "superscript-level", "huge-level"],
)
def test_a_line_that_cannot_be_read_costs_only_itself(line):
    errors = error_lines(f"{at(10)}{line}\n{at(5)}ERR geo: connection refused", NOW)
    assert [e.text for e in errors if "geo" in e.text] == ["ERR geo: connection refused"]
    assert len(errors) <= 2  # the odd line gives at most its own error, never a crash


def test_a_json_line_nested_too_deep_to_read_is_no_error():
    assert error_line(at(10) + '{"error": ' + "[" * 100_000, NOW) is None


def test_the_line_kept_is_the_message_without_the_apps_own_time():
    def text(line: str) -> str:
        return error_line(at(10) + line, NOW).text

    assert text("2026-12-14T09:59:50Z ERR cmd/geo/main.go:55 > Failed") == "ERR cmd/geo/main.go:55 > Failed"
    assert text('{"level":"error","msg":"query failed","error":"not authorized"}') == (
        "query failed: not authorized"
    )
    assert text("E1214 09:59:00.000000       1 main.go:42] failed to sync") == "failed to sync"


def test_a_line_without_kubectls_time_has_no_age():
    found = error_line("ERROR boom", NOW)
    assert found is not None and (found.first_s, found.last_s) == (None, None)


# ---------- what is kept: cleaned, then cut ----------


@pytest.mark.parametrize(
    "line, shown, leaked",
    [
        (
            "ERR failed to connect: mongodb://admin:hunter2@10.96.0.12:27017/geo-db",
            "mongodb://admin:[redacted]@[ip]:27017",
            "hunter2",
        ),
        ("level=error msg=boot DB_PASSWORD=hunter2", "DB_PASSWORD=[redacted]", "hunter2"),
        ("ERROR Authorization: Bearer abc.def-ghi rejected", "Bearer [redacted]", "abc.def"),
        ("ERR dial tcp 10.244.0.12:6379: connection refused", "dial tcp [ip]:6379", "10.244"),
    ],
)
def test_secrets_and_ips_in_a_log_line_are_redacted_before_it_is_kept(line, shown, leaked):
    text = error_line(at(10) + line, NOW).text
    assert shown in text and leaked not in text


def test_the_apps_own_addresses_are_shown_by_name_and_any_other_is_redacted():
    names = {"10.96.0.20": "mongodb-geo", "10.244.0.7": "geo"}  # a Service's cluster IP, a pod's IP
    line = "ERR dial tcp 10.96.0.20:27017: connection refused; from 10.244.0.7; via 8.8.8.8"
    text = error_line(at(10) + line, NOW, names).text
    assert text == "ERR dial tcp mongodb-geo:27017: connection refused; from geo; via [ip]"


def test_a_json_lines_other_fields_are_shown_only_when_it_has_no_message():
    line = '{"level":"error","msg":"login failed","user":"bob","password":"hunter2"}'
    assert error_line(at(10) + line, NOW).text == "login failed"
    bare = '{"level":"error","code":"E_DB_DOWN","password":"hunter2"}'  # cleaned like any line
    assert error_line(at(10) + bare, NOW).text == '{"level":"error","code":"E_DB_DOWN","password":[redacted]}'


def test_a_long_line_is_cleaned_whole_before_it_is_cut():
    # Cut first, the token would lose its last part and no longer look like a token.
    line = "ERROR " + "x" * 100 + " eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl and more " + "y" * 50
    text = error_line(at(10) + line, NOW).text
    assert len(text) == ERROR_CHARS and text.endswith("...")
    assert "[jwt]" in text and "eyJhbGci" not in text


# ---------- one error, counted; the worst first ----------


def test_lines_that_differ_only_in_numbers_ids_or_addresses_are_one_error_counted():
    output = "\n".join(
        [
            at(600) + "ERR request 1234 failed: dial tcp 10.0.0.1:27017: connection refused",
            at(300) + 'ERR request 5678 failed: dial tcp 10.0.0.2:27017: connection refused for "a"',
            at(10) + 'ERR request 9999 failed: dial tcp 10.0.0.3:27017: connection refused for "b"',
        ]
    )
    errors = error_lines(output, NOW)
    assert [(e.count, e.first_s, e.last_s) for e in errors] == [(1, 600.0, 600.0), (2, 300.0, 10.0)]
    assert errors[1].text == 'ERR request 9999 failed: dial tcp [ip]:27017: connection refused for "b"'


def test_the_worst_error_comes_first_fatal_then_a_named_failure_then_the_earliest():
    output = "\n".join(
        [
            at(500) + "ERR cache warmup error",
            at(400) + "ERR dial tcp mongodb-geo:27017: connection refused",
            at(300) + "ERR another bare error",
            at(200) + "FTL giving up",
        ]
    )
    assert [e.text for e in error_lines(output, NOW)] == [
        "FTL giving up",
        "ERR dial tcp mongodb-geo:27017: connection refused",
        "ERR cache warmup error",
        "ERR another bare error",
    ]


def test_an_error_that_is_also_logged_as_fatal_counts_as_fatal():
    # In JSON the level is a field of its own, so one message can come at two levels.
    output = "\n".join(
        [
            at(30) + '{"level":"error","msg":"db down: connection refused"}',
            at(20) + '{"level":"fatal","msg":"db down: connection refused"}',
        ]
    )
    [error] = error_lines(output, NOW)
    assert (error.level, error.count, error.text) == ("fatal", 2, "db down: connection refused")


def test_output_with_no_error_gives_none():
    assert error_lines(at(30) + "INF ready\n" + at(20) + "INF served /geo in 3ms", NOW) == []


# ---------- which logs are read ----------


def pod(
    name: str = "geo-1",
    owner: str = "geo",
    *,
    problem: str | None = None,
    restarted: str = "",
    restart_s: float | None = None,
    ran: bool = True,
    containers: tuple[str, ...] = ("geo",),
) -> _Pod:
    return _Pod(
        name=name,
        owner=owner,
        labels={},
        age_s=3600.0,
        problem=problem,
        detail="",
        restarts=1 if restarted else 0,
        last_exit="",
        last_restart_s=restart_s,
        ports=set(),
        limits=[],
        images=[],
        containers=list(containers),
        restarted=restarted,
        ran=ran,
    )


def test_each_workload_gets_one_read_of_its_worst_pods_recent_lines():
    reads = plan([pod("geo-1"), pod("geo-2", problem="NotReady")], {}, "hotel")
    assert [r.command for r in reads] == [
        f"kubectl logs geo-2 -n hotel -c geo --tail={LOG_TAIL} --since={LOG_SINCE} --timestamps"
    ]


def test_a_container_that_just_crashed_gives_its_crashed_run():
    crashing = pod(problem="CrashLoopBackOff", restarted="geo", restart_s=40, containers=("proxy", "geo"))
    [read] = plan([crashing], {"geo": 0}, "hotel")
    assert read.command == f"kubectl logs geo-1 -n hotel -c geo --previous --tail={LOG_TAIL} --timestamps"
    assert read.crashed


def test_a_crash_long_ago_gives_the_recent_lines_of_the_first_container():
    [read] = plan([pod(restarted="geo", restart_s=3600, containers=("geo", "proxy"))], {}, "hotel")
    assert "--previous" not in read.command and " -c geo " in read.command


def test_pods_that_never_ran_have_no_logs_to_read():
    assert plan([pod(problem="ImagePullBackOff", ran=False)], {"geo": 2}, "hotel") == []
    assert plan([pod(containers=())], {}, "hotel") == []


def test_problems_now_go_first_then_crashes_then_by_name_and_at_most_the_cap():
    pods = [pod(f"svc{i:02}-1", f"svc{i:02}") for i in range(MAX_LOG_READS + 5)]
    crashed = pod("web-1", "web", restarted="web", restart_s=60)  # after every svc by name
    pods += [pod("zeta-1", "zeta"), pod("geo-1", "geo"), crashed]
    order = [r.workload for r in plan(pods, {"geo": 0, "zeta": 1}, "hotel")]
    assert order[:4] == ["geo", "zeta", "web", "svc00"]
    assert len(order) == MAX_LOG_READS


def test_every_log_read_is_read_only():
    pods = [pod("geo-1"), pod("cart-1", "cart", restarted="cart", restart_s=60, containers=("cart",))]
    commands = [r.command for r in plan(pods, {}, "hotel")]
    assert len(commands) == 2 and all(is_read_only(c) for c in commands)


# ---------- one line per workload ----------


def current(name: str, container: str) -> str:
    return CURRENT.format(pod=name, ns="hotel", container=container, tail=LOG_TAIL, since=LOG_SINCE)


def findings(outputs: dict[str, str], pods: list[_Pod], found: list[Finding] | None = None) -> list[Finding]:
    return log_findings(FakeReadExecutor(outputs), "hotel", pods, found or [], SweepReport("hotel", NOW))


def test_a_workloads_worst_problem_now_decides_when_its_logs_are_read_and_a_past_one_does_not():
    found = [
        Finding("geo", "NotReady", "NotReady now: 1/1 pods not ready", True, 8),
        Finding("cart", "no_endpoints", "no endpoints now", True, 4),
        Finding("geo", "CrashLoopBackOff", "crashing now", True, 0),
        Finding("zeta", "restarted", "past only: all pods ready now", False, 20),
    ]
    pods = [pod(f"{w}-1", w, containers=(w,)) for w in ("api", "cart", "geo", "zeta")]
    report = SweepReport("hotel", NOW)
    log_findings(FakeReadExecutor({}), "hotel", pods, found, report)
    assert [r["command"].split()[2] for r in report.reads] == ["geo-1", "cart-1", "api-1", "zeta-1"]


def test_errors_from_a_crash_that_is_over_are_past_only():
    command = PREVIOUS.format(pod="geo-1", ns="hotel", container="geo", tail=LOG_TAIL)
    crashed = pod(restarted="geo", restart_s=90)  # 90 s ago, and every pod is ready now
    over = [Finding("geo", "restarted", "past only: all pods ready now", False, 20)]
    [line] = findings({command: f"{at(95)}FTL cmd/geo/main.go:40 > no DB_URL\n"}, [crashed], over)
    text = "past only: logged before a crash 1m ago: FTL cmd/geo/main.go:40 > no DB_URL (x1)"
    assert (line.now, line.text) == (False, text)


def test_the_line_shows_the_errors_logged_now_before_older_worse_ones():
    output = f"{at(300)}FTL cache warmup panicked\n{at(20)}ERR query failed\n"
    [line] = findings({current("geo-1", "geo"): output}, [pod()])
    assert (line.signal, line.text) == (
        "log_error",
        "error in its logs now: ERR query failed (x1, last 20s ago)",
    )


def test_a_fatal_error_in_the_logs_says_so():
    [line] = findings({current("geo-1", "geo"): f"{at(10)}panic: nil map write\n"}, [pod()])
    assert (line.signal, line.text) == (
        "log_fatal",
        "fatal error in its logs now: panic: nil map write (x1, last 10s ago)",
    )


def test_among_workloads_the_one_whose_shown_errors_started_first_comes_first():
    # zeta's first error started 5m ago, api's 100s ago: zeta's line started first.
    zeta = f"{at(300)}ERR sync stalled\n{at(30)}ERR queue full\n{at(20)}ERR sync stalled\n"
    outputs = {current("zeta-1", "zeta"): zeta, current("api-1", "api"): f"{at(100)}ERR lookup slow\n"}
    made = findings(
        outputs, [pod("api-1", "api", containers=("api",)), pod("zeta-1", "zeta", containers=("zeta",))]
    )
    assert [f.component for f in made] == ["zeta", "api"]


# ---------- logs that are gone ----------

# What the kubelet sent live in place of a crashed run's logs (revoke_auth_mongodb-1, 30 Dec).
GONE = "unable to retrieve container logs for containerd://" + "e2d1b33037" * 6
FTL = "FTL cmd/geo/db.go:39 > not authorized on geo-db to execute command"
SYMLINK = (
    'failed to try resolving symlinks in path "/var/log/pods/hotel_geo-1_ab12/geo/0.log": '
    "lstat /var/log/pods/hotel_geo-1_ab12/geo/0.log: no such file or directory"
)


def previous(name: str, container: str) -> str:
    return PREVIOUS.format(pod=name, ns="hotel", container=container, tail=LOG_TAIL)


def crashing(containers: tuple[str, ...] = ("geo",)) -> _Pod:
    return pod(problem="CrashLoopBackOff", restarted="geo", restart_s=20, containers=containers)


def gone_run(outputs: dict[str, str]) -> tuple[list[Finding], SweepReport]:
    report = SweepReport("hotel", NOW)
    found = [Finding("geo", "CrashLoopBackOff", "crashing now", True, 0)]
    return log_findings(FakeReadExecutor(outputs), "hotel", [crashing()], found, report), report


def test_a_crashed_run_whose_logs_are_gone_gives_way_to_the_run_now():
    outputs = {previous("geo-1", "geo"): GONE + "\n", current("geo-1", "geo"): f"{at(5)}{FTL}\n"}
    lines, report = gone_run(outputs)
    assert [(f.signal, f.now, f.text) for f in lines] == [
        ("log_fatal", True, f"fatal error in its logs now: {FTL} (x1, last 5s ago)")
    ]
    assert [(r["command"], r["ok"]) for r in report.reads] == [
        (previous("geo-1", "geo"), False),
        (current("geo-1", "geo"), True),
    ]
    assert report.reads[0]["note"].startswith("no logs: unable to retrieve container logs for containerd://")
    assert "geo" in report.logs_read


def test_a_crashed_run_whose_read_fails_gives_way_to_the_run_now_too():
    lines, report = gone_run({current("geo-1", "geo"): f"{at(5)}{FTL}\n"})
    assert [f.signal for f in lines] == ["log_fatal"]
    assert [r["command"] for r in report.reads] == [previous("geo-1", "geo"), current("geo-1", "geo")]


def test_when_the_run_now_has_no_logs_either_the_workload_has_no_log_line():
    lines, report = gone_run({previous("geo-1", "geo"): GONE + "\n"})  # the read of the run now fails
    assert lines == []
    assert [r["ok"] for r in report.reads] == [False, False]
    assert "geo" not in report.logs_read


def test_a_crashed_run_with_logs_needs_no_other_read():
    reads = FakeReadExecutor({previous("geo-1", "geo"): f"{at(25)}{FTL}\n"})
    log_findings(reads, "hotel", [crashing()], [], SweepReport("hotel", NOW))
    assert reads.calls == [previous("geo-1", "geo")]


def test_only_a_crashed_runs_read_carries_the_run_now_of_the_container_that_crashed():
    [read] = plan([crashing(containers=("proxy", "geo"))], {"geo": 0}, "hotel")
    assert read.instead == current("geo-1", "geo") and is_read_only(read.instead)
    [running] = plan([pod()], {}, "hotel")
    assert running.instead == ""


@pytest.mark.parametrize("notice", [GONE, f"{at(1)}{GONE}", SYMLINK], ids=["gone", "with-time", "symlink"])
def test_the_kubelets_answer_in_place_of_logs_is_no_error_and_no_logs(notice):
    report = SweepReport("hotel", NOW)
    command = current("geo-1", "geo")
    reads = FakeReadExecutor({command: notice + "\n"})
    assert log_findings(reads, "hotel", [pod()], [], report) == []
    assert reads.calls == [command]  # a run that did not crash has no other run to read
    assert (report.reads[0]["ok"], report.reads[0]["note"][:9]) == (False, "no logs: ")
    assert "geo" not in report.logs_read


def test_a_notice_among_real_lines_is_dropped_and_the_lines_are_kept():
    report = SweepReport("hotel", NOW)
    output = f"{GONE}\n{at(300)}ERR query failed\n"
    [line] = log_findings(FakeReadExecutor({current("geo-1", "geo"): output}), "hotel", [pod()], [], report)
    assert line.text == "past only: error in its logs: ERR query failed (x1, last 5m ago)"
    assert (report.reads[0]["ok"], report.reads[0]["note"]) == (True, "")


def test_an_app_line_that_only_uses_the_same_words_is_still_an_error():
    output = f"{at(10)}ERR sidecar: unable to retrieve container logs for containerd://abc123\n"
    [line] = findings({current("geo-1", "geo"): output}, [pod()])
    assert "unable to retrieve container logs" in line.text
