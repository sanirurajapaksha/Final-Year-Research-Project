"""CONTROL step: the diagnosis loop. Plain Python makes every decision; the LLM only fills in data.

DRAFT -> PRIOR -> (PLAN -> EXECUTE -> SCORE -> UPDATE -> DECIDE)* -> REHYPOTHESIZE or finish.
With devil's advocate on, the first DECIDE that would stop runs the strongest rival's own read first.
With explain-all on, the first DECIDE that would stop runs a read aimed at a failing component the
cause doesn't explain (loop/coverage.py), if there is one. With two causes on, every DECIDE also ends the
loop when the top guess and a guess about a component it doesn't explain were each borne out by their own
reads (loop/two_causes.py): both are the answer.
"""

import math
import time
from dataclasses import dataclass, field, replace

from pydantic import BaseModel, model_validator

from argus.diagnosis.core.belief import BALANCED, H0, BeliefState
from argus.diagnosis.core.config import DiagnosisConfig
from argus.diagnosis.core.models import (
    Candidate,
    DiagContext,
    DiagnosisReport,
    Evidence,
    HypothesisSpec,
    Verdict,
)
from argus.diagnosis.loop.balance import quoted, read_place, shuffled
from argus.diagnosis.loop.coverage import coverage
from argus.diagnosis.loop.generator import RuleGenerator
from argus.diagnosis.loop.llm_generator import LLMGenerator
from argus.diagnosis.loop.planner import Planner
from argus.diagnosis.loop.two_causes import second_cause
from argus.diagnosis.ports.base import LLMClient, LLMUnavailable, ReadExecutor, guarded_run
from argus.diagnosis.ports.fakes import NoLLM, NullReadExecutor
from argus.diagnosis.prompts import READ_OUTPUT_CAP, clean


class VerdictItem(BaseModel):
    id: str
    verdict: Verdict


class ScoreAnswer(BaseModel):
    """The LLM's reading of one piece of evidence: a verdict word per hypothesis id.

    A list of {id, verdict} rather than a dict, because OpenRouter's strict JSON Schema can't express
    free-form keys. The dict form {"H1": "strong-support"} is still accepted (FakeLLM scripts use it).
    """

    verdicts: list[VerdictItem] = []

    @model_validator(mode="before")
    @classmethod
    def _accept_dict_form(cls, data):
        if isinstance(data, dict) and isinstance(data.get("verdicts"), dict):
            data = {**data, "verdicts": [{"id": h, "verdict": v} for h, v in data["verdicts"].items()]}
        return data

    def by_id(self) -> dict[str, str]:
        """Verdict per id. An id answered twice with different words is dropped (counts as neutral)."""
        out: dict[str, str] = {}
        clash: set[str] = set()
        for item in self.verdicts:
            if item.id in out and out[item.id] != item.verdict:
                clash.add(item.id)
            out.setdefault(item.id, item.verdict)
        return {h: v for h, v in out.items() if h not in clash}


class QuotedVerdict(BaseModel):
    """One hypothesis's verdict with balanced scoring on: the case for and against it, the text of the
    output the verdict rests on, then the word. The LLM writes the fields in this order, so it argues both
    sides before it picks a word."""

    id: str
    case_for: str
    case_against: str
    quote: str
    verdict: Verdict


class QuotedScoreAnswer(BaseModel):
    """The LLM's reading of one piece of evidence with ARGUS_M2_BALANCED_SCORING on."""

    verdicts: list[QuotedVerdict] = []

    def checked(self, output: str) -> tuple[dict[str, str], list[str]]:
        """Verdict per id, and the ids whose support or refute had no real quote.

        A support or refute whose quote isn't in `output` (the read's text as the LLM saw it) counts as
        neutral: the LLM must show the line its verdict rests on, which is where it most often calls
        evidence support when it shows nothing. An id answered twice with different words is dropped.
        """
        out: dict[str, str] = {}
        clash: set[str] = set()
        unquoted: list[str] = []
        for item in self.verdicts:
            word = item.verdict
            if word != "neutral" and not quoted(item.quote, output):
                word = "neutral"
                unquoted += [item.id] if item.id not in unquoted else []
            if item.id in out and out[item.id] != word:
                clash.add(item.id)
            out.setdefault(item.id, word)
        return {h: v for h, v in out.items() if h not in clash}, unquoted


@dataclass
class LoopResult:
    belief: BeliefState
    hypotheses: dict[str, HypothesisSpec]
    evidence: list[Evidence]
    report: DiagnosisReport
    plans: list[dict] = field(default_factory=list)  # each PLAN choice by information gain (ARGUS_M2_EIG)
    challenge: dict | None = None  # the rival's read before the first stop (ARGUS_M2_DEVILS_ADVOCATE)
    coverage: dict | None = None  # what the cause explained at the first stop (ARGUS_M2_EXPLAIN_ALL)
    second: str | None = None  # the second, independent cause beside the top guess (ARGUS_M2_TWO_CAUSES)


class Controller:
    def __init__(
        self,
        config: DiagnosisConfig | None = None,
        llm: LLMClient | None = None,
        reads: ReadExecutor | None = None,
        generator=None,
        scorer=None,
    ) -> None:
        self.cfg = config or DiagnosisConfig()
        self.llm = llm or NoLLM()
        self.reads = reads or NullReadExecutor()
        rules = RuleGenerator(per_component=self.cfg.per_component, named=bool(self.cfg.fault_rules))
        if generator is not None:
            self.generator = generator
        elif self.cfg.generator == "llm":  # with NoLLM every draft falls straight back to the rules
            self.generator = LLMGenerator(self.llm, fallback=rules, per_component=self.cfg.per_component)
        else:
            self.generator = rules
        self.scorer = scorer  # RuleScorer or None: what scores a read when the LLM can't

    def run(self, ctx: DiagContext) -> LoopResult:
        cfg = self.cfg
        params = cfg.params if cfg.use_h0 else replace(cfg.params, pi0=0.0)
        if cfg.balanced_scoring:  # ARGUS_M2_BALANCED_SCORING: mirror-image multipliers, at most 5
            params = replace(params, lam=dict(BALANCED))
        bs = BeliefState(params=params)
        hyps: dict[str, HypothesisSpec] = {}
        evidence: list[Evidence] = []
        planner = Planner(self.llm) if cfg.plan_by_eig and cfg.use_eig else None  # None: favourite first
        plans: list[dict] = []
        challenge: dict | None = None  # devil's advocate: once, before the first stop
        cover: dict | None = None  # explain-all: once, before the first stop
        tested: set[str] = set()
        rehyps = 0
        rounds = 1  # the first draft is round 1
        deadline = time.monotonic() + cfg.wall_clock_s

        def finish(reason: str, low: bool = False, second: str | None = None) -> LoopResult:
            report = DiagnosisReport(stop_reason=reason, low_confidence=low, usage=dict(self.llm.usage))
            return LoopResult(bs, hyps, evidence, report, plans, challenge, cover, second)

        def check(hyp: HypothesisSpec) -> bool:
            """EXECUTE, SCORE and UPDATE: run the hypothesis's test and weigh what it shows. False when
            the time ran out on the way."""
            tested.add(hyp.id)
            evidence.append(self._execute(hyp, f"E{len(evidence) + 1}"))  # EXECUTE
            if time.monotonic() > deadline:  # the read itself ate the budget: skip the LLM call
                return False
            ev = evidence[-1]
            verdicts, notes = self._score(ev, bs, hyps, ctx)  # SCORE
            bs.update(verdicts, ev.id, self._damp(ev, evidence, hyps), **notes)  # UPDATE
            return time.monotonic() <= deadline  # a late answer must not report "confident"

        # DRAFT + PRIOR
        first = self._draft(ctx, hyps)
        if not first:
            return finish("no hypotheses: " + (ctx.notes or "no candidates"), low=True)
        bs.init({h.id: self._prior(h, ctx) for h in first})

        while True:
            # PLAN: untested hypotheses still in play, highest belief first
            untested = [h for h, _ in bs.ranked() if h in bs.active() and h not in tested]
            if untested:
                if len(evidence) >= cfg.max_reads or time.monotonic() > deadline:
                    return finish("budget", low=True)
                pick = untested[0]  # the favourite, unless information gain picks a more telling read
                if planner is not None and len(untested) > 1:
                    pick, record = planner.choose(untested, bs, hyps)
                    plans.append({"evidence": f"E{len(evidence) + 1}", **record})
                if not check(hyps[pick]):
                    return finish("budget", low=True)
                decision = bs.decide()  # DECIDE
                if decision == "stop" and cfg.devils_advocate and challenge is None:
                    rival = self._rival(bs, hyps, evidence)
                    if rival is not None and len(evidence) < cfg.max_reads:
                        leader = bs.ranked()[0][0]
                        challenge = {
                            "leader": leader,
                            "rival": rival,
                            "evidence": f"E{len(evidence) + 1}",
                            "leader_after": None,  # both stay None if the time runs out before it counts
                            "held": None,
                        }
                        bs.revive(rival)  # a pruned rival must be in play for its own read to count
                        if not check(hyps[rival]):
                            return finish("budget", low=True)
                        decision = bs.decide()
                        challenge["leader_after"] = bs.ranked()[0][0]
                        challenge["held"] = decision == "stop" and challenge["leader_after"] == leader
                if decision == "stop" and cfg.explain_all and cover is None:
                    leader = bs.ranked()[0][0]
                    cause = hyps[leader].component
                    cover = {"leader": leader, "cause": cause, **coverage(cause, ctx)}
                    cover.update(gap=None, checked=None, evidence=None, leader_after=None, held=None)
                    gap = None
                    if len(evidence) < cfg.max_reads:  # nothing unexplained: _gap finds nothing
                        gap = self._gap(cover["unexplained"], bs, hyps, evidence, ctx)
                    if gap is not None:
                        cover.update(gap=gap.component, checked=gap.id, evidence=f"E{len(evidence) + 1}")
                        bs.revive(gap.id)  # a pruned guess must be in play for its own read to count
                        if not check(gap):
                            return finish("budget", low=True)
                        decision = bs.decide()
                        cover["leader_after"] = bs.ranked()[0][0]
                        cover["held"] = decision == "stop" and cover["leader_after"] == leader
                # Two causes: whether or not the top guess would stop alone, a second one it doesn't explain
                # may be borne out too (by the explain-all read, say): then both are the answer.
                if cfg.two_causes and (second := second_cause(bs, hyps, evidence, ctx)) is not None:
                    return finish("two causes", second=second)
                if decision == "stop":
                    return finish("confident")
                # A low belief with rivals still untested just means we haven't looked yet;
                # only H0 leading means the evidence points outside this round's hypotheses.
                if decision == "continue" or bs.ranked()[0][0] != H0:
                    continue
            # REHYPOTHESIZE: H0 leads, or nothing left to test
            if not cfg.backtracking or rehyps >= cfg.max_rehyp:
                return finish("out of hypotheses", low=True)
            if rounds >= cfg.max_rounds:
                return finish("budget", low=True)
            new = self._draft(ctx, hyps)
            if not new:
                return finish("out of hypotheses", low=True)
            bs.add_hypotheses([h.id for h in new], {h.id: self._prior(h, ctx) for h in new})
            rehyps += 1
            rounds += 1

    @staticmethod
    def _rival(bs: BeliefState, hyps: dict[str, HypothesisSpec], evidence: list[Evidence]) -> str | None:
        """Devil's advocate: the guess M2 believes most after its leader, skipping any whose test already
        ran (for it or for another guess). Pruned guesses count: a read aimed at the leader can push a rival
        out without ever looking where the rival points. None when every rival's test has run."""
        ran = {e.command for e in evidence}
        ranked = [h for h, _ in bs.ranked() if h != H0]
        return next((h for h in ranked[1:] if hyps[h].test not in ran), None)

    def _gap(
        self,
        unexplained: list[str],
        bs: BeliefState,
        hyps: dict[str, HypothesisSpec],
        evidence: list[Evidence],
        ctx: DiagContext,
    ) -> HypothesisSpec | None:
        """Explain-all: a guess about a component the cause doesn't explain, whose test hasn't run. The
        component M2 suspects most comes first (the candidates' order); its own best guess is used, pruned
        ones too, else one is drafted for it and joins the belief like a rehypothesized guess."""
        ran = {e.command for e in evidence}
        order = [c.service for c in ctx.candidates if c.service in unexplained]
        order += [c for c in unexplained if c not in order]
        tried = {(h.component, h.fault) for h in hyps.values()} | {
            (h.component, h.layer) for h in hyps.values()
        }
        for component in order:
            mine = [h for h, _ in bs.ranked() if h != H0 and hyps[h].component == component]
            usable = [h for h in mine if hyps[h].test not in ran]
            if usable:
                return hyps[usable[0]]
            here = [c for c in ctx.candidates if c.service == component] or [Candidate(service=component)]
            drafted = self.generator.draft(
                ctx.model_copy(update={"candidates": here}), 1, tried, next_id=len(hyps) + 1
            )
            drafted = [h for h in drafted if h.component == component and h.test not in ran]
            if drafted:
                new = drafted[0]
                hyps[new.id] = new
                bs.add_hypotheses([new.id], {new.id: self._prior(new, ctx)})
                return new
        return None

    def _draft(self, ctx: DiagContext, hyps: dict[str, HypothesisSpec]) -> list[HypothesisSpec]:
        """New hypotheses that repeat nothing already tried; ids carry on from the last round."""
        tried = {(h.component, h.fault) for h in hyps.values()} | {
            (h.component, h.layer) for h in hyps.values()
        }
        new = self.generator.draft(ctx, self.cfg.k, tried, next_id=len(hyps) + 1)
        hyps.update({h.id: h for h in new})
        return new

    def _prior(self, hyp: HypothesisSpec, ctx: DiagContext) -> float:
        """c(confidence) x g(component): the graph prior unless graph_priors is "off". A fault rule's
        hypothesis takes the highest weight of the components it explains (loop/named.py): a database
        that refused geo's login looks healthy itself, but the evidence against it is geo's."""
        weights = {c.service: c.weight for c in ctx.candidates}
        weight = max(weights.get(c, 1.0) for c in [hyp.component, *hyp.explains])
        return max(hyp.confidence, 0.01) * (weight if self.cfg.graph_priors != "off" else 1.0)

    def _execute(self, hyp: HypothesisSpec, evidence_id: str) -> Evidence:
        result = guarded_run(self.reads, hyp.test)
        return Evidence(
            id=evidence_id,
            hyp_id=hyp.id,
            command=hyp.test,
            output=result.output[: self.cfg.max_output_chars],
            ok=result.ok,
        )

    def _score(
        self, ev: Evidence, bs: BeliefState, hyps: dict[str, HypothesisSpec], ctx: DiagContext
    ) -> tuple[dict[str, str], dict]:
        """Verdict per active hypothesis, and notes for the log. A failed read is all neutral; so is
        no/invalid LLM answer, unless a rule scorer is plugged in, which then reads the evidence instead.

        With balanced scoring the LLM sees the hypotheses in a mixed order and must quote the output for
        each support or refute; the ids whose quote wasn't there are noted as "unquoted"."""
        if not ev.ok:
            return {}, {}
        active = bs.active()
        listed = {h: f"{hyps[h].label()} | expects: {hyps[h].expected}" for h in active}
        notes: dict = {}
        try:
            if self.cfg.balanced_scoring:
                quoted_answer = self.llm.structured(
                    "score_quoted",
                    QuotedScoreAnswer,
                    command=ev.command,
                    output=ev.output,
                    hypotheses=shuffled(listed, seed=f"{ev.id} {ev.command}"),
                )
                # Checked against the text as the prompt showed it: secrets and IPs redacted, cut to the cap.
                verdicts, unquoted = quoted_answer.checked(clean(ev.output, READ_OUTPUT_CAP))
                if unquoted := [h for h in unquoted if h in active]:
                    notes["unquoted"] = unquoted
            else:
                answer = self.llm.structured(
                    "score", ScoreAnswer, command=ev.command, output=ev.output, hypotheses=listed
                )
                verdicts = answer.by_id()
        except (LLMUnavailable, ValueError):  # pydantic's ValidationError is a ValueError
            if self.scorer is None:
                return {}, {}
            return self.scorer.score(ev, {h: hyps[h] for h in active}, ctx), {}
        return {h: v for h, v in verdicts.items() if h in active}, notes  # invented ids ignored

    def _damp(self, ev: Evidence, evidence: list[Evidence], hyps: dict[str, HypothesisSpec]) -> float:
        """1/sqrt(n) with balanced scoring, where this read is the n-th good read of its place
        (balance.read_place): reads of one place see the same thing, so each one adds less. 1 otherwise."""
        if not self.cfg.balanced_scoring or not ev.ok:
            return 1.0
        here = read_place(hyps[ev.hyp_id].component, ev.command)
        n = sum(1 for e in evidence if e.ok and read_place(hyps[e.hyp_id].component, e.command) == here)
        return 1 / math.sqrt(n)
