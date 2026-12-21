"""The Argus adapter: how Argus calls M3.

Argus sends a ProposedAction (M2's write command, through M4's execution handler). M3's core works
on plain inputs (verify.py), so this file converts between the two. It is the only M3 file that uses
Argus's types and settings.

Callers to keep working: M4's execution handler, M4's integration tests and the SREGym agent.

The cluster copy's binaries come from ARGUS_M3_COPY_BIN, and its folder from ARGUS_M3_COPY_WORK
(default: argus-m3-copy in the temp folder). They are read here, not in argus/config.py, which is
shared code.
"""

import os
import subprocess
from typing import Any

from argus.config import Settings, load_settings
from argus.contracts import GateDecision, ProposedAction, SafetyVerdict
from argus.safety.effects.cluster_copy import CopyError, context_namespace, read_snapshot, real_kubectl
from argus.safety.verify import DEFAULT_WORK_DIR, verify

# Sometimes we could remove this adopter and call to verify directly. To be decided later


def check(
    action: ProposedAction,
    snapshot: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> SafetyVerdict:
    """Check one write command for Argus and return a SafetyVerdict.

    The cluster state is `snapshot` if given; otherwise it is read now from the live cluster in
    settings.kube_context (read-only), so each command is checked against the cluster as it is.
    With neither, the command is blocked and the reason says "no cluster snapshot".
    """
    if settings is None:
        settings = load_settings()

    if snapshot is None and settings.kube_context:
        try:
            run = real_kubectl()
            snapshot = read_snapshot(settings.kube_context, run)
            snapshot["namespace"] = context_namespace(settings.kube_context, run)
        except (CopyError, OSError, subprocess.SubprocessError) as error:
            return _block(action.command, f"could not read the cluster snapshot: {error}")

    if snapshot is None:
        return _block(action.command, "no cluster snapshot: pass one, or set ARGUS_KUBE_CONTEXT")

    verdict = verify(
        action.command,
        snapshot,
        copy_bin=os.environ.get("ARGUS_M3_COPY_BIN", ""),
        work_dir=os.environ.get("ARGUS_M3_COPY_WORK", DEFAULT_WORK_DIR),
        namespace=snapshot.get("namespace", "default"),
        solver_timeout_s=settings.solver_timeout_s,
        solver_memory_mb=settings.solver_memory_mb,
    )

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
