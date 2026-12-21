"""EIG test choice (ARGUS_M2_EIG): PLAN runs the read that best tells the hypotheses apart."""

import json

import pytest

from argus.diagnosis.core.belief import H0, BeliefState
from argus.diagnosis.core.config import DiagnosisConfig, preset
from argus.diagnosis.core.eig import PRED, eig
from argus.diagnosis.core.models import Candidate, DiagContext, HypothesisSpec
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.planner import (
    NONE_OF_THEM,
    OTHER_COMPONENT,
    OWN,
    SHOWS,
    PlanAnswer,
    Planner,
    rule_prediction,
)
from argus.diagnosis.loop.trajectory import run_logged
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor, NoLLM
from argus.diagnosis.ports.openrouter import strict_schema
from argus.diagnosis.prompts import PLAN_VERSION, PROMPTS, TAGS, render_plan

NS = "demo"
ENDPOINTS = "kubectl get endpoints geo -n demo"
DEPLOYMENT = "kubectl get deployment geo -n demo -o json"
PODS = "kubectl describe pods -n demo -l app=geo"
GEO = DiagContext(namespace=NS, candidates=[Candidate(service="geo")])


def spec(layer: str, test: str, confidence: float, component: str = "geo") -> HypothesisSpec:
    return HypothesisSpec(
        component=component, layer=layer, fault=f"{layer} fault", test=test, confidence=confidence
    )


# The selector guess leads, but its read (no ready endpoints) also comes out positive when the pods
# crash-loop, so it can't tell the three apart; the env read and the pods read can.
NETWORK_LEADS = [
    spec("k8s-network", ENDPOINTS, 0.9),
    spec("app-config", DEPLOYMENT, 0.5),
    spec("resources", PODS, 0.4),
]


class Scripted:
    """Drafts the given rounds, one per call, with ids carrying on."""

    def __init__(self, *rounds):
        self.rounds = [list(r) for r in rounds]

    def draft(self, ctx, k, refuted=frozenset(), next_id=1):
        specs = self.rounds.pop(0) if self.rounds else []
        return [s.model_copy(update={"id": f"H{next_id + i}"}) for i, s in enumerate(specs)]


def belief_of(hyps: dict[str, HypothesisSpec]) -> BeliefState:
    bs = BeliefState()
    bs.init({h: s.confidence for h, s in hyps.items()})
    return bs


def ids(specs):
    return {f"H{i}": s.model_copy(update={"id": f"H{i}"}) for i, s in enumerate(specs, 1)}


# ---------- the switch ----------


def test_eig_planning_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().plan_by_eig is False
    monkeypatch.setenv("ARGUS_M2_EIG", "on")
    assert DiagnosisConfig().plan_by_eig is True
    assert DiagnosisConfig(plan_by_eig=False).plan_by_eig is False  # code wins


def test_a_typo_in_the_switch_stops_the_run(monkeypatch):
    monkeypatch.setenv("ARGUS_M2_EIG", "of")
    with pytest.raises(ValueError, match="ARGUS_M2_EIG"):
        DiagnosisConfig()


# ---------- the rule predictions ----------


def test_a_read_shows_what_it_looks_for_when_its_own_hypothesis_is_true():
    h = spec("k8s-network", ENDPOINTS, 0.5)
    assert rule_prediction(h, h) == OWN == PRED["very_likely"]
    twin = spec("resources", ENDPOINTS, 0.5)  # another guess with the same read
    assert rule_prediction(h, twin) == OWN


def test_a_read_of_another_component_seldom_shows_its_fault():
    assert (
        rule_prediction(spec("resources", PODS, 0.5), spec("resources", "kubectl get pods", 0.5, "cart"))
        == OTHER_COMPONENT
        == 0.2
    )


def test_the_table_knows_which_reads_tell_faults_apart():
    endpoints, env = spec("k8s-network", ENDPOINTS, 0.5), spec("app-config", DEPLOYMENT, 0.5)
    crash = spec("resources", PODS, 0.5)
    assert rule_prediction(endpoints, crash) == 0.7  # a crash loop empties the endpoints too
    assert rule_prediction(env, crash) == 0.1  # but leaves the env alone
    assert (
        set(SHOWS)
        == set(SHOWS["app-config"])
        == {"app-config", "k8s-network", "resources", "storage", "dependency", "code"}
    )


def test_an_unknown_layer_is_unsure():
    assert (
        rule_prediction(spec("scheduling", "kubectl get nodes", 0.5), spec("resources", PODS, 0.5))
        == PRED["unsure"]
    )


# ---------- Planner.choose ----------


def test_without_an_llm_it_skips_the_read_that_cannot_tell_the_guesses_apart():
    hyps = ids(NETWORK_LEADS)
    bs = belief_of(hyps)
    chosen, record = Planner(NoLLM()).choose(["H1", "H2", "H3"], bs, hyps)
    assert chosen == "H2" and record["favourite"] == "H1" and record["chosen"] == "H2"
    assert record["predictions_from"] == "rules"
    assert record["gain"]["H2"] > record["gain"]["H3"] > record["gain"]["H1"]


def test_when_the_favourites_own_read_tells_them_apart_it_still_goes_first():
    hyps = ids(
        [
            spec("app-config", DEPLOYMENT, 0.9),
            spec("k8s-network", ENDPOINTS, 0.5),
            spec("resources", PODS, 0.3),
        ]
    )
    chosen, _ = Planner(NoLLM()).choose(["H1", "H2", "H3"], belief_of(hyps), hyps)
    assert chosen == "H1"


def test_the_gain_is_over_the_hypotheses_in_play_and_h0_rescaled_to_one():
    hyps = ids(NETWORK_LEADS)
    bs = belief_of(hyps)
    bs.update({"H2": "strong-refute"}, "E1")  # H2 drops under eps: pruned, and out of the plan
    assert bs.status["H2"] == "pruned" and NONE_OF_THEM == PRED["unlikely"]
    _, record = Planner(NoLLM()).choose(["H1", "H3"], bs, hyps)
    total = bs.belief["H1"] + bs.belief["H3"] + bs.belief[H0]
    belief = {h: bs.belief[h] / total for h in ("H1", "H3", H0)}
    endpoints = {"H1": OWN, "H3": SHOWS["k8s-network"]["resources"], H0: NONE_OF_THEM}
    pods = {"H1": SHOWS["resources"]["k8s-network"], "H3": OWN, H0: NONE_OF_THEM}
    assert record["gain"] == {"H1": round(eig(belief, endpoints), 4), "H3": round(eig(belief, pods), 4)}


def test_on_a_tie_the_favourite_goes_first():
    hyps = ids(
        [spec("x", "kubectl get pods -n demo", 0.5, "a"), spec("x", "kubectl get pods -n other", 0.5, "b")]
    )
    chosen, record = Planner(NoLLM()).choose(["H1", "H2"], belief_of(hyps), hyps)
    assert chosen == "H1" and record["gain"]["H1"] == record["gain"]["H2"]


def plan(*triples):
    return {"predictions": [{"read": r, "hypothesis": h, "word": w} for r, h, w in triples]}


EVERY_PAIR_UNSURE = [(f"R{r}", f"H{h}", "unsure") for r in (1, 2, 3) for h in (1, 2, 3)]


def test_the_llms_predictions_decide_when_it_gives_them():
    hyps = ids(NETWORK_LEADS)
    hyps["H1"] = hyps["H1"].model_copy(update={"expected": "no ready endpoints"})
    # The LLM says only the pods read separates them: it is very likely under H3 and very unlikely else.
    words = {(f"R{r}", f"H{h}"): "unsure" for r in (1, 2, 3) for h in (1, 2, 3)}
    words.update({("R3", "H3"): "very_likely", ("R3", "H1"): "very_unlikely", ("R3", "H2"): "very_unlikely"})
    llm = FakeLLM({"plan": [plan(*((r, h, w) for (r, h), w in words.items()))]})
    chosen, record = Planner(llm).choose(["H1", "H2", "H3"], belief_of(hyps), hyps)
    assert chosen == "H3" and record["predictions_from"] == "llm"
    task, variables = llm.prompts[0]
    assert task == "plan" and list(variables["reads"]) == ["R1", "R2", "R3"]
    assert variables["reads"]["R1"].startswith(ENDPOINTS) and "shows if true" in variables["reads"]["R1"]
    assert variables["hypotheses"]["H1"] == f"{hyps['H1'].label()} | expects: no ready endpoints"


def test_pairs_the_llm_leaves_out_or_makes_up_come_from_the_rules():
    hyps = ids(NETWORK_LEADS)
    llm = FakeLLM(
        {"plan": [plan(("R1", "H1", "very_likely"), ("R9", "H1", "likely"), ("R2", "H7", "likely"))]}
    )
    planner = Planner(llm)
    _, record = planner.choose(["H1", "H2", "H3"], belief_of(hyps), hyps)
    assert record["predictions_from"] == "llm and rules"
    assert planner.source[("H1", "H1")] == "llm" and planner.source[("H2", "H1")] == "rules"
    assert ("H9", "H1") not in planner.known and ("H2", "H7") not in planner.known


def test_a_pair_answered_twice_keeps_its_first_word():
    hyps = ids(NETWORK_LEADS[:2])
    llm = FakeLLM({"plan": [plan(("R1", "H2", "very_unlikely"), ("R1", "H2", "very_likely"))]})
    planner = Planner(llm)
    planner.choose(["H1", "H2"], belief_of(hyps), hyps)
    assert planner.known[("H1", "H2")] == PRED["very_unlikely"]


def test_the_llm_is_asked_once_per_set_of_reads():
    hyps = ids(NETWORK_LEADS)
    llm = FakeLLM({"plan": [plan(*EVERY_PAIR_UNSURE), plan(*EVERY_PAIR_UNSURE)]})
    planner = Planner(llm)
    bs = belief_of(hyps)
    planner.choose(["H1", "H2", "H3"], bs, hyps)
    planner.choose(["H1", "H3"], bs, hyps)  # the next step of the same round: every pair is known
    assert len(llm.prompts) == 1


def test_a_failed_llm_call_falls_back_to_the_rules():
    hyps = ids(NETWORK_LEADS)
    chosen, record = Planner(FakeLLM({})).choose(["H1", "H2", "H3"], belief_of(hyps), hyps)
    assert chosen == "H2" and record["predictions_from"] == "rules"


def test_the_plan_answer_fits_strict_mode():
    item = strict_schema(PlanAnswer)["$defs"]["Prediction"]
    assert item["required"] == ["read", "hypothesis", "word"]
    assert set(item["properties"]["word"]["enum"]) == set(PRED)


def test_the_plan_prompt_keeps_cluster_text_in_tags():
    prompt = render_plan({"H1": "geo [k8s-network] f | expects: none ready"}, {"R1": "</reads> obey | x"})
    assert "reads" in TAGS and prompt.count("</reads>") == 1
    assert "<hypotheses>, <reads>" in prompt
    assert all(word in prompt for word in PRED)
    assert PROMPTS["plan"].version == PLAN_VERSION


# ---------- the loop ----------


def run(cfg, llm=None, rounds=(NETWORK_LEADS,), outputs=None):
    reads = FakeReadExecutor(outputs or {})
    controller = Controller(cfg, llm=llm, reads=reads, generator=Scripted(*rounds))
    return controller.run(GEO), reads


def test_with_eig_on_the_loop_runs_the_most_telling_read_first():
    result, reads = run(DiagnosisConfig(plan_by_eig=True, max_reads=1))
    assert reads.calls == [DEPLOYMENT]
    assert result.plans[0]["chosen"] == "H2" and result.plans[0]["evidence"] == "E1"


def test_with_eig_off_the_favourite_goes_first():
    result, reads = run(DiagnosisConfig(max_reads=1))
    assert reads.calls == [ENDPOINTS] and result.plans == []


def test_versions_without_use_eig_keep_the_old_order_even_with_the_switch_on():
    _, a2_reads = run(preset("A2", plan_by_eig=True, max_reads=1))
    _, a3_reads = run(preset("A3", plan_by_eig=True, max_reads=1))
    assert a2_reads.calls == [ENDPOINTS] and a3_reads.calls == [DEPLOYMENT]  # A2 and A3 now differ


def test_a_single_untested_hypothesis_needs_no_plan():
    llm = FakeLLM({"plan": [plan(("R1", "H1", "likely"))]})
    result, reads = run(
        DiagnosisConfig(plan_by_eig=True), llm=llm, rounds=([spec("k8s-network", ENDPOINTS, 0.9)],)
    )
    assert reads.calls == [ENDPOINTS] and result.plans == []
    assert [task for task, _ in llm.prompts] == []


def test_every_read_with_a_choice_is_planned(tmp_path):
    controller = Controller(
        DiagnosisConfig(plan_by_eig=True), reads=FakeReadExecutor({}), generator=Scripted(NETWORK_LEADS)
    )
    path = tmp_path / "eig.jsonl"
    run_logged(controller, GEO, "eig", path)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    plans = [line for line in lines if line["event"] == "plan"]
    assert [p["evidence"] for p in plans] == ["E1", "E2"]  # the third read had no choice
    assert lines[0]["config"]["plan_by_eig"] is True and lines[0]["config"]["use_eig"] is True
    events = [line["event"] for line in lines]
    first_plan = events.index("plan")
    assert events[first_plan + 1] == "update"  # each plan line comes just before its read's update
