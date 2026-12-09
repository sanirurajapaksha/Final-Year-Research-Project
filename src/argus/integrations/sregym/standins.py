"""Stand-ins: what Argus uses at a module's seam while that module's switch is off.

Each one does the least that lets a run go on, and says so in what it returns.
collect_telemetry is the exception: it is where M1's live collection plugs in.
"""

from datetime import UTC, datetime

from argus.contracts import GateDecision, ProposedAction, SafetyVerdict, SemanticContext, TelemetryBatch
from argus.diagnosis.ports.fakes import NoLLM
from argus.diagnosis.ports.openrouter import OpenRouterLLM


def collect_telemetry(app: dict) -> TelemetryBatch:
    """The problem's telemetry as contract records; M4 compresses it, then M1 reads it.

    For now an empty batch. M1's live collection plugs in here: metrics, logs, traces and cluster
    state for app["namespace"].
    """
    return TelemetryBatch(source="sregym", collected_at=datetime.now(UTC), records=[])


def empty_context() -> SemanticContext:
    """M1's stand-in: a context with nothing in it."""
    return SemanticContext(notes="ARGUS_M1 is off: stand-in context, nothing from telemetry")


def rules_only() -> NoLLM:
    """M2's stand-in model: M2's own NoLLM, which declines every call, so M2 runs on its rules."""
    return NoLLM()


def approve_unchecked(action: ProposedAction) -> SafetyVerdict:
    """M3's stand-in gate: it approves every write without checking it."""
    return SafetyVerdict(
        command=action.command,
        decision=GateDecision.APPROVE,
        reason="ARGUS_M3 is off: stand-in approves without checking",
    )


def one_fixed_model(model: str) -> OpenRouterLLM:
    """M4's stand-in router: every M2 call goes to the one model from SREGym's --model."""
    return OpenRouterLLM(model)
