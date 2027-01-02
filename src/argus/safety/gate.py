"""The Argus adapter: how Argus calls M3.

Argus sends a ProposedAction (M2's write command, through M4's execution handler). M3's core works
on plain inputs (verify.py), so this file converts between the two. It is the only M3 file that uses
Argus's types and settings.

Callers to keep working: M4's execution handler, M4's integration tests and the SREGym agent.

SafetyVerdict has no field for "ask a human" (verify.py), so Argus sees a BLOCK whose reason starts with
"needs a human:". The command stays blocked either way.

Between commands one cluster copy stays running (_verifier) and is brought up to date with each new
snapshot, because starting one takes seconds. It stops when the program ends.

The cluster copy's binaries come from ARGUS_M3_COPY_BIN, and its folder from ARGUS_M3_COPY_WORK
(default: argus-m3-copy in the temp folder). The rules file is ARGUS_M3_RULES (rules.py; not set: the
built-in rules). They are read here, not in argus/config.py, which is shared code.
"""

import atexit
import os
import subprocess
from typing import Any

from argus.common.timing import stage_timer
from argus.config import Settings, load_settings
from argus.contracts import GateDecision, ProposedAction, SafetyVerdict
from argus.safety.effects.cluster_copy import CopyError, context_namespace, read_snapshot, real_kubectl
from argus.safety.rules import Rules, RulesError, load_rules
from argus.safety.verify import DEFAULT_WORK_DIR, NOT_WORKING, Verifier

# Sometimes we could remove this adopter and call to verify directly. To be decided later

# Holds the running copy between commands. One command at a time: it is not safe for threads.
_verifier: Verifier | None = None


def check(
    action: ProposedAction,
    snapshot: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> SafetyVerdict:
    """Check one write command for Argus and return a SafetyVerdict.

    The cluster state is `snapshot` if given; otherwise it is read now from the live cluster in
    settings.kube_context (read-only), so each command is checked against the cluster as it is.
    With neither, the command is blocked and the reason says "no cluster snapshot".
    The rules file is read for each command, so a change to it counts from the next command on.
    """
    if settings is None:
        settings = load_settings()
    try:
        rules = load_rules(os.environ.get("ARGUS_M3_RULES", ""))
    except RulesError as error:
        return _block(action.command, f"{NOT_WORKING}the rules file: {error}")

    timings: dict[str, float] = {}
    if snapshot is None and settings.kube_context:
        try:
            run = real_kubectl()
            with stage_timer(timings, "snapshot"):
                snapshot = read_snapshot(settings.kube_context, run)
                snapshot["namespace"] = context_namespace(settings.kube_context, run)
        except (CopyError, OSError, subprocess.SubprocessError) as error:
            return _block(action.command, f"{NOT_WORKING}could not read the cluster snapshot: {error}")

    if snapshot is None:
        return _block(action.command, "no cluster snapshot: pass one, or set ARGUS_KUBE_CONTEXT")

    verdict = _verifier_for(snapshot, settings, rules).check(action.command)
    timings.update(verdict.timings_ms)

    return SafetyVerdict(
        command=verdict.command,
        z3_result=verdict.z3_result,
        decision=verdict.decision,
        reason=verdict.reason,
        violated_invariants=verdict.violated_invariants,
        counterexample=verdict.counterexample,
        timings_ms=timings,
    )


def _verifier_for(snapshot: dict[str, Any], settings: Settings, rules: Rules) -> Verifier:
    """The verifier that is already running, given the new snapshot; or a new one, if there is none
    or the copy's folders, the namespace or the rules changed."""
    global _verifier
    copy_bin = os.environ.get("ARGUS_M3_COPY_BIN", "")
    work_dir = os.environ.get("ARGUS_M3_COPY_WORK", DEFAULT_WORK_DIR)
    namespace = snapshot.get("namespace", "default")
    if _verifier is not None:
        if [_verifier.copy_bin, _verifier.work_dir, _verifier.namespace] != [copy_bin, work_dir, namespace]:
            stop_copy()
    if _verifier is not None and _verifier.rules != rules:
        stop_copy()
    if _verifier is None:
        _verifier = Verifier(snapshot, copy_bin, work_dir, namespace, rules=rules)
    _verifier.snapshot = snapshot
    _verifier.solver_timeout_s = settings.solver_timeout_s
    _verifier.solver_memory_mb = settings.solver_memory_mb
    return _verifier


def stop_copy() -> None:
    """Stop the running copy, if there is one. Also called when the program ends."""
    global _verifier
    if _verifier is not None:
        _verifier.stop()
        _verifier = None


atexit.register(stop_copy)


def _block(command: str, reason: str) -> SafetyVerdict:
    """A BLOCK verdict from the adapter itself, before verify runs."""
    return SafetyVerdict(command=command, decision=GateDecision.BLOCK, reason=reason)
