"""TRAJECTORY: one JSON line per thing the loop did, so any run can be replayed, explained and compared.

Written from the finished LoopResult, so the loop itself stays free of logging code.
Each line carries `run`, so many runs (e.g. greedy vs ach_rca on the same incident) share one file.
With a real LLM the log also has the model and prompt versions (start line), one `llm_call` line per
call (task, prompt version, prompt hash, tokens, status, raw reply), and in the summary how many
hypotheses each source drafted: enough to repeat a run, explain it, and count what it cost.

Every belief line also names the leader: the hypothesis M2 believes most at that point (H0 leading
means it believes none of its current guesses). Each read says whether it tested the leader or a rival,
and the finish line sums the run up (first leader, final answer, how often the lead changed hands), so
anchoring can be measured run by run.

In a live run (diagnose() with ARGUS_M2_TRAJECTORY on) the lines go to m2_trajectory.jsonl next to the
agent's run log: in AGENT_LOGS_DIR, the folder SREGym gives each run, or in logs/argus when it is unset.
"""

import json
import logging
import os
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from argus.diagnosis.core.belief import H0
from argus.diagnosis.core.models import DiagContext
from argus.diagnosis.loop.controller import Controller, LoopResult
from argus.diagnosis.prompts import PROMPTS

LIVE_FILE = "m2_trajectory.jsonl"

logger = logging.getLogger(__name__)


def run_logged(
    controller: Controller, ctx: DiagContext, run: str, path: Path | None = None
) -> tuple[LoopResult, dict]:
    """Run the loop, time it, optionally append its trajectory to `path`. Returns (result, summary)."""
    result, timing = _timed(controller, ctx)
    events = to_events(result, controller, run, timing["elapsed_ms"], timing["calls"], timing["start"])
    if path is not None:
        append(path, events)
    return result, events[-1]


def run_and_save(
    controller: Controller, ctx: DiagContext, path: Path, sweep: dict | None = None, **start
) -> LoopResult:
    """Run the loop and append its trajectory to `path` under a new run id: the live-run version.

    `sweep` is what M2's sweep read and found (its own line after the start line); `start` adds fields
    to the start line, e.g. how many commands M3 had blocked. A trajectory that can't be built or
    written is only warned about: the log must never cost the diagnosis.
    """
    result, timing = _timed(controller, ctx)
    run = uuid.uuid4().hex[:12]
    try:
        start_line = {**timing["start"], **start}
        events = to_events(result, controller, run, timing["elapsed_ms"], timing["calls"], start_line, sweep)
        append(path, events)
    except Exception:  # a full disk, a bad folder or a bug in this file loses the log, not the diagnosis
        logger.warning("M2 trajectory not written to %s", path, exc_info=True)
    return result


def live_path() -> Path:
    """Where a live run's trajectory goes: next to the agent's run log, as runlog.py places it."""
    return Path(os.environ.get("AGENT_LOGS_DIR", "logs/argus")) / LIVE_FILE


def append(path: Path, events: list[dict]) -> None:
    """Add the run's lines to the file. All lines are built first, so a run is never half written."""
    text = "".join(json.dumps(e) + "\n" for e in events)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(text)


def _timed(controller: Controller, ctx: DiagContext) -> tuple[LoopResult, dict]:
    """Run the loop. Also returns when it started, how long it took and the LLM calls it made."""
    before = len(getattr(controller.llm, "calls", []))  # the same LLM may already have served other runs
    started = datetime.now(UTC).isoformat()
    clock = time.perf_counter()
    result = controller.run(ctx)
    elapsed_ms = (time.perf_counter() - clock) * 1000
    calls = list(getattr(controller.llm, "calls", []))[before:]
    return result, {"start": {"time": started}, "elapsed_ms": elapsed_ms, "calls": calls}


def to_events(
    result: LoopResult,
    controller: Controller,
    run: str,
    elapsed_ms: float,
    calls: list[dict] | None = None,
    start: dict | None = None,
    sweep: dict | None = None,
) -> list[dict]:
    cfg = controller.cfg
    events = [
        {
            "run": run,
            "event": "start",
            **(start or {}),
            "model": getattr(controller.llm, "model", None),  # None: no LLM, everything ran on rules
            "prompt_versions": {task: t.version for task, t in PROMPTS.items()},
            "config": {
                "preset": cfg.preset,  # the version of M2 (ARGUS_M2_PRESET unless set in code)
                "namespace": cfg.namespace,
                "k": cfg.k,
                "use_h0": cfg.use_h0,
                "use_eig": cfg.use_eig,
                "backtracking": cfg.backtracking,
                "graph_priors": cfg.graph_priors,
                "per_component": cfg.per_component,
                "generator": cfg.generator,
                "sweep": cfg.sweep,
                "sweep_logs": cfg.sweep_logs,
                "second_look": cfg.second_look,
                "judge_answer": cfg.judge_answer,
                "balanced_scoring": cfg.balanced_scoring,
                "plan_by_eig": cfg.plan_by_eig,  # with use_eig: PLAN by information gain
                "devils_advocate": cfg.devils_advocate,  # a rival's own read before the first stop
                "two_causes": cfg.two_causes,  # two independent causes, each borne out
                "explain_all": cfg.explain_all,  # a read where the cause explains nothing, before the stop
            },
        }
    ]
    if sweep is not None:  # what M2's own first look read and found, before any guess
        events.append({"run": run, "event": "sweep", **sweep})
    events += [{"run": run, "event": "hypothesis", **h.model_dump()} for h in result.hypotheses.values()]
    evidence = {e.id: e for e in result.evidence}
    plans = {p["evidence"]: p for p in result.plans}  # ARGUS_M2_EIG: why each read was chosen
    challenge = result.challenge  # ARGUS_M2_DEVILS_ADVOCATE: its line goes just after the read it ran
    cover = result.coverage  # ARGUS_M2_EXPLAIN_ALL: its line goes just after its read, or before the end
    for step, before, leader in _leaders(result.belief.history):
        if step.get("evidence") in plans:  # the choice goes just before the read it chose
            events.append({"run": run, "event": "plan", **plans[step["evidence"]]})
        line = {"run": run, "event": step["event"], "belief": _rounded(step["belief"]), "leader": leader}
        if step["event"] != "init":  # every later step: did it change who leads?
            line.update(leader_before=before, switched=leader != before)
        if "evidence" in step:  # an update: say which read caused it and what the LLM concluded
            e = evidence[step["evidence"]]
            line.update(
                evidence=e.id,
                hyp_id=e.hyp_id,
                tested_component=result.hypotheses[e.hyp_id].component,
                tests="leader" if e.hyp_id == before else "rival",  # the read was aimed at the leader?
                leader_verdict=step["verdicts"].get(before, "neutral"),  # what it said about the leader
                command=e.command,
                ok=e.ok,
                output_chars=len(e.output),
                verdicts=step["verdicts"],
            )
            # Balanced scoring: how much this read was damped, and whose verdict lost its quote.
            line.update({k: step[k] for k in ("damp", "unquoted") if k in step})
        if "added" in step:
            line["added"] = step["added"]
        if "revived" in step:  # devil's advocate put a pruned rival back in play for its own read
            line["revived"] = step["revived"]
        events.append(line)
        if challenge and step.get("evidence") == challenge["evidence"]:
            events.append({"run": run, "event": "devils_advocate", **challenge})
            challenge = None
        if cover and cover["evidence"] is not None and step.get("evidence") == cover["evidence"]:
            events.append({"run": run, "event": "coverage", **cover})
            cover = None
    if cover:  # no read ran for it (nothing unexplained, or none to run), or the time ran out first
        events.append({"run": run, "event": "coverage", **cover})
    if challenge:  # the time ran out before its read was weighed: no update line to follow
        events.append({"run": run, "event": "devils_advocate", **challenge})
    events += [{"run": run, "event": "llm_call", **call} for call in calls or []]
    events.append(summary(result, run, elapsed_ms))
    return events


def summary(result: LoopResult, run: str, elapsed_ms: float) -> dict:
    """The one line an experiment table needs: answer, confidence, cost, whether M2 kept its first lead."""
    ranked = [(h, p) for h, p in result.belief.ranked() if h != H0]
    top, p = ranked[0] if ranked else (None, 0.0)
    return {
        "run": run,
        "event": "finish",
        "top": top,
        "top_label": result.hypotheses[top].label() if top else None,
        "p": round(p, 4),
        "stop_reason": result.report.stop_reason,
        "low_confidence": result.report.low_confidence,
        "reads": len(result.evidence),
        "rehypothesized": sum(1 for s in result.belief.history if s["event"] == "rehypothesize"),
        "elapsed_ms": round(elapsed_ms, 2),
        "usage": result.report.usage,
        "sources": dict(Counter(h.source for h in result.hypotheses.values())),
        **anchoring(result, top),
    }


def anchoring(result: LoopResult, top: str | None) -> dict:
    """The facts the anchoring measures need from one run.

    first_leader: who led before any read. kept_first_leader: the answer (`top`, never H0) is still that
    first lead, which is anchoring when the first lead was wrong. leader_changes: how often the lead
    changed hands, H0 included. reads_on_leader / reads_on_rivals: reads aimed at the leader of the
    moment vs at a rival. challenged_rival / challenge_held: with devil's advocate, the rival read before
    the first stop and whether M2 still stopped on the same leader after it (None: no check ran, or the
    time ran out before it counted). unexplained / gap_checked / gap_held: with explain-all, the failing
    components the cause didn't explain at the first stop, the one read about, and whether M2 still
    stopped on the same leader after it.
    """
    challenge = result.challenge or {}
    cover = result.coverage or {}
    steps = _leaders(result.belief.history)
    leaders = [leader for _, _, leader in steps]
    tested = {e.id: e.hyp_id for e in result.evidence}
    aims = [tested[step["evidence"]] == before for step, before, _ in steps if "evidence" in step]
    first = leaders[0] if leaders else None
    first_tested = result.evidence[0].hyp_id if result.evidence else None
    return {
        "first_leader": first,
        "first_leader_component": _component(result, first),
        "first_tested": first_tested,
        "first_tested_component": _component(result, first_tested),
        "top_component": _component(result, top),
        "kept_first_leader": first is not None and top == first,
        "leader_changes": sum(1 for a, b in zip(leaders, leaders[1:], strict=False) if a != b),
        "reads_on_leader": sum(aims),
        "reads_on_rivals": len(aims) - sum(aims),
        "challenged_rival": challenge.get("rival"),
        "challenge_held": challenge.get("held"),
        "unexplained": cover.get("unexplained"),
        "gap_checked": cover.get("gap"),
        "gap_held": cover.get("held"),
        "second_cause": result.second,
        "second_component": _component(result, result.second),
    }


def _leaders(history: list[dict]) -> list[tuple[dict, str | None, str | None]]:
    """Each belief step with the leader before it (None before the first step) and after it."""
    steps: list[tuple[dict, str | None, str | None]] = []
    leader = None
    for step in history:
        before, leader = leader, _leader(step["belief"])
        steps.append((step, before, leader))
    return steps


def _leader(belief: dict[str, float]) -> str | None:
    """The hypothesis M2 believes most at this point. H0 can lead: M2 then believes none of its guesses.

    Ties go to the earlier hypothesis, as in BeliefState.ranked().
    """
    return max(belief, key=lambda h: belief[h]) if belief else None


def _component(result: LoopResult, hyp_id: str | None) -> str | None:
    return result.hypotheses[hyp_id].component if hyp_id in result.hypotheses else None


def _rounded(belief: dict[str, float]) -> dict[str, float]:
    return {h: round(p, 4) for h, p in belief.items()}
