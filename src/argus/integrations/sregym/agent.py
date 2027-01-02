"""Argus as a SREGym agent. SREGym starts it once per problem: python -m argus.integrations.sregym.agent

The flow is the one the team agreed (Doc D-04, D-05):
    diagnosis:   telemetry -> M4 compress -> M1 context -> M2 diagnose -> submit the diagnosis
    mitigation:  M2's actions -> M4's handler -> M3 gate -> M4 runs what M3 approved;
                 a BLOCK goes back to M2 for a new fix; repeat, then submit
Each module sits behind a switch (switches.py); while it is off, its stand-in (standins.py) is used.
The modules are called through their own entry points; none of their code is changed here.
"""

import os
import sys
import traceback
import uuid
from dataclasses import asdict, replace
from pathlib import Path

from dotenv import load_dotenv

from argus.config import Settings, load_settings
from argus.context.service import build_context
from argus.contracts import DiagnosisResult, ProposedAction, SafetyVerdict, SemanticContext
from argus.diagnosis.core.config import DiagnosisConfig
from argus.diagnosis.service import diagnose
from argus.integrations.sregym import conductor, kube, standins
from argus.integrations.sregym.runlog import RunLog, open_runlog
from argus.integrations.sregym.switches import (
    Switches,
    read_run_cap,
    read_strong_model,
    read_switches,
)
from argus.integrations.sregym.telemetry import collect_telemetry
from argus.orchestration.pipeline import process_diagnosis
from argus.orchestration.service import compress
from argus.orchestration.spend import RoutingLLM
from argus.safety.gate import check

REPO_ROOT = Path(__file__).resolve().parents[4]
LEAVE_S = 60.0  # no new fix round once SREGym's time limit is this close
EVIDENCE_LINES = 5  # evidence lines sent with the diagnosis


def say(text: str) -> None:
    """One progress line on the console SREGym shows."""
    print(f"[argus] {text}", flush=True)


def openrouter_model(agent_model_id: str) -> str:
    """SREGym's --model in LiteLLM form ("openrouter/vendor/model") as OpenRouter names it (vendor/model)."""
    prefix = "openrouter/"
    if agent_model_id.startswith(prefix):
        return agent_model_id[len(prefix) :]
    return agent_model_id


def diagnosis_text(result: DiagnosisResult) -> str:
    """What SREGym's judge reads for the diagnosis: M2's top hypothesis and its evidence."""
    if not result.hypotheses:
        return "Argus found no root cause: M2 had no hypotheses (no signals in the context)."
    top = result.hypotheses[0]
    lines = [f"Root cause: {top.root_cause} (probability {top.probability:.2f})"]
    for line in top.evidence[:EVIDENCE_LINES]:
        lines.append(f"- {line}")
    return "\n".join(lines)


def model_for_m2(switches: Switches, model: str, log: RunLog):
    """M2's model client: the rules-only stand-in, or the one fixed model through M4's client.
    The client records cost either way; ARGUS_M4 adds the run cap, so on and off runs compare."""
    if not switches.m2:
        return standins.rules_only()
    if not model or not os.environ.get("ARGUS_LLM_API_KEY"):
        note = "ARGUS_M2_USE_LLM is on, but the model or ARGUS_LLM_API_KEY is missing: M2 uses its rules"
        log.write("note", text=note)
        return standins.rules_only()
    session_id = os.environ.get("SREGYM_ARTIFACT_ID") or uuid.uuid4().hex
    cap = read_run_cap() if switches.m4 else None
    strong = openrouter_model(read_strong_model()) if switches.m4 else ""
    log.write("m4_client", session_id=session_id, run_cap=cap, strong_model=strong)
    return RoutingLLM(model, session_id, cap, strong)


def gate_for_m3(switches: Switches, settings: Settings):
    """M3's seam: M3's gate on the live cluster, or the stand-in that approves every write."""
    if not switches.m3:
        return standins.approve_unchecked

    def m3_gate(action: ProposedAction) -> SafetyVerdict:
        return check(action, settings=settings)

    return m3_gate


class M2Seam:
    """Calls M2's diagnose with this run's model and reads, and logs what comes back.

    It remembers every BLOCK, so M2 always gets all of them and never proposes one again.
    M4's process_diagnosis calls it as its feedback handler: seam(context, feedback=blocked).
    """

    def __init__(self, config: DiagnosisConfig, model_client, reads: kube.KubectlReads, log: RunLog) -> None:
        self.config = config
        self.model_client = model_client
        self.reads = reads
        self.log = log
        self.blocked: list[SafetyVerdict] = []

    def __call__(
        self, context: SemanticContext, feedback: list[SafetyVerdict] | None = None
    ) -> DiagnosisResult:
        if feedback:
            self.blocked.extend(feedback)
            escalate = getattr(self.model_client, "escalate", None)  # M4's client only
            command = escalate(feedback) if escalate else ""
            if command:
                self.log.write("escalation", command=command, model=self.model_client.strong_model)
        result = diagnose(
            context, list(self.blocked), config=self.config, llm=self.model_client, reads=self.reads
        )
        self.log.write("diagnosis", blocked_so_far=len(self.blocked), result=result.model_dump(mode="json"))
        self.log.model_calls(self.model_client, "M2")
        return result


def context_from_m1(switches: Switches, app: dict, log: RunLog) -> SemanticContext:
    """Telemetry -> M4 compress -> M1 context. With M1 off nothing is collected: only M1 reads it."""
    if not switches.m1:
        context = standins.empty_context()
        log.write("context", records=0, compressed_bytes=0, context=context.model_dump(mode="json"))
        return context
    try:
        batch = collect_telemetry(app, log)
        compressed = compress(batch)
        context = build_context(compressed)
    except Exception as exc:  # whatever M1 can't handle must not cost the run its diagnosis
        log.write("m1_failed", error=type(exc).__name__, trace=traceback.format_tb(exc.__traceback__))
        say(f"WARNING: M1 failed ({type(exc).__name__}), so this run goes on as if M1 were off")
        return standins.empty_context()
    log.write(
        "context",
        records=len(batch.records),
        compressed_bytes=compressed.compressed_size,
        context=context.model_dump(mode="json"),
    )
    say(f"M1: {len(batch.records)} records, {len(context.kept_signals)} signals kept. {context.notes}")
    if all(record["kind"] == "k8s" for record in batch.records):
        if context.kept_signals:
            say("WARNING: M1 got no traces and no error logs, only pod status")
        else:
            say("WARNING: M1 is on but got no telemetry, so this run is no different from one with M1 off")
    return context


def fix_rounds(context, diagnosis, gate, executor, m2: M2Seam, max_rounds: int, log: RunLog) -> None:
    """The mitigation's fix rounds: the stand-in for M4's round rules.

    Each round sends M2's actions through M4's handler: reads run; writes go to M3 first, and only
    approved writes run. If M3 blocked a write, M2's new answer is the next round's diagnosis.
    Stops when nothing was blocked, at the round limit, or when SREGym's time is nearly up.
    """
    for number in range(1, max_rounds + 1):
        left = conductor.seconds_left()
        if left is not None and left < LEAVE_S:
            log.write("rounds_end", reason=f"only {left:.0f} s left")
            return
        handled = process_diagnosis(context, diagnosis, gate=gate, executor=executor, feedback_handler=m2)
        verdicts = [verdict.model_dump(mode="json") for verdict in handled.verdicts]
        log.write("round", number=number, verdicts=verdicts, feedback_error=handled.feedback_error)
        decisions = [f"{verdict.decision} {verdict.command}" for verdict in handled.verdicts]
        say(f"round {number}: {len(diagnosis.actions)} actions; M3: {decisions or 'no writes'}")
        if handled.feedback_diagnosis is None:
            if handled.feedback_error:
                log.write("rounds_end", reason=f"M2's new fix failed: {handled.feedback_error}")
            else:
                log.write("rounds_end", reason="nothing was blocked")
            return
        diagnosis = handled.feedback_diagnosis
    log.write("rounds_end", reason=f"round limit ({max_rounds})")


def run(switches: Switches, log: RunLog) -> int:
    model = openrouter_model(os.environ.get("AGENT_MODEL_ID", ""))
    os.environ["ARGUS_LLM_MODEL"] = model  # the shared LLM client reads it (M2, and M3's formulation)
    settings = replace(
        load_settings(),
        llm_model=model,
        kube_context=kube.SREGYM_CONTEXT,  # M3 reads the live cluster through SREGym's proxy
        m3_kubectl_output="",  # never saved kubectl output in a live run
        m3_llm_log=str(log.path.parent / "m3_llm_outputs.jsonl"),
    )
    artifact_id = os.environ.get("SREGYM_ARTIFACT_ID", "")
    log.write("run_start", switches=asdict(switches), model=model, artifact_id=artifact_id)
    say(f"switches {asdict(switches)}, model {model!r}")

    # Never touch a cluster without checking which one it is.
    context_name = kube.current_context()
    log.write("kube_context", context=context_name)
    if context_name != kube.SREGYM_CONTEXT:
        message = f"refusing to run: kube context {context_name!r} is not SREGym's {kube.SREGYM_CONTEXT!r}"
        log.write("run_end", error=message)
        say(message)
        return 1

    stage = conductor.wait_for_stage(conductor.AGENT_STAGES)
    app = conductor.get_app()
    log.write("problem", stage=stage, app=app)
    say(f"stage {stage}, app {app.get('app_name')!r} in namespace {app.get('namespace')!r}")

    reads = kube.KubectlReads(kube.SREGYM_CONTEXT, log)
    executor = kube.Executor(kube.SREGYM_CONTEXT, switches.apply_fixes, log)
    config = DiagnosisConfig(namespace=app["namespace"])
    m2 = M2Seam(config, model_for_m2(switches, model, log), reads, log)
    gate = gate_for_m3(switches, settings)

    context = context_from_m1(switches, app, log)

    # M2 diagnoses; the same result starts the mitigation
    result = m2(context)
    if stage == "diagnosis":
        answer = diagnosis_text(result)
        reply = conductor.submit("diagnosis", answer)
        log.write("submit", stage="diagnosis", solution=answer, reply=reply)
        say("diagnosis submitted")
        stage = conductor.wait_for_stage({"mitigation"} | conductor.END_STAGES, timeout_s=600)

    if stage == "mitigation":
        fix_rounds(context, result, gate, executor, m2, config.max_revisions + 1, log)
        reply = conductor.submit("mitigation", "")
        log.write("submit", stage="mitigation", solution="", reply=reply)
        say("mitigation submitted")

    log.write("run_end", **log.totals())
    say(f"done; run log: {log.path}")
    return 0


def main() -> int:
    load_dotenv(REPO_ROOT / ".env")  # each member's key (ARGUS_LLM_API_KEY) lives in the repo's .env
    switches = read_switches()
    log = open_runlog()
    try:
        return run(switches, log)
    except Exception as exc:
        log.write("run_end", error=f"{type(exc).__name__}: {exc}", **log.totals())
        raise
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
