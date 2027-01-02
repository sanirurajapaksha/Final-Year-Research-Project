"""ADAPT step: M1's SemanticContext -> M2's DiagContext (candidates, failing path, symptoms).

Two modes, picked by what M1 sent:
- graph: M1 F2 gave `failing_services` and `dependencies`. The failing path follows M1 F2: failing
  services plus their callers up to the entry point, even callers that report no error. The deepest
  failing service is the origin: errors start there and climb up the call chain. Two weight schemes:
    almanac - origin 1.5, the rest of the failing path 1.0, every other known service 0.5.
    hop     - graded by hops up from the origin (0: 1.5, 1: 1.0, 2: 0.7, 3+: 0.5), because the
              further up a service is, the more likely it only shows someone else's failure; plus
              quiet dependencies at 1.0: services the origin calls, or names in its errors, that
              report nothing themselves (a dead redis only shows up in its caller's logs).
- signals: no graph (M1 Stage 1 only). Every service with a kept signal gets 1.0,
  and the one with the most signals gets 1.5. Both schemes are the same here.
An empty context gives no candidates; `notes` says why, so the report can explain it.

Before either mode, a crashing service joins the failing set: a pod in CrashLoopBackOff (or that
OOMKilled), a container that can't start (ImagePullBackOff, Stuck in ContainerCreating, ...) or a
FATAL log is a failure even when no trace shows it. A database sends no spans, so M1's graph misses
it; when a failing service's own error names it ("Addr: mongodb-geo:27017"), that caller -> crashing
service edge is added, which makes the crashing service the origin.

When no error names it (gRPC only says "code = Unavailable desc = connection error"), the crashed
service and the traced service at the bottom of the failing path tie as deepest. A traced service
whose signals only report failed calls (an error rate, "connection refused", "deadline exceeded") is
then taken as the crashed service's caller: it gets the weight one hop up, and the crashed service
stays the origin. A traced service with an error of its own ("CART_ADDR not set", high CPU) keeps the
tie, so two independent faults are still both tested first.
"""

import re
from collections import Counter, deque
from typing import Literal

from argus.contracts import SemanticContext
from argus.diagnosis.core.models import Candidate, DiagContext, Role

DEEPEST = 1.5
ON_PATH = 1.0
OTHER = 0.5

HOP_UP = {0: 1.5, 1: 1.0, 2: 0.7}  # hops up from the origin -> weight; further up gets FAR
FAR = 0.5
QUIET = 1.0

# A service named in an error line: "failed to connect to redis", "dial tcp: lookup redis-cart",
# or a driver's address field, "Addr: mongodb-geo:27017" (not an access-log field like remote_addr).
NAMED_SERVICE = re.compile(
    r"(?:(?:connect(?:ing)?\s+to|lookup|dial\s+tcp:?|desc\s*=)\s+|(?<![\w-])(?i:addr)\s*[:=]\s*)"
    r"([a-z][a-z0-9-]*[a-z0-9])"
)
NOT_A_SERVICE = {
    *("the", "a", "an", "it", "server", "host", "service", "upstream", "localhost", "tcp"),
    # what gRPC writes after "desc =": "connection error", "transport is closing", "context deadline ..."
    *("connection", "transport", "context", "all", "latest", "error", "name", "unexpected", "no", "failed"),
}

# A service is crashing when its pod status or a kept signal says so, traces or not. A container that
# can't start fails the same way; M1 sends those states as a node status and as a signal (#66).
# Pending, ContainerCreating and PodInitializing are left out: a pod passes through them every time it
# starts. M1 says "Stuck in ..." once nothing about a starting pod has changed for 2 minutes (#67).
CANT_START = {
    "imagepullbackoff",
    "errimagepull",
    "invalidimagename",
    "createcontainerconfigerror",
    "createcontainererror",
    "stuck in containercreating",
    "stuck in podinitializing",
}
CRASH_STATUS = {"crashloopbackoff", "oomkilled", "error", *CANT_START}
FATAL_SIGNALS = {"log_fatal", "crashloopbackoff", "oomkilled", *CANT_START}

# A signal that only reports a call that failed below the service: what a caller of a crashed service logs.
FAILED_CALL = re.compile(
    r"code\s*=\s*(?:unavailable|deadlineexceeded)|unavailable|connection (?:refused|reset|error|closed)"
    r"|deadline exceeded|timed out|timeout|no reachable servers|server selection|transport is closing"
    r"|failed to connect|dial tcp|bad gateway|no healthy upstream|upstream connect|\b50[234]\b",
    re.IGNORECASE,
)
FAILED_CALL_METRIC = re.compile(r"5xx|error_rate|latency", re.IGNORECASE)  # not cpu or memory: its own

Scheme = Literal["almanac", "hop"]


def adapt(context: SemanticContext, namespace: str, scheme: Scheme = "almanac") -> DiagContext:
    """Turn M1's context into what the loop diagnoses from. Pure: no I/O, no LLM."""
    context = with_crashing_services(context)
    if context.failing_services and context.dependencies:
        path = failing_path(context)
        candidates = _graph_candidates(context, path, scheme)
    else:
        path = []
        candidates = _signal_candidates(context)
    return DiagContext(
        namespace=namespace,
        candidates=candidates,
        symptoms=_symptoms(context),
        failing_path=path,
        node_status={n.name: n.k8s_status for n in context.nodes if n.k8s_status},
        notes=context.notes,
        failing=list(context.failing_services),
        problems=_problems(context),
        links=list(context.dependencies),
        signals=_signals(context),
    )


def _signals(context: SemanticContext) -> dict[str, list[tuple[str, str, str]]]:
    """Every kept signal per component, as (source, name, evidence), in M1's order."""
    signals: dict[str, list[tuple[str, str, str]]] = {}
    for signal in context.kept_signals:
        signals.setdefault(signal.service, []).append((signal.source, signal.name, signal.evidence))
    return signals


def _problems(context: SemanticContext) -> dict[str, list[tuple[str, str]]]:
    """Each failing service's own signals as (source, evidence); ("m1", "") when M1 sent none."""
    problems: dict[str, list[tuple[str, str]]] = {s: [] for s in context.failing_services}
    for signal in context.kept_signals:
        if signal.service in problems:
            problems[signal.service].append((signal.source, signal.evidence))
    return {s: found or [("m1", "")] for s, found in problems.items()}


def with_crashing_services(context: SemanticContext) -> SemanticContext:
    """M1's context with crashing services added to `failing_services`, and an edge from each failing
    service whose own errors name a crashing service to that service, also when that service was
    failing already (M2's sweep marks every crashing service failing). Unchanged when none crash."""
    crashing = _crashing(context)
    if not crashing:
        return context
    failing = [*context.failing_services, *(s for s in crashing if s not in context.failing_services)]
    known = _known_services(context)
    edges = list(context.dependencies)
    for signal in context.kept_signals:
        if signal.service not in failing:
            continue
        for name in NAMED_SERVICE.findall(signal.evidence):
            target = _resolve(name, known)
            edge = (signal.service, target)
            if target in crashing and target != signal.service and edge not in edges:
                edges.append(edge)
    return context.model_copy(update={"failing_services": failing, "dependencies": edges})


def _crashing(context: SemanticContext) -> list[str]:
    """Services whose pod is crash-looping or that logged FATAL (kube-system is the cluster's own)."""
    found = [n.name for n in context.nodes if (n.k8s_status or "").lower() in CRASH_STATUS]
    found += [s.service for s in context.kept_signals if s.name.lower() in FATAL_SIGNALS]
    return [s for s in dict.fromkeys(found) if not s.startswith("kube-")]


def failing_path(context: SemanticContext) -> list[str]:
    """M1's failing path: failing services plus their callers up to the entry point, caller -> callee.

    A caller is on the path even when it reports no error itself (e.g. a gateway that catches a
    downstream error), because the failing requests went through it.
    """
    failing = set(context.failing_services)
    on_path = _with_upstream_callers(context, failing)
    callees = _callees_within(context, on_path)
    if context.entry_point in on_path:
        starts = [context.entry_point]
    else:  # no entry point: start from path services no other path service calls
        called = {c for cs in callees.values() for c in cs}
        starts = sorted(on_path - called) or sorted(on_path)
    order: list[str] = []
    queue = deque(starts)
    while queue:  # breadth-first, so a service appears after everything that calls it
        service = queue.popleft()
        if service in order:
            continue
        order.append(service)
        queue.extend(sorted(callees.get(service, set())))
    # A failing service the walk can't reach (e.g. an edge M1 missed) still belongs on the path.
    # A healthy caller the entry point doesn't reach is not on the failing requests' route, so it stays off.
    return order + sorted(failing - set(order))


def _with_upstream_callers(context: SemanticContext, failing: set[str]) -> set[str]:
    """The failing services and every service calling them, directly or not, stopping at the entry point."""
    callers: dict[str, set[str]] = {}
    for caller, callee in context.dependencies:
        if caller != callee:
            callers.setdefault(callee, set()).add(caller)
    found = set(failing)
    queue = deque(failing)
    while queue:
        service = queue.popleft()
        if service == context.entry_point:  # the requests entered here, so nothing above it is on the path
            continue
        for caller in callers.get(service, set()) - found:
            found.add(caller)
            queue.append(caller)
    return found


def _callees_within(context: SemanticContext, services: set[str]) -> dict[str, set[str]]:
    """Dependency edges with both ends in `services`: who each of them calls inside that set."""
    callees: dict[str, set[str]] = {}
    for caller, callee in context.dependencies:
        if caller in services and callee in services and caller != callee:
            callees.setdefault(caller, set()).add(callee)
    return callees


def _graph_candidates(context: SemanticContext, path: list[str], scheme: Scheme) -> list[Candidate]:
    failing = set(context.failing_services)
    callees = _callees_within(context, set(path))
    # Deepest = a failing service with no failing service below it, so the errors start there.
    # "Below" follows the whole path, healthy hops included (frontend -> gateway -> cart: cart is below).
    # Only failing services qualify: a healthy caller on the path never originates the errors.
    failing_in_order = [s for s in path if s in failing]
    deepest = {s for s in failing_in_order if not _descendants(s, callees) & failing}
    # A failing cycle has no leaf, so fall back to the last failing service on the path.
    deepest = deepest or {failing_in_order[-1]}
    deepest, callers = _callers_of_untraced_crashes(context, deepest)

    hops = _hops_up({**dict.fromkeys(callers, 1), **dict.fromkeys(deepest, 0)}, callees)
    roles: dict[str, tuple[Role, int | None]] = {
        s: ("origin", 0) if s in deepest else ("upstream", hops.get(s)) for s in path
    }
    # Names read from log text only join under the hop scheme, so "almanac" stays exactly the Almanac's.
    for service in _quiet_dependencies(context, deepest, set(path), from_logs=scheme == "hop"):
        roles.setdefault(service, ("quiet-dependency", 1))
    for service in _known_services(context):
        roles.setdefault(service, ("other", None))

    weigh = _hop_weight if scheme == "hop" else _almanac_weight
    candidates = {s: Candidate(service=s, weight=weigh(r, h), role=r, hops=h) for s, (r, h) in roles.items()}
    return _ranked(candidates, path)


def _almanac_weight(role: Role, hops: int | None) -> float:
    if role == "origin":
        return DEEPEST
    return ON_PATH if role == "upstream" else OTHER


def _hop_weight(role: Role, hops: int | None) -> float:
    if role == "origin":
        return DEEPEST
    if role == "upstream":
        # A path service the backwards walk can't reach (an edge M1 missed) keeps the plain path weight.
        return ON_PATH if hops is None else HOP_UP.get(hops, FAR)
    return QUIET if role == "quiet-dependency" else OTHER


def _callers_of_untraced_crashes(context: SemanticContext, deepest: set[str]) -> tuple[set[str], set[str]]:
    """(origins, callers): the deepest services split when a crashed service no trace shows ties with
    traced ones. A tied service that is not crashing and only reports failed calls is taken as the
    crashed service's caller (see the module docstring); every other tied service stays an origin."""
    crashed = set(_crashing(context))
    called = {callee for caller, callee in context.dependencies if caller != callee}
    if not any(s in crashed and s not in called for s in deepest):
        return deepest, set()
    callers = {s for s in deepest - crashed if _reports_only_failed_calls(s, context)}
    return deepest - callers, callers


def _reports_only_failed_calls(service: str, context: SemanticContext) -> bool:
    """Every kept signal of `service` reports a call that failed below it: an error-rate or latency
    metric, or an error line about a failed call. A service with no signal of its own counts too."""
    for signal in context.kept_signals:
        if signal.service != service:
            continue
        if signal.source == "metric" and FAILED_CALL_METRIC.search(signal.name):
            continue
        if signal.source in ("log", "span") and FAILED_CALL.search(signal.evidence):
            continue
        return False
    return True


def _hops_up(starts: dict[str, int], callees: dict[str, set[str]]) -> dict[str, int]:
    """Hops from each path service down to the nearest origin, walking the path's calls backwards.
    `starts` gives each origin 0 and each caller of an untraced crash 1."""
    callers: dict[str, set[str]] = {}
    for caller, called in callees.items():
        for callee in called:
            callers.setdefault(callee, set()).add(caller)
    hops = dict(starts)
    queue = deque(sorted(starts, key=lambda s: (starts[s], s)))  # nearest first, so the shortest wins
    while queue:  # breadth-first, so each service keeps its shortest distance
        service = queue.popleft()
        for caller in sorted(callers.get(service, set())):
            if caller not in hops:
                hops[caller] = hops[service] + 1
                queue.append(caller)
    return hops


def _quiet_dependencies(
    context: SemanticContext, origins: set[str], on_path: set[str], from_logs: bool
) -> list[str]:
    """One hop below the origin, reporting nothing: the origin's callees in M1's graph and, when
    `from_logs`, services its error lines name. A dead redis never logs; only its caller says so."""
    found = [callee for caller, callee in context.dependencies if caller in origins and callee not in on_path]
    if from_logs:
        known = _known_services(context)
        for signal in context.kept_signals:
            if signal.service not in origins:
                continue  # an upstream service naming something points down the path, not past the origin
            for name in NAMED_SERVICE.findall(signal.evidence):
                service = _resolve(name, known)
                if name not in NOT_A_SERVICE and service not in on_path:
                    found.append(service)
    return list(dict.fromkeys(found))


def _resolve(name: str, known: list[str]) -> str:
    """'redis' in a log line -> 'redis-cart' when M1 knows a service by that longer name."""
    if name in known:
        return name
    for service in known:
        if service.startswith(f"{name}-") or service.endswith(f"-{name}"):
            return service
    return name


def _descendants(service: str, callees: dict[str, set[str]]) -> set[str]:
    """Every service `service` reaches through `callees`, directly or not, not counting itself."""
    seen: set[str] = set()
    queue = deque(callees.get(service, set()))
    while queue:
        callee = queue.popleft()
        if callee in seen:
            continue
        seen.add(callee)
        queue.extend(callees.get(callee, set()))
    return seen - {service}


def _signal_candidates(context: SemanticContext) -> list[Candidate]:
    counts = Counter(signal.service for signal in context.kept_signals)
    candidates = {s: Candidate(service=s, weight=ON_PATH, role="has-signals") for s in counts}
    for service in context.failing_services:
        candidates.setdefault(service, Candidate(service=service, weight=ON_PATH, role="has-signals"))
    if counts:
        top = max(counts.values())
        for service, n in counts.items():
            if n == top:  # a tie keeps every tied service at the top; the loop's tests decide
                candidates[service] = Candidate(service=service, weight=DEEPEST, role="top-signals")
    for service in _known_services(context):
        candidates.setdefault(service, Candidate(service=service, weight=OTHER))
    return _ranked(candidates, [])


def _known_services(context: SemanticContext) -> list[str]:
    """Every service M1 mentioned anywhere, in a stable order."""
    names = [*context.services, *(node.name for node in context.nodes)]
    names += [s for edge in context.dependencies for s in edge]
    names += [signal.service for signal in context.kept_signals]
    return list(dict.fromkeys(names))


def _ranked(candidates: dict[str, Candidate], path: list[str]) -> list[Candidate]:
    """Highest weight first; ties keep failing-path order, then go alphabetically."""
    position = {s: i for i, s in enumerate(path)}
    order = sorted(candidates, key=lambda s: (-candidates[s].weight, position.get(s, len(path)), s))
    return [candidates[s] for s in order]


def _symptoms(context: SemanticContext) -> list[str]:
    """What the LLM and the report see: M1's symptoms, then its anomaly lines, without repeats."""
    lines = context.anomalies or signal_lines(context)
    return list(dict.fromkeys([*context.symptoms, *lines]))


def signal_lines(context: SemanticContext) -> list[str]:
    """M1's kept signals as lines, for when M1 sent no anomaly lines: "cart: log_error (...)"."""
    return [f"{signal.service}: {signal.name} ({signal.evidence})" for signal in context.kept_signals]
