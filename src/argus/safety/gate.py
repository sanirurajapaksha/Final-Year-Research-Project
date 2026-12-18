"""The Argus adapter: how Argus calls M3.

Argus sends a ProposedAction (M2's write command, through M4's execution handler). M3's core works
on plain inputs (verify.py), so this file converts between the two. It is the only M3 file that uses
Argus's types and settings.

Callers to keep working: M4's execution handler, M4's integration tests and the SREGym agent.
"""

from typing import Any

from argus.config import Settings, load_settings
from argus.contracts import GateDecision, ProposedAction, SafetyVerdict
from argus.safety.effects.cluster_copy import CopyError, read_snapshot, real_kubectl
from argus.safety.verify import verify

# Sometimes we could remove this adopter and call to verify directly. To be decided later


def check(
    action: ProposedAction,
    snapshot: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> SafetyVerdict:
    """Check one write command for Argus and return a SafetyVerdict.

    The cluster state is `snapshot` if given; otherwise it is read from the live cluster in
    settings.kube_context (read-only). With neither, the command is blocked and the reason says
    "no cluster snapshot".
    """
    if settings is None:
        settings = load_settings()

    if snapshot is None and settings.kube_context:
        try:
            snapshot = read_snapshot(settings.kube_context, real_kubectl())
        except CopyError as error:
            return _block(action.command, f"could not read the cluster snapshot: {error}")

    if snapshot is None:
        return _block(action.command, "no cluster snapshot: pass one, or set ARGUS_KUBE_CONTEXT")

    verdict = verify(action.command, snapshot)

    return SafetyVerdict(
        command=verdict.command,
        z3_result=verdict.z3_result,
        decision=verdict.decision,
        reason=verdict.reason,
        violated_invariants=verdict.violated_invariants,
        counterexample=verdict.counterexample,
        timings_ms=verdict.timings_ms,
    )


def _block(command: str, reason: str) -> SafetyVerdict:
    """A BLOCK verdict from the adapter itself, before verify runs."""
    return SafetyVerdict(command=command, decision=GateDecision.BLOCK, reason=reason)
