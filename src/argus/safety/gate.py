"""The Argus adapter: how Argus calls M3.

Argus sends a ProposedAction (M2's write command, through M4's execution handler). M3's core works
on plain inputs (verify.py), so this file converts between the two. It is the only M3 file that uses
Argus's types and settings.

Callers to keep working: M4's execution handler, M4's integration tests and the SREGym agent.
"""

from argus.config import Settings, load_settings
from argus.contracts import ProposedAction, SafetyVerdict
from argus.safety.verify import verify

# Sometimes we could remove this adopter and call to verify directly. To be decided later


def check(action: ProposedAction, settings: Settings | None = None) -> SafetyVerdict:
    """Check one write command for Argus and return a SafetyVerdict.

    The cluster state is read from the live cluster in settings.kube_context (read-only).
    """
    if settings is None:
        settings = load_settings()

    verdict = verify(action.command, settings.kube_context)

    return SafetyVerdict(
        command=verdict.command,
        z3_result=verdict.z3_result,
        decision=verdict.decision,
        reason=verdict.reason,
        violated_invariants=verdict.violated_invariants,
        counterexample=verdict.counterexample,
        timings_ms=verdict.timings_ms,
    )
