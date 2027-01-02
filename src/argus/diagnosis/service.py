"""M2 entry point: M1's SemanticContext in, ranked hypotheses and proposed actions out.

diagnose() is the only place M2's internal models are turned into the shared contracts:
SWEEP (sweep, if ARGUS_M2_SWEEP is on; second_look, if ARGUS_M2_SECOND_LOOK is on too) ->
ADAPT (context_adapter) -> loop (controller) -> convert (here),
where REPORT (report), or ANSWER (answer) if ARGUS_M2_JUDGE_ANSWER is on, words the top hypothesis.
diagnose_report() runs the same thing and returns plain data for the dashboard.
"""

from argus.config import load_settings
from argus.contracts import (
    DiagnosisResult,
    GateDecision,
    Hypothesis,
    ProposedAction,
    SafetyVerdict,
    SemanticContext,
)
from argus.diagnosis.core.belief import H0
from argus.diagnosis.core.config import DiagnosisConfig
from argus.diagnosis.core.models import DiagContext, Evidence, HypothesisSpec
from argus.diagnosis.loop.answer import AnswerWriter
from argus.diagnosis.loop.context_adapter import adapt
from argus.diagnosis.loop.controller import Controller, LoopResult
from argus.diagnosis.loop.llm_fixer import STOPGAP_NOTE, FixProposer
from argus.diagnosis.loop.report import ReportWriter, top_verdicts
from argus.diagnosis.loop.scorer import RuleScorer
from argus.diagnosis.loop.second_look import second_look
from argus.diagnosis.loop.sweep import run_sweep
from argus.diagnosis.loop.trajectory import live_path, run_and_save
from argus.diagnosis.ports.base import LLMClient, ReadExecutor
from argus.diagnosis.ports.openrouter import llm_from_env

EVIDENCE_CHARS = 200  # how much of each read's output a hypothesis carries as evidence


def diagnose(
    context: SemanticContext,
    feedback: list[SafetyVerdict] | None = None,
    *,
    config: DiagnosisConfig | None = None,
    llm: LLMClient | None = None,
    reads: ReadExecutor | None = None,
) -> DiagnosisResult:
    """Rank root-cause hypotheses and propose the next actions.

    `feedback` carries M3's BLOCK verdicts (with counterexamples) from the previous round.
    M2 never proposes a blocked command again; when it has no other safe fix, it says why
    in the top hypothesis's evidence instead.

    The keyword-only arguments are for tests and the demo. M4 calls diagnose(context) and
    diagnose(context, feedback=...): M2 then runs on its rules, and uses the team's model only when
    ARGUS_M2_USE_LLM is on and ARGUS_LLM_API_KEY / ARGUS_LLM_MODEL are set (opt-in, because those two
    are shared with M3). With no cluster every read is neutral.
    """
    cfg = config or DiagnosisConfig()
    blocked = blocked_verdicts(feedback)
    ctx, result, fixer = _run(context, cfg, llm, reads, len(blocked))
    return to_result(result, ctx, blocked, fixer, cfg.tentative_fixes, cfg.judge_answer)


def diagnose_report(
    context: SemanticContext,
    feedback: list[SafetyVerdict] | None = None,
    *,
    config: DiagnosisConfig | None = None,
    llm: LLMClient | None = None,
    reads: ReadExecutor | None = None,
) -> dict:
    """The same run as diagnose(), as plain data the dashboard can show and a test can check."""
    cfg = config or DiagnosisConfig()
    blocked = blocked_verdicts(feedback)
    ctx, result, fixer = _run(context, cfg, llm, reads, len(blocked))
    diagnosis = to_result(result, ctx, blocked, fixer, cfg.tentative_fixes, cfg.judge_answer)
    return {
        "namespace": ctx.namespace,
        "candidates": [
            {"service": c.service, "weight": c.weight, "role": c.role, "hops": c.hops} for c in ctx.candidates
        ],
        "hypotheses": _hypothesis_rows(result),
        "reads": [
            {"id": e.id, "hypothesis": e.hyp_id, "command": e.command, "ok": e.ok, "output": e.output}
            for e in result.evidence
        ],
        "belief_rounds": _belief_rounds(result),
        "stop_reason": result.report.stop_reason,
        "low_confidence": result.report.low_confidence,
        "report_text": result.report.report_text,
        "report_source": result.report.report_source,
        "llm": _llm_summary(fixer.llm),
        "diagnosis": diagnosis.model_dump(),
    }


def _run(
    context: SemanticContext,
    cfg: DiagnosisConfig,
    llm: LLMClient | None,
    reads: ReadExecutor | None,
    blocked: int = 0,
) -> tuple[DiagContext, LoopResult, FixProposer]:
    if llm is None:  # M4's plain diagnose(context): rules, unless ARGUS_M2_USE_LLM turns the LLM on
        settings = load_settings()
        llm = llm_from_env(settings.llm_model) if settings.m2_use_llm else None
    controller = Controller(cfg, llm=llm, reads=reads, scorer=RuleScorer())
    # SWEEP (ARGUS_M2_SWEEP): M2's own first look at the namespace, added to M1's context; with
    # ARGUS_M2_SWEEP_LOGS, the errors in each workload's logs too.
    swept = run_sweep(controller.reads, cfg.namespace, logs=bool(cfg.sweep_logs)) if cfg.sweep else None
    if swept is not None and cfg.second_look:  # ARGUS_M2_SECOND_LOOK: is what just began still there?
        swept = second_look(controller.reads, swept, logs=bool(cfg.sweep_logs))
    if swept is not None:
        context = swept.merge(context)
    ctx = adapt(context, cfg.namespace, scheme="hop" if cfg.graph_priors == "hop" else "almanac")
    if swept is not None:  # the workloads' kinds, so an answer can name the origin's (loop/answer.py),
        # and the writes that undo what the sweep saw (loop/repairs.py)
        ctx = ctx.model_copy(update={"kinds": swept.kinds, "repairs": swept.repairs})
    fixer = FixProposer(controller.llm, controller.reads, cfg.max_revisions)  # same LLM and cluster
    if cfg.trajectory:  # ARGUS_M2_TRAJECTORY: every step of the loop goes to a file next to the run log
        # `blocked` is how many commands M3 had blocked: 0 is a first diagnosis, more is a re-diagnosis.
        sweep = swept.summary() if swept is not None else None
        return ctx, run_and_save(controller, ctx, live_path(), sweep=sweep, blocked=blocked), fixer
    return ctx, controller.run(ctx), fixer


def to_result(
    result: LoopResult,
    ctx: DiagContext,
    blocked: dict[str, SafetyVerdict],
    fixer: FixProposer | None = None,
    tentative: bool = False,
    judge_answer: bool = False,
) -> DiagnosisResult:
    """Turn the loop's belief state into the contract: hypotheses best first, then actions.

    With `tentative` (DiagnosisConfig.tentative_fixes), an unconfirmed top hypothesis still gets its fix,
    labelled TENTATIVE in its rationale (low confidence when it is below H0 or rho), and M3 checks it.
    With `judge_answer` (DiagnosisConfig.judge_answer), the top hypothesis's root_cause is the ANSWER
    step's statement, its evidence starts with the cluster's lines about the origin, and there is no
    report line: the SREGym agent sends a judge the root_cause and the first evidence lines.
    """
    ranked = [(h, p) for h, p in result.belief.ranked() if h != H0]
    hypotheses = [
        Hypothesis(
            root_cause=result.hypotheses[h].label(),
            probability=round(p, 4),
            evidence=_evidence_lines(h, result.evidence),
        )
        for h, p in ranked
    ]
    actions: list[ProposedAction] = []
    if ranked:
        top = result.hypotheses[ranked[0][0]]
        actions.append(_read_action(top, ctx.namespace))
        fixer = fixer or FixProposer()
        fix, note, lookups = None, "", []
        if not confirmed(result):
            # Test before acting: the reads never confirmed `top`, so M2 proposes only the read
            # that would, and no write M3 might approve. The reason goes where the dashboard shows it.
            note = _unconfirmed_line(result)
            if tentative:
                # Unless tentative fixes are on: then the same fix a confirmation would give goes to M3,
                # labelled, so the safety layer and M4 still run. M3 checks it exactly like any other.
                # A guess the reads nearly ruled out still gets its fix, labelled low confidence.
                outcome = fixer.propose(top, ctx, result.evidence, blocked, confirmed=False)
                lookups = outcome.lookups
                hypotheses[0].evidence.extend(_evidence_lines(top.id, lookups))
                candidate = outcome.action or _unblocked(outcome.for_human, blocked)
                if candidate is not None:
                    strong = worth_a_tentative_fix(result)
                    fix = _labelled_tentative(candidate, ranked[0][1], strong)
                    actions.append(fix)
                    note = _tentative_line(result, strong)
                elif outcome.note:
                    note += f" No tentative fix either: {outcome.note}"
            hypotheses[0].evidence.append(note)
        else:
            # The LLM picks a fix template and its values from the evidence (rules without an LLM);
            # anything M3 blocked last round is never proposed again. The reason for no write, and
            # any extra read the fix needed, go where the dashboard shows them.
            outcome = fixer.propose(top, ctx, result.evidence, blocked)
            fix, note, lookups = outcome.action, outcome.note, outcome.lookups
            hypotheses[0].evidence.extend(_evidence_lines(top.id, lookups))
            if fix is not None:
                actions.append(fix)
                if note:  # e.g. why M2 scales up before restarting
                    hypotheses[0].evidence.append(note)
            elif tentative and outcome.for_human is not None:
                # The fix is a person's call (a full volume), but with tentative fixes on its command
                # still goes to M3, so the safety layer and M4 run. The hand-over in `note` stands.
                expand = _unblocked(outcome.for_human, blocked)
                if expand is not None:
                    actions.append(_labelled_for_human(expand))
                    note = _sent_anyway(note, top.component)
                else:
                    reason = blocked[outcome.for_human.command].reason
                    note += f" M3 blocked this command when checked ({reason})."
                hypotheses[0].evidence.append(note)
            elif note:
                hypotheses[0].evidence.append(note)
        second = result.hypotheses[result.second] if result.second else None
        if second is not None:  # ARGUS_M2_TWO_CAUSES: a second, independent cause, with its own fix
            hypotheses[0].root_cause = f"{top.label()}; and, independently, {second.label()}"
            other = fixer.propose(second, ctx, result.evidence, blocked)
            if other.action is not None and other.action.command not in {a.command for a in actions}:
                actions.append(other.action)
            elif other.note:
                hypotheses[0].evidence.append(f"Second cause {second.component}: {other.note}")
        reads, verdicts = [*result.evidence, *lookups], top_verdicts(result.belief.history, top.id)
        if judge_answer:
            # ANSWER: the decided diagnosis as an RCA judge checks it (where, what with its values, effect),
            # in place of the report, whose fix and "what it affects" a judge could read as blaming others.
            writer = AnswerWriter(fixer.llm)
            answer = writer.write(top, confirmed(result), reads, verdicts, ctx)
            text, source, facts = answer.text, answer.source, answer.facts
            if second is not None:  # both causes, each with its own facts first, so the judge sees both
                more = writer.write(second, True, reads, top_verdicts(result.belief.history, second.id), ctx)
                text += f" Second, independent fault: {more.text}"
                facts = [*facts[:2], *more.facts[:2], *facts[2:], *more.facts[2:]]
            hypotheses[0].root_cause = text
            hypotheses[0].evidence[:0] = facts
        else:
            # REPORT: the decided diagnosis and fix in plain words, first in the top hypothesis's evidence.
            text, source = ReportWriter(fixer.llm).write(
                top,
                ranked[0][1],
                confirmed(result),
                result.report.stop_reason,
                reads,
                verdicts,
                fix,
                note,
                ctx,
            )
            hypotheses[0].evidence.insert(0, f"Report ({source}): {text}")
            if second is not None:
                p = dict(ranked)[second.id]
                hypotheses[0].evidence.insert(1, f"Second, independent cause ({p:.0%}): {second.label()}")
        result.report.report_text, result.report.report_source = text, source
    kept = [a for a in actions if a.command not in blocked]
    return DiagnosisResult(hypotheses=hypotheses, actions=kept)


def confirmed(result: LoopResult) -> bool:
    """The loop stopped because one real hypothesis clearly beat the others and H0 ("none of these"),
    or, with ARGUS_M2_TWO_CAUSES, because two independent ones were each borne out (loop/two_causes.py).

    Only then may M2 propose a write. Running out of hypotheses or budget, or every read failing,
    ends with low confidence: the top hypothesis is then just the least-refuted guess.
    """
    return result.report.stop_reason in ("confident", "two causes") and not result.report.low_confidence


def worth_a_tentative_fix(result: LoopResult) -> bool:
    """The top hypothesis beats H0 ("none of these") and holds at least rho, the belief below which
    the loop itself drafts new hypotheses. A guess the reads nearly ruled out is labelled low confidence."""
    ranked = [(h, p) for h, p in result.belief.ranked() if h != H0]
    if not ranked:
        return False
    top = ranked[0][1]
    return top > result.belief.belief.get(H0, 0.0) and top >= result.belief.params.rho


def _labelled_tentative(action: ProposedAction, probability: float, strong: bool = True) -> ProposedAction:
    """The fix with TENTATIVE first in its rationale: a free-text contract field, so it reaches M3 and M4."""
    how = "unconfirmed" if strong else "low confidence"
    label = f"TENTATIVE ({how}, {probability:.0%}): "
    return action.model_copy(update={"rationale": label + action.rationale})


def _sent_anyway(note: str, component: str) -> str:
    """Why a person gets the command (a stopgap restart, when the fixer gave no reason), then that
    tentative fixes send it to M3 all the same: the second sentence never stands alone."""
    reason = note.strip() or STOPGAP_NOTE.format(component=component)
    sent = "Tentative fixes are on, so M2 also sends this command to M3 for checking; a person still decides."
    return f"{reason} {sent}"


def _labelled_for_human(action: ProposedAction) -> ProposedAction:
    """A person's fix sent to M3 anyway, with that said first in its rationale."""
    label = "FOR A HUMAN (sent to M3 for checking only): "
    return action.model_copy(update={"rationale": label + action.rationale})


def _unblocked(action: ProposedAction | None, blocked: dict[str, SafetyVerdict]) -> ProposedAction | None:
    """The action, unless M3 blocked that exact command last round."""
    if action is None or action.command in blocked:
        return None
    return action


def _tentative_line(result: LoopResult, strong: bool = True) -> str:
    """Why a write goes out although nothing confirmed the hypothesis."""
    line = (
        "Tentative fix: the reads did not confirm this hypothesis "
        f"(stop reason: {result.report.stop_reason}), but tentative fixes are on, "
        "so M2 sends its fix to M3 for checking only, labelled TENTATIVE."
    )
    if not strong:
        line += " The reads nearly ruled this guess out, so it is labelled low confidence."
    return line


def _unconfirmed_line(result: LoopResult) -> str:
    """Why there is no write: the loop stopped without confirming the top hypothesis."""
    return (
        f"No write: the reads did not confirm this hypothesis (stop reason: {result.report.stop_reason}), "
        "so M2 proposes only the read that would check it."
    )


def blocked_verdicts(feedback: list[SafetyVerdict] | None) -> dict[str, SafetyVerdict]:
    """M3's BLOCK verdicts from last round, by command. Compared byte-exact, as M3 checked them."""
    blocked: dict[str, SafetyVerdict] = {}
    for verdict in feedback or []:
        if verdict.decision == GateDecision.BLOCK:
            blocked[verdict.command] = verdict
    return blocked


def _read_action(top: HypothesisSpec, namespace: str) -> ProposedAction:
    """The read that confirms the top hypothesis, so M4 can show or re-run it."""
    return ProposedAction(
        command=top.test,
        is_write=False,
        target_namespace=namespace,
        rationale=f"check {top.label()}: expect {top.expected}",
    )


def _evidence_lines(hyp_id: str, evidence: list[Evidence]) -> list[str]:
    """One line per read run for this hypothesis: E1: command -> start of the output."""
    lines: list[str] = []
    for e in evidence:
        if e.hyp_id != hyp_id:
            continue
        status = "ok" if e.ok else "failed"
        lines.append(f"{e.id} ({status}): {e.command} -> {e.output[:EVIDENCE_CHARS]}")
    return lines


def _hypothesis_rows(result: LoopResult) -> list[dict]:
    """Every hypothesis, best first, with its final belief and whether it was pruned."""
    rows: list[dict] = []
    for h, p in result.belief.ranked():
        if h == H0:
            continue
        spec = result.hypotheses[h]
        rows.append(
            {
                "id": h,
                "component": spec.component,
                "layer": spec.layer,
                "fault": spec.fault,
                "probability": round(p, 4),
                "status": result.belief.status.get(h, "active"),
                "test": spec.test,
                "expected": spec.expected,
                "source": spec.source,
            }
        )
    return rows


def _llm_summary(llm) -> dict:
    """Which model ran (None: no LLM, all rules), what it cost, and each call's task and outcome."""
    calls = getattr(llm, "calls", [])
    return {
        "model": getattr(llm, "model", None),
        "usage": dict(getattr(llm, "usage", {})),
        "calls": [
            {"task": c["task"], "prompt_version": c["prompt_version"], "status": c["status"]} for c in calls
        ],
    }


def _belief_rounds(result: LoopResult) -> list[dict]:
    """The belief after each step of the loop: start, every read, every new round of hypotheses."""
    rounds: list[dict] = []
    for i, step in enumerate(result.belief.history):
        rounds.append(
            {
                "step": i,
                "event": step["event"],
                "evidence": step.get("evidence", ""),
                "verdicts": step.get("verdicts", {}),
                "belief": {h: round(p, 4) for h, p in step["belief"].items()},
            }
        )
    return rounds
