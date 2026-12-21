"""COVERAGE (ARGUS_M2_EXPLAIN_ALL): does the cause explain every component failing now? (no LLM)

M2 stops when one guess holds most of the belief. That says the reads fit the guess, not that the guess
accounts for everything the cluster shows: M2 can blame geo's crash while `user` has no endpoints, which
a crash in geo can't cause. Either the cause is wrong (geo only suffers from what is wrong in user) or
there is a second fault. Both deserve a read before M2 stops.

A failing component is explained by a cause when they are linked:
- it is the cause;
- it calls the cause, directly or through others (M1's graph, and errors that name a crashing service);
- its own problem lines name the cause ("dial tcp mongodb-geo:27017: connection refused");
- the cause's own lines name it (a node "runs ... (geo, rate)", a policy that "selects ... (geo)").
A failing component with no such link is unexplained, unless all it has is errors in its logs that name
no component at all: a caller logs an error for whatever fails below it, so those can't say what they
need explaining by. They are counted apart, as unlinked, and never hold up a stop.

Names match whole words, so `geo` is not found in `mongodb-geo`. A node or policy line names at most four
workloads and counts the rest; the counted ones aren't linked by name.
"""

import re
from collections import deque

from argus.diagnosis.core.models import DiagContext


def coverage(cause: str, ctx: DiagContext) -> dict[str, list[str]]:
    """The failing components a cause in `cause` explains, those it doesn't, and the unlinked ones."""
    known = _known(ctx)
    calls_cause = _reaches(cause, ctx.links)
    out: dict[str, list[str]] = {"explained": [], "unexplained": [], "unlinked": []}
    for component in ctx.failing:
        problems = ctx.problems.get(component, [])
        if component == cause or component in calls_cause:
            out["explained"].append(component)
        elif any(_names(cause, text) for _, text in problems) or _named_by(component, cause, ctx):
            out["explained"].append(component)
        elif problems and all(
            source == "log" and not any(_names(o, text) for o in known if o != component)
            for source, text in problems
        ):
            out["unlinked"].append(component)
        else:
            out["unexplained"].append(component)
    return out


def _reaches(cause: str, links: list[tuple[str, str]]) -> set[str]:
    """Every component that calls `cause`, directly or through others."""
    callers: dict[str, set[str]] = {}
    for caller, callee in links:
        callers.setdefault(callee, set()).add(caller)
    seen: set[str] = set()
    queue = deque(callers.get(cause, set()))
    while queue:
        caller = queue.popleft()
        if caller not in seen:
            seen.add(caller)
            queue.extend(callers.get(caller, set()))
    return seen  # the cause itself, in a loop of calls, is explained anyway


def _named_by(component: str, cause: str, ctx: DiagContext) -> bool:
    """The cause's own problem lines name `component`."""
    return any(_names(component, text) for _, text in ctx.problems.get(cause, []))


def _known(ctx: DiagContext) -> list[str]:
    names = [*ctx.failing, *(c.service for c in ctx.candidates)]
    names += [s for link in ctx.links for s in link]
    return list(dict.fromkeys(names))


def _names(name: str, text: str) -> bool:
    """`text` names `name` as a whole word: "mongodb-geo:27017" names mongodb-geo, not geo."""
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) is not None
