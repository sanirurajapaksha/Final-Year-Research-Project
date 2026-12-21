"""TWO CAUSES (ARGUS_M2_TWO_CAUSES): two independent faults at once, each borne out (no LLM).

M2's beliefs add up to one: they assume one root cause. When two independent faults are present, the
belief can't hold both: either it splits and neither reaches theta, or the first cause keeps nearly all
of it and a guess about the second, drafted later from what little H0 had left, stays small however
well its reads bear it out. So the belief share can't say whether a second cause is real. What each
guess's own evidence says can: the product of the multipliers the reads gave it (its likelihood ratio
against no evidence at all), which normalising never touches.

SREGym's judge asks for every component the ground truth names, and also that nothing else is blamed,
so a second cause is named only when the reads show it. The top guess T and another guess S are both
the answer when:
- borne out: each one's own read supported it, no read strongly refuted it, and all its reads together
  back it at least as much as one strong-support does;
- independent: S's component is one T doesn't explain, and T's is one S doesn't (loop/coverage.py):
  neither calls the other, and neither's problem lines name the other.
S is the guess M2 believes most after T that meets both. Anything less stays one cause, as before.
"""

from argus.diagnosis.core.belief import H0, BeliefState
from argus.diagnosis.core.models import DiagContext, Evidence, HypothesisSpec
from argus.diagnosis.loop.coverage import coverage

SUPPORT = {"weak-support", "strong-support"}


def second_cause(
    bs: BeliefState, hyps: dict[str, HypothesisSpec], evidence: list[Evidence], ctx: DiagContext
) -> str | None:
    """The id of a second cause alongside the top guess, or None when there is none."""
    ranked = [h for h, _ in bs.ranked() if h != H0]
    if not ranked or not borne_out(ranked[0], bs, evidence):
        return None
    cause = hyps[ranked[0]].component
    left_out = coverage(cause, ctx)["unexplained"]
    for h in ranked[1:]:
        other = hyps[h].component
        if other in left_out and cause in coverage(other, ctx)["unexplained"] and borne_out(h, bs, evidence):
            return h
    return None


def borne_out(h: str, bs: BeliefState, evidence: list[Evidence]) -> bool:
    """A read aimed at `h` supported it, no read strongly refuted it, and together its reads back it at
    least as much as one strong-support."""
    aimed = {e.id for e in evidence if e.hyp_id == h}
    lam = bs.params.lam
    own, ratio = False, 1.0
    for step in bs.history:
        verdict = step.get("verdicts", {}).get(h)
        if verdict is None:
            continue
        if verdict == "strong-refute":
            return False
        own = own or (step.get("evidence") in aimed and verdict in SUPPORT)
        ratio *= lam[verdict] ** step.get("damp", 1.0)
    return own and ratio >= lam["strong-support"]
