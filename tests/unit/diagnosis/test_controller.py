import json

import pytest

from argus.diagnosis.core.config import DiagnosisConfig
from argus.diagnosis.core.models import Candidate, DiagContext, HypothesisSpec
from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.scorer import RuleScorer
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor

CTX = DiagContext(
    namespace="demo", candidates=[Candidate(service="frontend", weight=1.5), Candidate(service="cart")]
)
FRONTEND_DEPLOYMENT = "kubectl get deployment frontend -n demo -o json"
CART_DEPLOYMENT = "kubectl get deployment cart -n demo -o json"
REFUTE_ALL = {"H1": "strong-refute", "H2": "strong-refute", "H3": "strong-refute"}


def test_example_a_stops_on_h1_after_one_read():
    llm = FakeLLM(
        {"score": [{"verdicts": {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}}]}
    )
    reads = FakeReadExecutor({FRONTEND_DEPLOYMENT: "env: CART_ADDR missing"})
    result = Controller(llm=llm, reads=reads).run(CTX)
    assert result.report.stop_reason == "confident"
    top, p = result.belief.ranked()[0]
    assert top == "H1" and p >= 0.80
    assert reads.calls == [FRONTEND_DEPLOYMENT]


def test_example_b_backtracks_through_h0_to_h4():
    llm = FakeLLM(
        {
            "score": [
                {"verdicts": REFUTE_ALL},
                {
                    "verdicts": {
                        **REFUTE_ALL,
                        "H4": "strong-support",
                        "H5": "strong-refute",
                        "H6": "strong-refute",
                    }
                },
            ]
        }
    )
    reads = FakeReadExecutor(
        {FRONTEND_DEPLOYMENT: "env looks fine", CART_DEPLOYMENT: "env: REDIS_ADDR missing"}
    )
    result = Controller(llm=llm, reads=reads).run(CTX)
    assert [h["event"] for h in result.belief.history].count("rehypothesize") == 1
    top, p = result.belief.ranked()[0]
    assert top == "H4" and result.hypotheses["H4"].component == "cart"
    # One strong-support after a backtrack reaches ~0.77: H4 leads, but below theta, so it's flagged.
    assert 0.7 < p < 0.8 and result.report.low_confidence
    assert reads.calls == [FRONTEND_DEPLOYMENT, CART_DEPLOYMENT]


def test_no_llm_no_cluster_ends_low_confidence_without_crashing():
    result = Controller().run(CTX)
    assert result.report.low_confidence
    assert all(is_read_only(e.command) for e in result.evidence)


def test_read_budget_is_respected():
    result = Controller(config=DiagnosisConfig(max_reads=2)).run(CTX)
    assert len(result.evidence) <= 2 and result.report.stop_reason == "budget"


def test_empty_context_reports_why():
    result = Controller().run(DiagContext(namespace="demo", notes="M1 ingest failed"))
    assert result.report.stop_reason == "no hypotheses: M1 ingest failed"


def test_round_budget_stops_before_drafting_another_round():
    # max_rehyp alone would allow a second draft round; max_rounds=1 must stop it first.
    cfg = DiagnosisConfig(max_rounds=1, max_rehyp=5)
    reads = FakeReadExecutor({FRONTEND_DEPLOYMENT: "ok", CART_DEPLOYMENT: "ok"})
    result = Controller(config=cfg, reads=reads).run(CTX)
    assert result.report.stop_reason == "budget" and result.report.low_confidence
    assert len(result.hypotheses) == 3  # only the first round was drafted
    assert CART_DEPLOYMENT not in reads.calls  # cart is only drafted in round 2


class _SlowReads(FakeReadExecutor):
    def __init__(self, outputs, clock):
        super().__init__(outputs)
        self.clock = clock

    def run(self, command):
        self.clock["now"] += 2  # the read takes longer than the whole budget
        return super().run(command)


def test_deadline_crossed_by_a_read_skips_scoring(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("argus.diagnosis.loop.controller.time.monotonic", lambda: clock["now"])
    llm = FakeLLM({"score": [{"verdicts": {"H1": "strong-support", "H2": "strong-refute"}}]})
    reads = _SlowReads({FRONTEND_DEPLOYMENT: "env: CART_ADDR missing"}, clock)
    result = Controller(config=DiagnosisConfig(wall_clock_s=1), llm=llm, reads=reads).run(CTX)
    assert result.report.stop_reason == "budget" and result.report.low_confidence
    assert llm.usage["calls"] == 0  # no LLM call started after the budget ran out


def test_deadline_crossed_by_scoring_is_not_confident(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("argus.diagnosis.loop.controller.time.monotonic", lambda: clock["now"])

    class SlowLLM(FakeLLM):
        def structured(self, task, schema, **variables):
            if task == "score":  # only the grading is slow: the draft (rules) and the read are in time
                clock["now"] += 2  # the score call takes longer than the whole budget
            return super().structured(task, schema, **variables)

    llm = SlowLLM(
        {"score": [{"verdicts": {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}}]}
    )
    reads = FakeReadExecutor({FRONTEND_DEPLOYMENT: "env: CART_ADDR missing"})
    result = Controller(config=DiagnosisConfig(wall_clock_s=1), llm=llm, reads=reads).run(CTX)
    assert reads.calls == [FRONTEND_DEPLOYMENT] and llm.usage["calls"] == 1  # it got as far as grading
    assert result.report.stop_reason == "budget" and result.report.low_confidence


def test_rule_scorer_reads_the_evidence_when_there_is_no_llm():
    symptom = "frontend: log_error (CART_ADDR environment variable not set)"
    ctx = CTX.model_copy(update={"symptoms": [symptom]})
    frontend = {"spec": {"template": {"spec": {"containers": [{"name": "frontend", "image": "otel/demo"}]}}}}
    reads = FakeReadExecutor({FRONTEND_DEPLOYMENT: json.dumps(frontend)})  # no env at all
    result = Controller(reads=reads, scorer=RuleScorer()).run(ctx)
    first_update = next(s for s in result.belief.history if s["event"] == "update")
    assert first_update["verdicts"] == {"H1": "strong-support"}


def test_without_a_scorer_no_llm_stays_neutral():
    reads = FakeReadExecutor({FRONTEND_DEPLOYMENT: "image: otel/demo:frontend"})
    result = Controller(reads=reads).run(CTX)
    assert all(s.get("verdicts", {}) == {} for s in result.belief.history)


class ScriptedGenerator:
    """Round 1: one guess on `a`. Round 2: one guess on the origin and one on an off-path service."""

    def __init__(self):
        self.rounds = [
            [HypothesisSpec(component="a", layer="x", fault="f1", test="kubectl get pods -n demo")],
            [
                HypothesisSpec(component="origin", layer="x", fault="f2", test="kubectl get svc -n demo"),
                HypothesisSpec(component="other", layer="x", fault="f3", test="kubectl get ep -n demo"),
            ],
        ]

    def draft(self, ctx, k, refuted=frozenset(), next_id=1):
        specs = self.rounds.pop(0) if self.rounds else []
        return [s.model_copy(update={"id": f"H{next_id + i}"}) for i, s in enumerate(specs)]


def test_backtracking_shares_h0_by_graph_weight():
    ctx = DiagContext(
        namespace="demo",
        candidates=[
            Candidate(service="a", weight=1.0),
            Candidate(service="origin", weight=1.5),
            Candidate(service="other", weight=0.5),
        ],
    )
    llm = FakeLLM({"score": [{"verdicts": {"H1": "strong-refute"}}]})
    reads = FakeReadExecutor({"kubectl get pods -n demo": "pods look fine"})
    result = Controller(llm=llm, reads=reads, generator=ScriptedGenerator()).run(ctx)

    added = next(e for e in result.belief.history if e["event"] == "rehypothesize")["belief"]
    assert added["H2"] == pytest.approx(3 * added["H3"])  # 1.5 vs 0.5: the graph prior survives backtracking


def test_backtracking_shares_h0_equally_when_graph_priors_are_off():
    ctx = DiagContext(
        namespace="demo",
        candidates=[
            Candidate(service="a"),
            Candidate(service="origin", weight=1.5),
            Candidate(service="other"),
        ],
    )
    llm = FakeLLM({"score": [{"verdicts": {"H1": "strong-refute"}}]})
    cfg = DiagnosisConfig(graph_priors="off")
    reads = FakeReadExecutor({"kubectl get pods -n demo": "pods look fine"})
    result = Controller(cfg, llm=llm, reads=reads, generator=ScriptedGenerator()).run(ctx)

    added = next(e for e in result.belief.history if e["event"] == "rehypothesize")["belief"]
    assert added["H2"] == pytest.approx(added["H3"])
