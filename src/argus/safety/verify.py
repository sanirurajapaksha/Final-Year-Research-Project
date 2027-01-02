"""M3's entry point: check write commands against a snapshot of the cluster.

    verify(command, snapshot, copy_bin) -> Verdict          one command
    Verifier(snapshot, copy_bin).check(command) -> Verdict  many commands on one running copy

The inputs are plain (a command string and a read-only snapshot of the cluster), so M3 works with
any agent's commands and can be tested on its own. Argus calls it through gate.py.

The flow for one command:
    0. prefilter.check(command)          one plain kubectl command?                command/prefilter.py
    1. effects(copy, state, command)     what it would change, worked out on a     effects/effects.py
                                         throwaway copy of the cluster
    2. request_for(...)                  the facts each rule needs                 solver/request.py
    3. sandbox.run(request)              Z3 in a separate process, with a time     solver/sandbox.py
                                         limit and a memory cap                    (worker, compiler)
    4. decision_for(z3_result)           Z3's raw answer -> APPROVE or BLOCK       here

Z3 is asked about the NEGATED safety property, so:
    unsat                            -> APPROVE (no counterexample with respect to the encoded rules)
    sat                              -> BLOCK, with the counterexample
    unknown, timeout, error or none  -> BLOCK, and ask a human (fail-closed)
Any step can stop the command early: the decision is then BLOCK, and `stage` names that step.
Z3's raw answer and the decision are separate fields.

Ask a human (`needs_human`) is one general rule: M3 understood the command but couldn't finish its check,
so it doesn't know. The command stays blocked unless a person allows it. M3 doesn't ask when:
    a rule breaks                                     it knows the answer
    the command is in a form nobody could check       the agent has to send another one
    M3 itself doesn't work (no copy, no rules file)   there is nothing to show; the reason says so

The rules come from rules.py: the built-in ones and the user's rules file. The user's Kubernetes
policies are checked by the copy in step 1, every other rule by Z3 in step 3.

The copy (effects/cluster_copy.py) is a kube-apiserver and etcd on 127.0.0.1, Linux only; their
binaries are in `copy_bin`. Starting it and loading the snapshot takes seconds, so a Verifier keeps
one copy running for many commands. Each command's changes are undone on the copy. Before the next
command the copy is brought up to date with the caller's snapshot and checked (effects/refresh.py);
if that fails, a new copy is started.
"""

import os
import tempfile
from copy import deepcopy
from typing import Any

from argus.common.timing import stage_timer
from argus.contracts.safety import Verdict
from argus.safety.command import prefilter
from argus.safety.command.kubectl_ast import ParseError
from argus.safety.effects.cluster_copy import NOISE, ClusterCopy, key_of
from argus.safety.effects.effects import CannotTell, WrongCommand, api_group, effects
from argus.safety.effects.refresh import refresh
from argus.safety.effects.user_rules import UserRuleBroken, add_user_rules
from argus.safety.rules import Rules
from argus.safety.solver import sandbox
from argus.safety.solver.request import not_counted, request_for, with_doubtful_pods_down

# The copy's working folder. ClusterCopy.start deletes it and makes it again.
DEFAULT_WORK_DIR = os.path.join(tempfile.gettempdir(), "argus-m3-copy")

# How the reason starts when M3 itself is the problem, and when a person has to decide.
NOT_WORKING = "M3 isn't working: "
ASK = "needs a human: "

# Shown instead of a Secret's values in the effects a verdict carries.
HIDDEN = "(hidden)"


class Verifier:
    """Checks many commands on one copy of the cluster that stays running.

    The copy starts on the first command that passes the pre-filter. Set `snapshot` to a newer one
    at any time; the next command is checked against it. Call stop() when done.
    """

    def __init__(
        self,
        snapshot: dict[str, Any],
        copy_bin: str,
        work_dir: str = DEFAULT_WORK_DIR,
        namespace: str = "default",
        solver_timeout_s: float = 5.0,
        solver_memory_mb: int = 512,
        rules: Rules | None = None,
    ):
        # snapshot: the dict effects.cluster_copy.read_snapshot returns.
        # namespace: the real context's default namespace, for commands without -n.
        # rules: what rules.load_rules returns; none: the built-in rules.
        self.snapshot = snapshot
        self.copy_bin = copy_bin
        self.work_dir = work_dir
        self.namespace = namespace
        self.solver_timeout_s = solver_timeout_s
        self.solver_memory_mb = solver_memory_mb
        self.rules = rules or Rules()
        self.copy = None
        self.loaded = None  # the snapshot the copy holds
        self.state = None  # the copy's whole state after loading; effects() puts the copy back to it
        self.load_errors: list[str] = []
        self.update_errors: list[str] = []  # why a running copy was replaced by a new one
        self.setup_ms: dict[str, float] = {}

    def start(self) -> None:
        """Start the copy, load the snapshot into it and add the user's policies. Raises CopyError if
        the copy fails or a policy is wrong."""
        copy = ClusterCopy(self.copy_bin, self.work_dir, namespace=self.namespace)
        self.setup_ms = {"copy_start": copy.start()}
        try:
            with stage_timer(self.setup_ms, "copy_load"):
                self.load_errors = copy.load(self.snapshot["objects"])
                mark_unread_kinds(copy, NOISE + list(self.snapshot.get("unread", {})))
            if self.rules.policies:
                with stage_timer(self.setup_ms, "copy_rules"):
                    add_user_rules(copy, self.rules.policies)
            with stage_timer(self.setup_ms, "copy_state"):
                self.state = copy.state()
        except Exception:
            copy.stop()
            raise
        self.copy = copy
        self.loaded = self.snapshot

    def stop(self) -> None:
        """Stop the copy, if it runs."""
        if self.copy is not None:
            self.copy.stop()
            self.copy = None

    def check(self, command: str) -> Verdict:
        """Check one write command and return the verdict."""
        timings: dict[str, float] = {}

        # Step 0: the pre-filter. A rejected command stops here.
        with stage_timer(timings, "prefilter"):
            rejection = prefilter.check(command)
        if rejection is not None:
            return _block(command, "pre-filter: " + rejection, "prefilter", timings)

        # A running copy is brought up to the snapshot and checked, even if the snapshot is the same:
        # an object that was deleted and put back has a new uid, which its owned objects don't know.
        # A copy that died, or can't be updated, is dropped: a new one starts below.
        if self.copy is not None and not self.copy.alive():
            self.stop()
        if self.copy is not None:
            try:
                with stage_timer(timings, "copy_update"):
                    self.state = refresh(self.copy, self.loaded, self.snapshot, self.state)
                self.loaded = self.snapshot
            except Exception as error:
                self.update_errors.append(type(error).__name__ + ": " + str(error))
                self.stop()

        # The copy starts on the first command that needs it; its start-up times go in that verdict.
        if self.copy is None:
            if not self.copy_bin:
                reason = NOT_WORKING + "no copy binaries: pass copy_bin (kube-apiserver and etcd)"
                return _block(command, reason, "effects", timings)
            try:
                self.start()
            except Exception as error:
                failed = type(error).__name__ + ": " + str(error)
                reason = NOT_WORKING + "the cluster copy could not start: " + failed
                return _block(command, reason, "effects", timings)
            timings.update(self.setup_ms)

        # Step 1: what the command would change, worked out on the copy.
        try:
            with stage_timer(timings, "effects"):
                missing = not_on_copy(self.snapshot["objects"], self.state)
                found, note = effects(self.copy, self.state, command, missing)
        except UserRuleBroken as error:
            verdict = _block(command, "breaks a user's rule: " + str(error), "effects", timings)
            verdict.violated_invariants = ["user rule " + name for name in error.names]
            return verdict
        except ParseError as error:
            return _block(command, "kubectl would not accept it: " + str(error), "effects", timings)
        except WrongCommand as error:
            return _block(command, "can't tell what it changes: " + str(error), "effects", timings)
        except CannotTell as error:
            return _ask_human(command, "can't tell what it changes: " + str(error), "effects", timings)
        except Exception as error:
            # The copy may be left changed, so it is stopped; the next command starts a fresh one.
            self.stop()
            reason = NOT_WORKING + "the cluster copy failed: " + type(error).__name__ + ": " + str(error)
            return _block(command, reason, "effects", timings)
        shown = redacted(found)

        # Step 2: the facts each rule needs, from the effects and the snapshot.
        blind = not_counted(self.snapshot.get("unread", {}))
        if found and blind:
            reason = NOT_WORKING + "it couldn't read " + ", ".join(blind) + " on the cluster"
            return _block(command, reason, "facts", timings, shown)
        try:
            with stage_timer(timings, "facts"):
                timeout_ms = sandbox.z3_timeout_ms(self.solver_timeout_s)
                objects = self.snapshot["objects"]
                request = request_for(found, objects, timeout_ms, self.rules)
                # A pod that may be crashing: one look can't tell whether it is up, so Z3 is asked both ways.
                objects, doubtful = with_doubtful_pods_down(objects, self.snapshot.get("taken_at", ""))
                request_down = request_for(found, objects, timeout_ms, self.rules)
        except Exception as error:
            reason = "could not read the facts: " + type(error).__name__ + ": " + str(error)
            return _ask_human(command, reason, "facts", timings, shown)

        # Step 3: Z3 in the sandboxed worker. Step 4: its raw answer -> the decision.
        with stage_timer(timings, "solver"):
            outcome = sandbox.run(request, self.solver_timeout_s, self.solver_memory_mb)
        if outcome.result is None:
            reason = "solver: " + str(outcome.error) + " (fail-closed)"
            return _ask_human(command, reason, "solver", timings, shown)
        result = outcome.result
        if request_down != request:
            with stage_timer(timings, "solver_pods_down"):
                down = sandbox.run(request_down, self.solver_timeout_s, self.solver_memory_mb).result or {}
            if down.get("z3_result") != result.get("z3_result"):
                reason = depends_on(doubtful, result, down)
                return _ask_human(command, reason, "solver", timings, shown)
        if isinstance(result.get("solver_ms"), (int, float)):
            timings["z3"] = result["solver_ms"]
        reason = reason_for(result, note)
        needs_human = result.get("z3_result") not in ["sat", "unsat"]
        if needs_human:
            reason = ASK + reason
        if self.rules.rules_off:
            reason = reason + "; switched off in the rules file: " + ", ".join(self.rules.rules_off)
        return Verdict(
            command=command,
            decision=decision_for(result.get("z3_result")),
            needs_human=needs_human,
            reason=reason,
            stage="solver",
            z3_result=result.get("z3_result"),
            violated_invariants=result.get("violated_invariants", []),
            counterexample=result.get("counterexample"),
            formula=result.get("formula"),
            effects=shown,
            timings_ms=timings,
        )


def verify(
    command: str,
    snapshot: dict[str, Any],
    copy_bin: str = "",
    work_dir: str = DEFAULT_WORK_DIR,
    namespace: str = "default",
    solver_timeout_s: float = 5.0,
    solver_memory_mb: int = 512,
    rules: Rules | None = None,
) -> Verdict:
    """Check one write command against the snapshot: start a copy, check, stop the copy."""
    verifier = Verifier(snapshot, copy_bin, work_dir, namespace, solver_timeout_s, solver_memory_mb, rules)
    try:
        return verifier.check(command)
    finally:
        verifier.stop()


def decision_for(z3_result: str | None) -> str:
    """Map Z3's raw answer on the negated safety property to the decision. Only "unsat" approves."""
    if z3_result == "unsat":
        return "APPROVE"
    return "BLOCK"


def reason_for(result: dict[str, Any], note: str) -> str:
    """The reason text for the solver's result, plus the effects note, rules already broken before
    the command, and facts Z3 had to guess (it took the worst value)."""
    z3_result = result.get("z3_result")
    if result.get("error"):
        text = "solver error: " + str(result["error"]) + " (fail-closed)"
    elif z3_result == "sat":
        text = "breaks " + ", ".join(result.get("violated_invariants", []))
    elif z3_result == "unsat":
        text = "no rule can break (" + str(len(result.get("checked_invariants", []))) + " checked)"
    else:
        text = "Z3 could not decide (" + str(z3_result) + "), so it is blocked (fail-closed)"
    if note:
        text = text + "; " + note
    if result.get("pre_state_violations"):
        text = text + "; already broken before the command: " + ", ".join(result["pre_state_violations"])
    if result.get("missing_facts"):
        text = text + "; unknown, so Z3 took the worst value: " + ", ".join(result["missing_facts"])
    return text


def depends_on(doubtful: list[str], result_up: dict[str, Any], result_down: dict[str, Any]) -> str:
    """The reason text when the answer changes with the pods that may be crashing."""
    broken = result_up.get("violated_invariants") or result_down.get("violated_invariants") or []
    return (
        "it depends on whether these pods are up, and they keep restarting: "
        + ", ".join(doubtful)
        + ". One of the two answers breaks "
        + ", ".join(broken)
    )


def not_on_copy(objects: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    """The snapshot's objects that the copy doesn't hold, by key. The copy refused them, or a pod serves
    them (e.g. a webhook)."""
    missing = {}
    for obj in objects:
        if key_of(obj) not in state:
            missing[key_of(obj)] = obj
    return missing


def mark_unread_kinds(copy: ClusterCopy, unread: list[str]) -> None:
    """Resource types the snapshot doesn't hold (M3 couldn't read them, or skips them) are missing from
    the copy. So "not found" and an empty search prove nothing there. Mark their kinds incomplete;
    effects.check_refusals and check_searches then can't tell, and M3 blocks."""
    for key in copy.api_paths:
        api_version, kind = key.split(" ")
        resource = copy.api_paths[key][0]
        group = api_group(api_version)
        name = resource
        if group != "":
            name = resource + "." + group
        if name in unread:
            copy.incomplete_kinds.add(kind)
            copy.unread_kinds.add(kind)


def redacted(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of the effects with every Secret's values hidden. Field names stay, so the verdict
    still says what changed."""
    shown = deepcopy(found)
    for effect in shown:
        if not effect["object"].startswith("Secret "):
            continue
        if "body" in effect:
            effect["body"] = HIDDEN
        for change in effect.get("changes", []):
            change["before"] = HIDDEN
            change["after"] = HIDDEN
    return shown


def _block(
    command: str,
    reason: str,
    stage: str,
    timings: dict[str, float],
    shown: list[dict[str, Any]] | None = None,
) -> Verdict:
    """A BLOCK verdict from a step that stopped the command before Z3 gave an answer."""
    return Verdict(
        command=command,
        decision="BLOCK",
        reason=reason,
        stage=stage,
        effects=shown or [],
        timings_ms=timings,
    )


def _ask_human(
    command: str,
    reason: str,
    stage: str,
    timings: dict[str, float],
    shown: list[dict[str, Any]] | None = None,
) -> Verdict:
    """A BLOCK verdict that a person may overrule: M3 couldn't finish its check."""
    verdict = _block(command, ASK + reason, stage, timings, shown)
    verdict.needs_human = True
    return verdict
