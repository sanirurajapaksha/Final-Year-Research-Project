"""F2 step 5, Stage 2: keep a Stage 1 anomaly only if its service is on the failing call path.

When M1 can't tell where the fault is, it prunes less rather than risk throwing evidence away:
- no failing spans in the window: nothing is pruned;
- a failed call has no span from its callee: signals from services the caller called elsewhere in
  the window, and from services outside the call graph, are kept, because one of them may be
  that unseen callee.

The service that calls a crashed one may not trace that call, so the graph can't always show who depends on
it. A database sends no spans at all; another service may have answered earlier in the window, and is then
in the graph but off the failing path. So a service is kept, in the graph or not, when one of its pods
crashed or can't start, in a namespace the traced services run in. Crashes elsewhere, e.g. in kube-system,
are still pruned.
"""

from collections.abc import Set
from dataclasses import dataclass

from argus.context.sdg import ServiceGraph
from argus.contracts import AnomalySignal, K8sEntity

OFF_PATH = "in the call graph but not on the failing path"
OFF_GRAPH = "not in the call graph"


@dataclass(frozen=True)
class PrunedSignal:
    """A Stage 1 anomaly that Stage 2 removed, and why. Stays inside M1 (experiments, UI)."""

    signal: AnomalySignal
    reason: str


def crashed_in_app(entities: list[K8sEntity], graph: ServiceGraph, crash_statuses: Set[str]) -> set[str]:
    """Services with a crashed pod, in a namespace that the graph's services run in."""
    app = {entity.namespace for entity in entities if entity.service in graph.services}
    return {
        entity.service for entity in entities if entity.namespace in app and entity.status in crash_statuses
    }


def prune(
    signals: list[AnomalySignal], graph: ServiceGraph, crashed: Set[str] = frozenset()
) -> tuple[list[AnomalySignal], list[PrunedSignal]]:
    """Split Stage 1 anomalies into (kept, pruned), keeping their original order.

    `crashed`: services to keep wherever they are in the graph, from `crashed_in_app`."""
    if not graph.failing:
        return list(signals), []

    path = graph.failing_path()
    maybe_unseen = graph.possible_unseen_callees()
    kept: list[AnomalySignal] = []
    pruned: list[PrunedSignal] = []
    for signal in signals:
        if signal.service in path or signal.service in maybe_unseen or signal.service in crashed:
            kept.append(signal)
        elif signal.service in graph.services:
            pruned.append(PrunedSignal(signal, OFF_PATH))
        elif graph.unseen_callees:
            kept.append(signal)
        else:
            pruned.append(PrunedSignal(signal, OFF_GRAPH))
    return kept, pruned
