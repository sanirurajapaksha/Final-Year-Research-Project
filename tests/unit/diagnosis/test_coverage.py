"""Explain every symptom (ARGUS_M2_EXPLAIN_ALL): before its first stop, M2 reads a failing component the
cause doesn't explain."""

import json
from datetime import UTC, datetime

import pytest

from argus.contracts import AnomalySignal, SemanticContext
from argus.diagnosis.core.config import FULL_METHOD, PRESETS, DiagnosisConfig, preset
from argus.diagnosis.core.models import Candidate, DiagContext, HypothesisSpec
from argus.diagnosis.loop.context_adapter import adapt
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.coverage import coverage
from argus.diagnosis.loop.trajectory import run_logged
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor

DEPLOYMENT = "kubectl get deployment frontend -n demo -o json"
ENDPOINTS = "kubectl get endpoints frontend -n demo"
PODS = "kubectl describe pods -n demo -l app=frontend"
USER = "kubectl get endpoints user -n demo"
USER_PODS = "kubectl describe pods -n demo -l app=user"
CART = "kubectl get deployment cart -n demo -o json"
OUTPUTS = {
    DEPLOYMENT: "env: CART_ADDR missing",
    ENDPOINTS: "frontend   <none>",
    PODS: "Status: Running",
    USER: "user   <none>",
    USER_PODS: "Status: Running",
    CART: "replicas: 1",
}
ENV = HypothesisSpec(
    component="frontend", layer="app-config", fault="CART_ADDR unset", test=DEPLOYMENT, confidence=0.6
)
SELECTOR = HypothesisSpec(
    component="frontend",
    layer="k8s-network",
    fault="selector matches no pods",
    test=ENDPOINTS,
    confidence=0.3,
)
CRASH = HypothesisSpec(
    component="frontend", layer="resources", fault="pods crash-loop", test=PODS, confidence=0.1
)
NO_USER = HypothesisSpec(component="user", layer="k8s-network", fault="selector matches no pods", test=USER)
USER_CRASH = HypothesisSpec(component="user", layer="resources", fault="pods crash-loop", test=USER_PODS)
CART_DOWN = HypothesisSpec(component="cart", layer="dependency", fault="cart is down", test=CART)
FIRST_ROUND = (ENV, SELECTOR, CRASH)
AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

SETTLES = {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}  # H1 at 0.92: a stop
GAP_FAILS = {"H1": "neutral", "H4": "strong-refute"}
GAP_HOLDS = {"H1": "strong-refute", "H4": "strong-support"}


def ctx(failing=("frontend", "user"), problems=None, links=(), candidates=()) -> DiagContext:
    """frontend's pods are not ready and user has no endpoints, unless `problems` says otherwise."""
    problems = problems or {
        "frontend": [("k8s", "NotReady now: 1/1 pods not ready")],
        "user": [("k8s", "no endpoints now: the service selects app=usr, which no pod has")],
    }
    return DiagContext(
        namespace="demo",
        failing=list(failing),
        problems={c: problems.get(c, [("m1", "")]) for c in failing},
        links=list(links),
        candidates=[Candidate(service=c) for c in candidates],
    )


class Rounds:
    """Drafts the given guesses, one tuple per call, then nothing; records each call's candidates and k."""

    def __init__(self, *rounds):
        self.rounds = [list(r) for r in rounds]
        self.asked: list[tuple[list[str], int]] = []

    def draft(self, ctx, k, tried, next_id):
        self.asked.append(([c.service for c in ctx.candidates], k))
        specs = self.rounds.pop(0) if self.rounds else []
        return [s.model_copy(update={"id": f"H{next_id + i}"}) for i, s in enumerate(specs)]


def controller(*scores, on=True, rounds=(FIRST_ROUND, (NO_USER,)), reads=None, **cfg):
    llm = FakeLLM({"score": [{"verdicts": v} for v in scores]})
    config = DiagnosisConfig(explain_all=on, **cfg)
    return Controller(config, llm=llm, reads=reads or FakeReadExecutor(OUTPUTS), generator=Rounds(*rounds))


def run(*scores, context=None, **kwargs):
    c = controller(*scores, **kwargs)
    return c.run(context or ctx()), c.reads.calls, c


# ---------- what a cause explains ----------


def test_the_cause_and_every_component_that_calls_it_are_explained():
    links = [("frontend", "checkout"), ("checkout", "cart"), ("cart", "redis")]
    context = ctx(failing=("frontend", "checkout", "cart", "redis"), links=links)
    assert coverage("cart", context) == {
        "explained": ["frontend", "checkout", "cart"],  # cart itself, and its callers two hops up
        "unexplained": ["redis"],  # cart calls redis: a fault in cart can't make redis fail
        "unlinked": [],
    }


def test_a_component_whose_lines_name_the_cause_is_explained_by_whole_words_only():
    problems = {
        "frontend": [("log", "dial tcp mongodb-geo:27017: connection refused")],
        "search": [("log", "rpc to geo failed: connection refused")],
        "geo": [("k8s", "CrashLoopBackOff now")],
    }
    known = ("frontend", "search", "geo", "mongodb-geo")  # M2 knows every service, failing or not
    context = ctx(failing=("frontend", "search", "geo"), problems=problems, candidates=known)
    assert coverage("geo", context) == {
        "explained": ["search", "geo"],
        "unexplained": ["frontend"],  # it names mongodb-geo, not geo
        "unlinked": [],
    }
    context = ctx(failing=("frontend", "search", "geo", "mongodb-geo"), problems=problems)
    assert coverage("mongodb-geo", context)["explained"] == ["frontend", "mongodb-geo"]


def test_components_the_causes_own_lines_name_are_explained():
    node = "node NotReady now: kubelet stopped; it runs 2 of this namespace's pods (geo, rate)"
    problems = {
        "kind-worker": [("k8s", node)],
        "geo": [("k8s", "NotReady now")],
        "rate": [("k8s", "NotReady now")],
    }
    context = ctx(failing=("kind-worker", "geo", "rate", "user"), problems=problems)
    assert coverage("kind-worker", context)["explained"] == ["kind-worker", "geo", "rate"]
    assert coverage("kind-worker", context)["unexplained"] == ["user"]


def test_errors_that_name_no_component_are_unlinked_and_errors_that_name_another_are_unexplained():
    problems = {
        "frontend": [("log", "upstream request timeout")],  # a caller: it could be anything below it
        "api": [("log", "api: handler panicked")],  # names only itself
        "search": [("log", "lookup user: no such host")],  # names a component that isn't the cause
        "user": [("k8s", "NotReady now")],
        "cart": [("log", "x"), ("k8s", "NotReady now")],  # its pods have a problem of their own
        "ads": [("m1", "")],  # M1 called it failing and gave no reason
        "geo": [("k8s", "CrashLoopBackOff now")],
    }
    context = ctx(failing=tuple(problems), problems=problems)
    assert coverage("geo", context) == {
        "explained": ["geo"],
        "unexplained": ["search", "user", "cart", "ads"],
        "unlinked": ["frontend", "api"],
    }


def test_the_adapter_hands_the_loop_what_is_failing_its_problems_and_who_calls_whom():
    context = SemanticContext(
        services=["frontend", "geo", "mongodb-geo"],
        failing_services=["frontend", "mongodb-geo", "ads"],
        dependencies=[("frontend", "geo")],
        kept_signals=[
            AnomalySignal(
                service="frontend",
                source="log",
                name="log_error",
                evidence="dial tcp mongodb-geo:27017",
                timestamp=AT,
            ),
            AnomalySignal(
                service="mongodb-geo",
                source="k8s",
                name="CrashLoopBackOff",
                evidence="crashing now",
                timestamp=AT,
            ),
            AnomalySignal(
                service="geo", source="metric", name="latency", evidence="p99 2s", timestamp=AT
            ),  # not failing
        ],
    )
    diag = adapt(context, "demo")
    assert diag.failing == ["frontend", "mongodb-geo", "ads"]
    assert diag.problems == {
        "frontend": [("log", "dial tcp mongodb-geo:27017")],
        "mongodb-geo": [("k8s", "crashing now")],
        "ads": [("m1", "")],
    }
    assert diag.links == [("frontend", "geo"), ("frontend", "mongodb-geo")]  # the error names a crashing one


# ---------- the switch ----------


def test_explain_all_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().explain_all is False
    monkeypatch.setenv("ARGUS_M2_EXPLAIN_ALL", "on")
    assert DiagnosisConfig().explain_all is True
    assert DiagnosisConfig(explain_all=False).explain_all is False
    monkeypatch.setenv("ARGUS_M2_EXPLAIN_ALL", "all of it")
    with pytest.raises(ValueError, match="ARGUS_M2_EXPLAIN_ALL"):
        DiagnosisConfig()


def test_it_is_not_a_preset_flag_so_every_version_gets_it(monkeypatch):
    monkeypatch.setenv("ARGUS_M2_EXPLAIN_ALL", "on")
    assert "explain_all" not in FULL_METHOD
    assert all("explain_all" not in changes for changes in PRESETS.values())
    assert all(preset(name).explain_all for name in PRESETS)


# ---------- the loop ----------


def test_off_m2_stops_on_the_read_that_settles_it():
    result, calls, _ = run(SETTLES, on=False)
    assert calls == [DEPLOYMENT] and result.report.stop_reason == "confident" and result.coverage is None


def test_on_m2_first_reads_the_component_the_cause_does_not_explain_and_stops_when_it_is_cleared():
    result, calls, c = run(SETTLES, GAP_FAILS)
    assert calls == [DEPLOYMENT, USER]
    assert c.generator.asked == [([], 3), (["user"], 1)]  # one guess drafted, for user alone
    assert result.hypotheses["H4"].component == "user"
    assert set(c.llm.prompts[1][1]["hypotheses"]) == {"H1", "H4"}  # the new guess is graded on its read
    assert result.report.stop_reason == "confident" and not result.report.low_confidence
    assert result.coverage == {
        "leader": "H1",
        "cause": "frontend",
        "explained": ["frontend"],
        "unexplained": ["user"],
        "unlinked": [],
        "gap": "user",
        "checked": "H4",
        "evidence": "E2",
        "leader_after": "H1",
        "held": True,
    }


def test_a_component_whose_own_read_bears_it_out_keeps_m2_from_stopping_on_the_first_cause():
    result, calls, _ = run(SETTLES, GAP_HOLDS)
    assert calls == [DEPLOYMENT, USER]
    assert result.coverage["held"] is False
    assert not (result.report.stop_reason == "confident" and result.belief.ranked()[0][0] == "H1")


def test_a_guess_already_drafted_for_the_component_is_used_pruned_or_not():
    rounds = ((ENV, SELECTOR, CRASH, NO_USER.model_copy(update={"confidence": 0.1})),)
    settles = {**SETTLES, "H4": "strong-refute"}  # H1's read also pushed H4 (user) out
    result, calls, c = run(settles, GAP_FAILS, rounds=rounds)
    assert calls == [DEPLOYMENT, USER] and result.coverage["checked"] == "H4"
    assert c.generator.asked == [([], 3)]  # nothing new drafted
    assert [s["revived"] for s in result.belief.history if s["event"] == "revive"] == ["H4"]


def test_a_guess_whose_test_already_ran_is_passed_over_for_a_new_one():
    same_read = NO_USER.model_copy(update={"test": DEPLOYMENT, "confidence": 0.1})
    rounds = ((ENV, SELECTOR, CRASH, same_read), (USER_CRASH,))
    result, calls, _ = run({**SETTLES, "H4": "strong-refute"}, {"H5": "strong-refute"}, rounds=rounds)
    assert calls == [DEPLOYMENT, USER_PODS] and result.coverage["checked"] == "H5"


def test_a_drafted_guess_about_another_component_or_a_read_already_run_is_not_used():
    rounds = (FIRST_ROUND, (CART_DOWN, NO_USER.model_copy(update={"test": DEPLOYMENT})))
    result, calls, _ = run(SETTLES, rounds=rounds)
    assert calls == [DEPLOYMENT] and result.report.stop_reason == "confident"
    assert result.coverage["unexplained"] == ["user"] and result.coverage["gap"] is None


def test_the_component_m2_suspects_most_is_read_first():
    problems = {"frontend": [("k8s", "NotReady now")], "user": [("k8s", "x")], "cart": [("k8s", "y")]}
    context = ctx(
        failing=("frontend", "user", "cart"), problems=problems, candidates=("frontend", "cart", "user")
    )
    rounds = (FIRST_ROUND, (CART_DOWN,))
    result, calls, c = run(SETTLES, {"H4": "strong-refute"}, context=context, rounds=rounds)
    assert c.generator.asked[1] == (["cart"], 1) and calls == [DEPLOYMENT, CART]
    assert result.coverage["unexplained"] == ["user", "cart"]


def test_when_one_component_has_no_guess_to_read_the_next_one_is_tried():
    problems = {"frontend": [("k8s", "NotReady now")], "user": [("k8s", "x")], "cart": [("k8s", "y")]}
    context = ctx(failing=("frontend", "cart", "user"), problems=problems)
    rounds = (FIRST_ROUND, (), (NO_USER,))  # nothing for cart
    result, calls, c = run(SETTLES, GAP_FAILS, context=context, rounds=rounds)
    assert [asked for asked, _ in c.generator.asked[1:]] == [["cart"], ["user"]]
    assert calls == [DEPLOYMENT, USER] and result.coverage["gap"] == "user"


def test_a_component_m2_never_listed_as_a_candidate_still_gets_a_guess():
    result, _, c = run(SETTLES, GAP_FAILS, context=ctx(candidates=("frontend",)))
    assert c.generator.asked[1] == (["user"], 1) and result.coverage["gap"] == "user"


def test_when_the_cause_explains_everything_it_stops_without_another_read():
    linked = ctx(links=[("user", "frontend")])  # user calls frontend
    result, calls, _ = run(SETTLES, context=linked)
    assert calls == [DEPLOYMENT] and result.report.stop_reason == "confident"
    assert result.coverage["unexplained"] == [] and result.coverage["explained"] == ["frontend", "user"]
    assert (result.coverage["gap"], result.coverage["held"]) == (None, None)


def test_unlinked_callers_do_not_hold_up_a_stop():
    problems = {"frontend": [("k8s", "NotReady now")], "user": [("log", "request timed out")]}
    result, calls, _ = run(SETTLES, context=ctx(problems=problems))
    assert calls == [DEPLOYMENT] and result.coverage["unlinked"] == ["user"]


def test_with_the_read_budget_spent_it_stops_without_the_read():
    result, calls, _ = run(SETTLES, max_reads=1)
    assert calls == [DEPLOYMENT] and result.report.stop_reason == "confident"
    assert result.coverage["unexplained"] == ["user"] and result.coverage["gap"] is None


def test_the_last_read_of_the_budget_can_be_the_check():
    result, calls, _ = run(SETTLES, GAP_FAILS, max_reads=2)
    assert calls == [DEPLOYMENT, USER] and result.coverage["held"] is True


def test_the_check_runs_once():
    # user's read held up, so M2 drafted again (cart) and stopped on that read: no second check.
    rounds = (FIRST_ROUND, (NO_USER,), (CART_DOWN,))
    third = {"H1": "strong-support", "H5": "strong-refute"}
    result, calls, _ = run(SETTLES, {"H1": "weak-refute", "H4": "strong-support"}, third, rounds=rounds)
    assert calls == [DEPLOYMENT, USER, CART]
    assert result.coverage["checked"] == "H4" and result.coverage["held"] is False


class SlowUser(FakeReadExecutor):
    def __init__(self, clock):
        super().__init__(OUTPUTS)
        self.clock = clock

    def run(self, command):
        if command == USER:
            self.clock["now"] += 2
        return super().run(command)


def test_a_check_that_runs_out_of_time_is_left_unjudged(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("argus.diagnosis.loop.controller.time.monotonic", lambda: clock["now"])
    c = controller(SETTLES, GAP_FAILS, reads=SlowUser(clock), wall_clock_s=1)
    result = c.run(ctx())
    assert result.report.stop_reason == "budget" and result.report.low_confidence
    assert (result.coverage["evidence"], result.coverage["leader_after"], result.coverage["held"]) == (
        "E2",
        None,
        None,
    )
    assert c.llm.usage["calls"] == 1


def test_with_devils_advocate_too_the_rival_is_read_first_then_the_gap():
    rival_fails = {"H1": "neutral", "H2": "strong-refute"}
    gap_fails = {"H1": "neutral", "H4": "strong-refute"}
    result, calls, _ = run(SETTLES, rival_fails, gap_fails, devils_advocate=True)
    assert calls == [DEPLOYMENT, ENDPOINTS, USER]
    assert result.challenge["held"] is True and result.coverage["checked"] == "H4"
    assert result.coverage["evidence"] == "E3"


# ---------- the trajectory ----------


def logged(c, tmp_path, context=None):
    path = tmp_path / "trajectory.jsonl"
    result, finish = run_logged(c, context or ctx(), "r1", path)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return result, lines, [line["event"] for line in lines], finish


def test_the_trajectory_shows_the_check_just_after_its_read(tmp_path):
    result, lines, events, finish = logged(controller(SETTLES, GAP_HOLDS), tmp_path)
    assert lines[0]["config"]["explain_all"] is True
    i = events.index("coverage")
    assert events[i - 1] == "update" and lines[i - 1]["evidence"] == "E2" and lines[i - 1]["hyp_id"] == "H4"
    assert lines[i] == {"run": "r1", "event": "coverage", **result.coverage}
    assert events.count("coverage") == 1
    assert (finish["unexplained"], finish["gap_checked"], finish["gap_held"]) == (["user"], "user", False)


def test_with_nothing_unexplained_the_trajectory_still_says_what_was_checked(tmp_path):
    _, lines, events, finish = logged(controller(SETTLES), tmp_path, ctx(links=[("user", "frontend")]))
    assert events[-2:] == ["coverage", "finish"]
    assert lines[-2]["unexplained"] == [] and lines[-2]["gap"] is None
    assert (finish["unexplained"], finish["gap_checked"], finish["gap_held"]) == ([], None, None)


def test_without_the_check_the_trajectory_says_so(tmp_path):
    _, lines, events, finish = logged(controller(SETTLES, on=False), tmp_path)
    assert lines[0]["config"]["explain_all"] is False and "coverage" not in events
    assert (finish["unexplained"], finish["gap_checked"], finish["gap_held"]) == (None, None, None)


# ---------- more of what a cause explains, and which guess is read ----------


def test_a_failing_component_with_no_problem_lines_is_unexplained():
    context = DiagContext(namespace="demo", failing=["geo", "user"], problems={"geo": [("k8s", "x")]})
    assert coverage("geo", context)["unexplained"] == ["user"]


def test_an_error_naming_a_component_known_only_from_the_call_graph_needs_explaining():
    problems = {"frontend": [("log", "lookup redis: no such host")], "geo": [("k8s", "x")]}
    context = ctx(failing=("frontend", "geo"), problems=problems, links=[("cart", "redis")])
    assert coverage("geo", context)["unexplained"] == ["frontend"]


def test_a_guess_about_the_component_that_its_own_read_puts_far_ahead_becomes_the_answer():
    # No H0: H1's read puts frontend at 0.86, a stop; user's own guess (H2) then rises to 0.87.
    rounds = ((ENV, NO_USER.model_copy(update={"confidence": 0.4})),)
    flip = {"H1": "strong-refute", "H2": "strong-support"}
    result, calls, _ = run({"H1": "strong-support"}, flip, rounds=rounds, use_h0=False)
    assert calls == [DEPLOYMENT, USER]
    assert (result.coverage["leader_after"], result.coverage["held"]) == ("H2", False)
    assert result.report.stop_reason == "confident" and result.belief.ranked()[0][0] == "H2"


def test_the_components_most_believed_guess_is_read():
    weak, strong = (
        USER_CRASH.model_copy(update={"confidence": 0.05}),
        NO_USER.model_copy(update={"confidence": 0.2}),
    )
    rounds = ((ENV, SELECTOR, CRASH, weak, strong),)
    result, calls, _ = run(SETTLES, {"H5": "strong-refute"}, rounds=rounds)
    assert result.coverage["checked"] == "H5" and calls == [DEPLOYMENT, USER]
