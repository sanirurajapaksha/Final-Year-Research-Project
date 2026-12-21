"""PLAN with ARGUS_M2_EIG on: run the read that best tells the hypotheses apart.

Without it, PLAN runs the test of the hypothesis M2 believes most. That looks for confirmation: the
favourite's read runs first even when it would come out the same whatever the cause (a Service has no ready
endpoints both when its selector is wrong and when its pods crash-loop). With the switch on, the versions
whose use_eig is set run instead the untested hypothesis's read with the highest expected information gain
over the current belief (core/eig.py).

The gain needs, for each read and each hypothesis, how likely the read is to show what it was designed to
find if that hypothesis were the cause. With an LLM one call per round gives these for every pair (prompt
plan-v1); without one, and for any pair it leaves out, rule_prediction gives them from how each kind of
fault shows in Kubernetes. Ties keep the old order, so the favourite still goes first when no read tells the
hypotheses apart better than its own.
"""

from typing import Literal

from pydantic import BaseModel

from argus.diagnosis.core.belief import H0, BeliefState
from argus.diagnosis.core.eig import PRED, rank_tests
from argus.diagnosis.core.models import HypothesisSpec
from argus.diagnosis.ports.base import LLMClient, LLMUnavailable

OWN = PRED["very_likely"]  # the read was designed for this hypothesis (or it has the same command)
OTHER_COMPONENT = 0.2  # a read of one component seldom shows what it looks for when another is the cause
NONE_OF_THEM = PRED["unlikely"]  # H0: the cause is none of the listed hypotheses
UNSURE = PRED["unsure"]  # a layer the table doesn't know

# P(the read of a layer-A hypothesis shows what it looks for | the cause is layer B on the same component).
# Rough values from how each fault shows in Kubernetes, not fitted: an LLM's predictions replace them.
#   app-config (the deployment's env): only a config fault shows a missing or wrong variable.
#   k8s-network (the Service's endpoints): none are ready whenever the pods aren't, so a crash loop from a
#     bad config, a memory limit or a full disk looks the same as a wrong selector.
#   resources (the pods: OOMKilled or CrashLoopBackOff): a bad config and a full disk crash-loop too; a
#     wrong selector leaves the pods running.
#   storage (the crashed container's last log lines: ENOSPC): only a full disk.
#   dependency (the component's errors calling another service) and code (its own errors): a little of each.
SHOWS: dict[str, dict[str, float]] = {
    "app-config": {
        "app-config": 0.9,
        "k8s-network": 0.1,
        "resources": 0.1,
        "storage": 0.1,
        "dependency": 0.1,
        "code": 0.1,
    },
    "k8s-network": {
        "app-config": 0.7,
        "k8s-network": 0.9,
        "resources": 0.7,
        "storage": 0.7,
        "dependency": 0.3,
        "code": 0.5,
    },
    "resources": {
        "app-config": 0.7,
        "k8s-network": 0.1,
        "resources": 0.9,
        "storage": 0.7,
        "dependency": 0.3,
        "code": 0.5,
    },
    "storage": {
        "app-config": 0.1,
        "k8s-network": 0.1,
        "resources": 0.1,
        "storage": 0.9,
        "dependency": 0.1,
        "code": 0.1,
    },
    "dependency": {
        "app-config": 0.5,
        "k8s-network": 0.1,
        "resources": 0.3,
        "storage": 0.1,
        "dependency": 0.9,
        "code": 0.3,
    },
    "code": {
        "app-config": 0.3,
        "k8s-network": 0.1,
        "resources": 0.3,
        "storage": 0.3,
        "dependency": 0.3,
        "code": 0.9,
    },
}
Word = Literal["very_likely", "likely", "unsure", "unlikely", "very_unlikely"]


def rule_prediction(read: HypothesisSpec, cause: HypothesisSpec) -> float:
    """P(the read for `read` shows what it looks for | `cause` is the real cause), without an LLM."""
    if cause.test == read.test:
        return OWN
    if cause.component != read.component:
        return OTHER_COMPONENT
    return SHOWS.get(read.layer, {}).get(cause.layer, UNSURE)


class Prediction(BaseModel):
    read: str
    hypothesis: str
    word: Word


class PlanAnswer(BaseModel):
    """The LLM's predictions: one word per pair of a read id and a hypothesis id."""

    predictions: list[Prediction] = []


class Planner:
    """One run's PLAN step with EIG. It keeps every prediction, so the LLM is asked once per round."""

    def __init__(self, llm: LLMClient) -> None:
        self.llm = llm
        self.known: dict[tuple[str, str], float] = {}  # (read's hypothesis, hypothesis) -> P(read shows it)
        self.source: dict[tuple[str, str], str] = {}  # who gave each prediction: "llm" or "rules"

    def choose(
        self, untested: list[str], bs: BeliefState, hyps: dict[str, HypothesisSpec]
    ) -> tuple[str, dict]:
        """The untested hypothesis whose read runs next, and what the choice was based on (for the log).

        `untested` is in the old order, highest belief first: on a tie the earlier one wins.
        """
        active = bs.active()
        self._fill(untested, active, hyps)
        belief = {h: bs.belief[h] for h in active} | {H0: bs.belief.get(H0, 0.0)}
        total = sum(belief.values())
        belief = {h: b / total for h, b in belief.items()}
        matrix = {r: {h: self.known[(r, h)] for h in active} | {H0: NONE_OF_THEM} for r in untested}
        ranked = rank_tests(belief, matrix)  # a stable sort: equal gains keep the old order
        sources = {self.source[(r, h)] for r in untested for h in active}
        record = {
            "chosen": ranked[0][0],
            "favourite": untested[0],
            "gain": {r: round(g, 4) for r, g in ranked},
            "predictions_from": sources.pop() if len(sources) == 1 else "llm and rules",
        }
        return ranked[0][0], record

    def _fill(self, untested: list[str], active: list[str], hyps: dict[str, HypothesisSpec]) -> None:
        """Predictions for every pair not known yet: from one LLM call, then the rules for any left."""
        missing = [(r, h) for r in untested for h in active if (r, h) not in self.known]
        if not missing:
            return
        reads = {f"R{i}": r for i, r in enumerate(untested, 1)}
        try:
            answer = self.llm.structured(
                "plan",
                PlanAnswer,
                hypotheses={h: f"{hyps[h].label()} | expects: {hyps[h].expected}" for h in active},
                reads={
                    rid: f"{hyps[r].test} | shows if true: {hyps[r].expected}" for rid, r in reads.items()
                },
            )
        except (LLMUnavailable, ValueError):  # no model, or a reply that doesn't fit: the rules decide
            answer = PlanAnswer()
        wanted = set(missing)
        for p in answer.predictions:
            pair = (reads.get(p.read, ""), p.hypothesis)
            if pair in wanted and pair not in self.known:  # an id it made up, or a pair answered twice
                self.known[pair], self.source[pair] = PRED[p.word], "llm"
        for read, cause in missing:
            if (read, cause) not in self.known:
                self.known[(read, cause)] = rule_prediction(hyps[read], hyps[cause])
                self.source[(read, cause)] = "rules"
