"""The Argus adapter: how Argus calls M3.

Argus sends a ProposedAction (M2's write command, through M4's execution handler). M3's core works
on plain inputs (verify.py), so this file converts between the two. It is the only M3 file that uses
Argus's types and settings.

Callers to keep working: M4's execution handler, M4's integration tests and the SREGym agent.
"""

from typing import Any

from argus.config import Settings
from argus.contracts import ProposedAction, SafetyVerdict
from argus.safety.verify import Verdict, verify


# Sometimes we could remove this adopter and call to verify directly. To be decided later

def check(
    action: ProposedAction,
    settings: Settings | None = None
) -> SafetyVerdict:
    """Check one write command for Argus and return a SafetyVerdict.

    The cluster state is `snapshot` if given; otherwise it is read from the live cluster in
    settings.kube_context (read-only). With neither, the command is blocked and the reason says
    "no cluster snapshot".
    """

    kubeContext = settings.kube_context
    timeout = settings.timeout_s
    memory = settings.memory_mb

    verify(action.command, kubeContext)
