"""SECOND LOOK (ARGUS_M2_SECOND_LOOK): is a problem that just began still there later? (read-only, no LLM)

Some trouble passes on its own. SREGym's noise kills a pod, slows one or drops half its packets for two
minutes; in production a deploy, a network blip or a node hiccup does the same. The sweep already reports
a replaced pod, old restarts and old warnings as past. What one look can't tell apart is a problem that
began a minute ago and is still going: a burst of noise looks just like a fault injected a minute ago.
Time does: a passing problem is over within two minutes, a fault stays.

A problem is new when its evidence began less than PASSING_S ago. Two kinds say when they began: a
workload's errors logged now (the first of them) and pods up but not ready (their Ready condition's
change). When every problem now on some component is new, the sweep alone can't say whether that
component is a suspect. M2 then waits until a passing problem would be over plus FRESH_S, counted from
the first sweep (at most PASSING_S + FRESH_S), and sweeps again. Only the sweep's kept lines count: a
problem cut by its cap makes nothing a suspect, so it is not waited for.

The second sweep is judged in full, its cut lines included: a component whose problem is cut there
for lines that are new there is still not well.

A component's new problems last when the second sweep still sees a problem now on it: pods not ready
or worse, or errors in its logs logged in the last FRESH_S. Otherwise they passed: each becomes a past
line saying how much later it was gone, its warnings (problems now only because of it) pass with it,
and its repair is dropped. A component the second sweep couldn't read keeps its problems. Problems that
were not new are not judged again, and what the second sweep sees for the first time is left out: it
would need a second look of its own.

Like an alert rule that must hold for some minutes before it fires, this trades time for fewer false
suspects: a fault injected just before M2 starts is new too, so a run can wait up to 3.5 minutes.
Limits: a fault that logs an error less often than once a FRESH_S reads as passed; noise that hits the
same component again during the second sweep reads as lasting; an error that also showed in an earlier
burst within the log window counts from that burst, so it isn't new.
"""

import time

from argus.diagnosis.loop import sweep
from argus.diagnosis.loop.sweep import Finding, SweepReport, _ago, _read_ok, run_sweep
from argus.diagnosis.ports.base import ReadExecutor

PASSING_S = 150  # a problem younger than this may still pass on its own (SREGym's noise lasts 120 s)
FRESH_S = 60  # at the second look, an error logged this recently is still happening
PASSED_RANK = 22  # among past lines: after old restarts (20) and old warnings (21)


def pause(seconds: float) -> None:
    """How M2 waits for the second look. Tests replace it."""
    time.sleep(seconds)


def is_new(f: Finding) -> bool:
    return f.now and f.started_s is not None and f.started_s < PASSING_S


def unsure(report: SweepReport) -> dict[str, list[Finding]]:
    """component -> its problems now, for each component whose every problem now (besides warnings) is new.
    The kept lines only: those are what the adapter makes suspects of."""
    by_component: dict[str, list[Finding]] = {}
    for f in report.findings:
        if f.now and not f.tied:
            by_component.setdefault(f.component, []).append(f)
    return {c: found for c, found in by_component.items() if all(is_new(f) for f in found)}


def wait_s(new: list[Finding]) -> float:
    """From the first sweep: until the newest problem would be over if it passes, plus FRESH_S."""
    return max(PASSING_S - (f.started_s or 0.0) for f in new) + FRESH_S


def second_look(reads: ReadExecutor, report: SweepReport, logs: bool) -> SweepReport:
    """Sweep again when some component's every problem is new; what passed by then becomes past.
    Changes `report` in place and returns it; its second_look says what was checked and what passed."""
    waiting = unsure(report)
    if not waiting:
        report.second_look = {"after_s": 0, "checked": [], "passed": []}
        return report
    new = [f for found in waiting.values() for f in found]
    checked = [f.line() for f in new]
    pause(max(0.0, wait_s(new) - (sweep.now_utc() - report.at).total_seconds()))
    again = run_sweep(reads, report.namespace, now=sweep.now_utc(), logs=logs)
    later = (again.at - report.at).total_seconds()
    passed = [c for c, found in waiting.items() if _readable(c, found, again) and not _lasts(c, again)]
    for f in report.uncapped:
        if f.component in passed and f.now:
            f.now, f.rank = False, PASSED_RANK
            was = f.text.replace(" now:", ":", 1)  # "NotReady now: ..." described the first look
            f.text = f"past only, gone at a second look {_ago(later)} later: {was}"
    for c in passed:
        report.statuses[c] = again.statuses.get(c, "Running")
        report.repairs.pop(c, None)
    report.findings.sort(key=lambda f: (not f.now, f.rank))
    report.reads += [{**r, "what": f"again: {r['what']}"} for r in again.reads]
    report.second_look = {
        "after_s": round(later),  # how long after the first sweep the second one ran
        "checked": checked,
        "passed": [f.line() for f in report.uncapped if f.component in passed and not f.now],
    }
    return report


def _readable(component: str, found: list[Finding], again: SweepReport) -> bool:
    """The second sweep read what these problems need: the pods, and the logs for an error in them."""
    if not _read_ok(again, "pods"):
        return False
    return component in again.logs_read or not any(f.signal.startswith("log_") for f in found)


def _lasts(component: str, again: SweepReport) -> bool:
    """A problem now on the component at the second look: in its pods or objects, or a fresh error."""
    for g in again.uncapped:
        if g.component != component or not g.now:  # a warning is now only while such a problem is
            continue
        if not g.signal.startswith("log_") or (g.last_s is not None and g.last_s <= FRESH_S):
            return True
    return False
