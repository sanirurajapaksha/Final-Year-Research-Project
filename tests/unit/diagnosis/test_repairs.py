"""REPAIRS in the FIX step: the sweep's own fix for the top component comes before rules or the LLM."""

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


def test_a_repair_m3_can_check_is_proposed_and_no_llm_is_asked():
    llm = FakeLLM({})  # would raise if the fixer asked it for a template
    outcome = FixProposer(llm).propose(top(), ctx(TOLERATE), [], {})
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
    assert llm.usage["calls"] == 0


def test_the_repair_wins_over_the_layers_own_handling():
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
