"""REPAIRS in the FIX step: the model chooses the sweep's own fix or another; without one, it is used."""

from argus.contracts import GateDecision, SafetyVerdict
from argus.diagnosis.core.models import DiagContext, HypothesisSpec, Repair
from argus.diagnosis.loop.llm_fixer import FixProposer
from argus.diagnosis.ports.fakes import FakeLLM

PATCH = (
    "kubectl patch deployment geo -n hotel -p "
    '\'{"spec":{"template":{"spec":{"tolerations":[{"key":"sre-fault","operator":"Equal","value":"blocked",'
    '"effect":"NoSchedule"}]}}}}\''
)
TOLERATE = Repair(command=PATCH, checked=True, why="let geo's pods tolerate sre-fault=blocked:NoSchedule")
DELETE_POLICY = Repair(
    command="kubectl delete networkpolicy deny-geo -n hotel",
    checked=False,
    why="delete network policy deny-geo, which cuts geo off",
)


def top(layer: str = "k8s-network") -> HypothesisSpec:
    return HypothesisSpec(id="H1", component="geo", layer=layer, fault="f", test="kubectl get pods -n hotel")


def ctx(repair: Repair | None) -> DiagContext:
    return DiagContext(namespace="hotel", repairs={"geo": repair} if repair else {})


def answer(template: str, target: str = "geo", rationale: str = "the taint keeps geo off the node") -> dict:
    return {
        "template": template,
        "target": target,
        "var": "",
        "value": "",
        "cited": ["S1"],
        "rationale": rationale,
    }


def test_without_a_model_the_sweeps_fix_is_the_fallback():
    outcome = FixProposer().propose(top(), ctx(TOLERATE), [], {})
    assert outcome.action is not None and outcome.source == "rules"
    assert (outcome.action.command, outcome.action.is_write, outcome.action.target_namespace) == (
        PATCH,
        True,
        "hotel",
    )
    assert (
        outcome.action.rationale
        == "let geo's pods tolerate sre-fault=blocked:NoSchedule (geo [k8s-network] f)"
    )


def test_the_model_is_offered_the_sweeps_fix_and_chooses_it():
    llm = FakeLLM({"fix": [answer("sweep-fix")]})
    outcome = FixProposer(llm).propose(top(), ctx(TOLERATE), [], {})
    assert outcome.action is not None and outcome.source == "llm"
    assert outcome.action.command == PATCH  # built from the cluster's values, not written by the model
    assert outcome.action.rationale == "the taint keeps geo off the node [evidence: S1] (geo [k8s-network] f)"
    offered = llm.prompts[0][1]["templates"]
    assert [t["id"] for t in offered] == ["sweep-fix", "restart"]
    assert PATCH in offered[0]["does"] and "M3 can check it" in offered[0]["does"]


def test_the_model_may_choose_another_template_or_none():
    restart = FixProposer(FakeLLM({"fix": [answer("restart")]})).propose(top(), ctx(TOLERATE), [], {})
    assert (
        restart.action is not None
        and restart.action.command == "kubectl rollout restart deployment/geo -n hotel"
    )
    none = FixProposer(FakeLLM({"fix": [answer("none", rationale="needs a person")]})).propose(
        top(), ctx(TOLERATE), [], {}
    )
    assert none.action is None and none.note.startswith("No write: the LLM found no safe fix")


def test_a_wrong_target_for_the_sweeps_fix_is_sent_back_with_the_reason():
    llm = FakeLLM({"fix": [answer("sweep-fix", target="frontend"), answer("sweep-fix")]})
    outcome = FixProposer(llm).propose(top(), ctx(TOLERATE), [], {})
    assert outcome.action is not None and outcome.action.command == PATCH
    assert llm.prompts[1][1]["rejected"] == [
        "sweep-fix target=frontend: target must be the diagnosed component geo"
    ]


def test_when_the_model_gives_no_usable_answer_the_sweeps_fix_is_used():
    outcome = FixProposer(FakeLLM({})).propose(top(), ctx(TOLERATE), [], {})
    assert outcome.action is not None and (outcome.action.command, outcome.source) == (PATCH, "rules")


def test_the_model_choosing_a_fix_m3_cannot_check_hands_it_to_a_person():
    outcome = FixProposer(FakeLLM({"fix": [answer("sweep-fix")]})).propose(top(), ctx(DELETE_POLICY), [], {})
    assert outcome.action is None and outcome.for_human is not None
    assert outcome.for_human.command == DELETE_POLICY.command


def test_without_a_model_the_repair_wins_over_the_layers_own_handling():
    # A code fault gets no write by its layer; the sweep's fact about geo still decides the fix.
    outcome = FixProposer().propose(top(layer="code"), ctx(TOLERATE), [], {})
    assert outcome.action is not None and outcome.action.command == PATCH


def test_a_repair_m3_has_no_rule_for_goes_to_a_person_with_the_reason():
    outcome = FixProposer().propose(top(), ctx(DELETE_POLICY), [], {})
    assert outcome.action is None
    assert outcome.for_human is not None and outcome.for_human.command == DELETE_POLICY.command
    assert outcome.note == (
        "M3 has no rule for `kubectl delete networkpolicy deny-geo -n hotel` yet, "
        "so M2 hands this fix to a person."
    )


def test_a_repair_m3_blocked_is_not_proposed_again():
    verdict = SafetyVerdict(command=PATCH, decision=GateDecision.BLOCK, reason="too few pods up")
    outcome = FixProposer().propose(top(), ctx(TOLERATE), [], {PATCH: verdict})
    assert outcome.action is None
    assert outcome.note.startswith(f"M3 blocked the fix `{PATCH}`: too few pods up")


def test_with_no_repair_for_the_component_the_fix_is_chosen_as_before():
    outcome = FixProposer().propose(top(layer="resources"), ctx(None), [], {})
    assert (
        outcome.action is not None
        and outcome.action.command == "kubectl rollout restart deployment/geo -n hotel"
    )


def test_the_sweeps_fix_is_refused_when_the_model_cites_unknown_evidence_or_m3_blocked_it():
    uncited = dict(answer("sweep-fix"), cited=["E9"])
    llm = FakeLLM({"fix": [uncited, answer("none")]})
    FixProposer(llm).propose(top(), ctx(TOLERATE), [], {})
    assert llm.prompts[1][1]["rejected"] == [
        "sweep-fix target=geo: cites evidence that does not exist: ['E9']"
    ]
    verdict = SafetyVerdict(command=PATCH, decision=GateDecision.BLOCK, reason="too few pods up")
    llm = FakeLLM({"fix": [answer("sweep-fix"), answer("none")]})
    outcome = FixProposer(llm).propose(top(), ctx(TOLERATE), [], {PATCH: verdict})
    assert outcome.action is None
    assert llm.prompts[1][1]["rejected"][-1] == "sweep-fix target=geo: M3 already blocked this exact command"


def test_the_model_is_told_when_the_sweeps_fix_goes_to_a_person():
    llm = FakeLLM({"fix": [answer("none")]})
    FixProposer(llm).propose(top(), ctx(DELETE_POLICY), [], {})
    offered = llm.prompts[0][1]["templates"][0]["does"]
    assert "M3 has no rule for it yet, so it goes to a person" in offered and "M3 can check it" not in offered
