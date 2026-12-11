"""Step 2: the Constraint Extractor (no LLM).

Turns the cluster state into the facts the formula needs: for each deployment its replicas, its
minimum (from its PodDisruptionBudget) and its rolling-update limits; for each PVC whether a pod
uses it.

The cluster state is what read-only `kubectl get ... -o json` prints, from a file or from a live
cluster (live_kubectl). Read-only: only `kubectl get` commands are built, and the runner refuses
anything else. The namespace comes from the proposed command, so it must be a valid namespace
name before it goes into a read command (otherwise text like `ns --server=...` adds flags).
"""

import re
from collections.abc import Callable
from typing import Any

Runner = Callable[[str], str]

# A namespace name is a DNS-1123 label: at most 63 characters, lowercase letters, digits and '-',
# starting and ending with a letter or digit (Kubernetes docs, "Object Names and IDs").
NAMESPACE_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")


def extract(namespace: str, run: Runner) -> dict[str, Any]:
    """Return M3's facts for one namespace."""
    raise NotImplementedError


def is_read_only(command: str) -> bool:
    """True only for `kubectl get ...`."""
    raise NotImplementedError


def _get(run: Runner, resource: str, namespace: str) -> list[dict[str, Any]]:
    """The items that one read-only `kubectl get RESOURCE -n NAMESPACE -o json` returns."""
    raise NotImplementedError


def _deployment_facts(item: dict[str, Any], pdbs: list[dict[str, Any]]) -> dict[str, Any]:
    """One deployment's facts: replicas, minimum, maxUnavailable and maxSurge.

    The Recreate strategy stops every pod before it starts the new ones (maxUnavailable 100%).
    """
    raise NotImplementedError


def _min_available(deployment: dict[str, Any], pdbs: list[dict[str, Any]]) -> int | None:
    """Minimum replicas, from the PodDisruptionBudget (PDB) that selects this deployment's pods.

    A percentage minAvailable is rounded up (Kubernetes docs, "Specifying a Disruption Budget").
    None when the minimum can't be known; M3 then fails safe.
    """
    raise NotImplementedError


def _selects(selector: dict[str, Any] | None, labels: dict[str, str]) -> bool | None:
    """True if a PDB selector picks pods with these labels, False if not, None if M3 can't tell.

    policy/v1: a missing (null) selector picks no pods; an empty one ({}) picks every pod
    (Kubernetes API reference, PodDisruptionBudgetSpec).
    """
    raise NotImplementedError


def _claims_in_use(pods: list[dict[str, Any]]) -> set[str]:
    """Names of the PVCs some pod uses ("in active use" = a Pod object uses it, Kubernetes docs)."""
    raise NotImplementedError


def live_kubectl(context: str, timeout_s: float = 10.0) -> Runner:
    """A runner that calls kubectl on one named context, read-only.

    The context is always passed explicitly, so a command can't reach another cluster.
    """
    raise NotImplementedError
