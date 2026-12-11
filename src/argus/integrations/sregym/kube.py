"""kubectl under SREGym: the context check, reads for the modules, and the executor M4 calls.

SREGym gives each agent its own kubeconfig (the KUBECONFIG variable). Its only context,
`sregym-agent`, goes through SREGym's API proxy, which hides SREGym's own resources.
Every command here names that context, so none can reach another cluster.
Commands run without a shell (shlex.split, then subprocess), so `|`, `;` or `$(...)` can't start
anything else.
"""

import shlex
import subprocess
import time

from argus.contracts import ExecutionResult, ProposedAction
from argus.diagnosis.core.readonly import TARGET_FLAGS, is_read_only
from argus.diagnosis.ports.base import ReadResult
from argus.integrations.sregym.runlog import RunLog

SREGYM_CONTEXT = "sregym-agent"
TIMEOUT_S = 60.0
OUTPUT_CHARS = 2000  # how much of a command's output the run log keeps


def current_context() -> str:
    """The kube context kubectl uses now, or "" if there is none."""
    done = subprocess.run(
        ["kubectl", "config", "current-context"], capture_output=True, text=True, timeout=10, check=False
    )
    return done.stdout.strip()


def run_kubectl(command: str, context: str, timeout_s: float = TIMEOUT_S) -> tuple[bool, str]:
    """Run one kubectl command on `context`. Return (ok, the output or the error)."""
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return False, f"refused: can't split the command ({exc})"
    if not argv or argv[0] != "kubectl":
        return False, "refused: not a kubectl command"
    for token in argv:
        flag = token.split("=", 1)[0]
        if flag in TARGET_FLAGS:  # --context, --kubeconfig, --server ...: the cluster is fixed here
            return False, f"refused: the command sets its own target ({flag})"
    argv = argv + ["--context", context]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout_s:.0f} s"
    if done.returncode != 0:
        return False, done.stderr.strip() or f"kubectl exited with code {done.returncode}"
    return True, done.stdout


class KubectlReads:
    """M2's ReadExecutor on the live cluster. It runs read-only commands only."""

    def __init__(self, context: str, log: RunLog) -> None:
        self.context = context
        self.log = log

    def run(self, command: str) -> ReadResult:
        if not is_read_only(command):
            self.log.write("read", command=command, ok=False, output="refused: not read-only")
            return ReadResult(output="refused: not a read-only kubectl command", ok=False)
        started = time.perf_counter()
        ok, output = run_kubectl(command, self.context)
        latency_ms = (time.perf_counter() - started) * 1000
        self.log.write("read", command=command, ok=ok, ms=round(latency_ms), output=output[:OUTPUT_CHARS])
        return ReadResult(output=output, ok=ok, latency_ms=latency_ms)


class Executor:
    """What M4's execution handler calls to run an action.

    M4's handle_action calls it for reads, and for writes that M3 approved. A write also needs
    the apply_fixes switch on (ARGUS_APPLY_FIXES), so nothing changes the cluster until a person
    turns that on. M4 decides "read" from the action's label without asking M3, so a command
    labelled as a read that isn't read-only is refused here.
    """

    def __init__(self, context: str, apply_fixes: bool, log: RunLog) -> None:
        self.context = context
        self.apply_fixes = apply_fixes
        self.log = log

    def __call__(self, action: ProposedAction) -> ExecutionResult:
        # Anything that isn't plainly read-only counts as a write, whatever M2 labelled it.
        write = action.is_write or not is_read_only(action.command)
        if write and not action.is_write:
            # Labelled as a read, but it isn't one: M3 never checked it, so it never runs.
            result = ExecutionResult(
                command=action.command,
                executed=False,
                error="refused: labelled as a read, but not read-only, so M3 never checked it",
            )
        elif write and not self.apply_fixes:
            result = ExecutionResult(
                command=action.command, executed=False, output="not run: ARGUS_APPLY_FIXES is off"
            )
        else:
            ok, output = run_kubectl(action.command, self.context)
            if ok:
                result = ExecutionResult(command=action.command, executed=True, output=output)
            else:
                result = ExecutionResult(command=action.command, executed=False, error=output)
        self.log.write(
            "command",
            command=action.command,
            write=write,
            executed=result.executed,
            output=result.output[:OUTPUT_CHARS],
            error=result.error,
        )
        return result
