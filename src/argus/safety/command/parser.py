"""Step 1: read the command (no LLM).

Turns one kubectl command into a structured action: what the command changes, and on which object.
Run the pre-filter first: this module assumes a single, plain kubectl command.

Two layers:
- kubectl_ast.build reads the syntax of any kubectl command (command path, flags, arguments), using
  kubectl's own grammar.
- This module gives meaning to the verbs M3 models, one small function each.

Rules that stay:
- A flag this module doesn't model for the verb is rejected, not ignored: ignoring a flag could
  change what the command does. Only COMMON_FLAGS are allowed for every verb.
- A namespaced command must give -n: without it, kubectl uses its current context's namespace,
  which M3 can't see, so M3 could check a different object from the one that is changed.
- Anything it can't read raises ParseError, and the command is blocked.

What an Action changes is in params["change"] (plans/M3_flow.md §3.2):
- "none":    nothing in the cluster changes (wait; cp out of a pod);
- "unknown": the named object can end up in any state (edit; the compiler leaves it free).
Built so far: wait, cp, edit. Every other verb raises ParseError until plan step 3.
"""

from dataclasses import dataclass, field
from typing import Any

from argus.safety.command import kubectl_ast
from argus.safety.command.kubectl_ast import CommandAST, ParseError

# Flags allowed for every verb: they say where the command runs, not what it does.
COMMON_FLAGS = {"namespace"}

# kubectl's names for a deployment, as typed.
DEPLOYMENT_ALIASES = {"deployment", "deployments", "deploy"}
# kubectl's names for other kinds, as typed -> the name M3 uses.
DELETE_KINDS = {
    "pod": "pod",
    "pods": "pod",
    "po": "pod",
    "pvc": "pvc",
    "pvcs": "pvc",
    "persistentvolumeclaim": "pvc",
    "persistentvolumeclaims": "pvc",
    "namespace": "namespace",
    "namespaces": "namespace",
    "ns": "namespace",
}


@dataclass(frozen=True)
class Action:
    verb: str
    kind: str
    name: str
    namespace: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_request(self) -> dict[str, Any]:
        return {
            "verb": self.verb,
            "kind": self.kind,
            "name": self.name,
            "namespace": self.namespace,
            "params": dict(self.params),
        }


def parse(command: str) -> Action:
    """Read one kubectl command into an Action. Raises ParseError if it can't."""
    tree = kubectl_ast.build(command)
    if tree.verb == "wait":
        return _parse_wait(tree)
    if tree.verb == "cp":
        return _parse_cp(tree)
    if tree.verb == "edit":
        return _parse_edit(tree)
    raise ParseError(f"kubectl {tree.verb} is not supported yet")


def _parse_wait(tree: CommandAST) -> Action:
    """kubectl wait KIND/NAME -n NS [--for=...] [--timeout=...]: waits, changes nothing."""
    _reject_unmodelled_flags(tree, {"for", "timeout"})
    namespace = required_namespace(tree.flags)
    kind, name = resource(tree.args)
    return Action("wait", kind, name, namespace, {"change": "none"})


def _parse_cp(tree: CommandAST) -> Action:
    """kubectl cp POD:PATH LOCAL_PATH -n NS [-c CONTAINER]: a copy out of a pod changes nothing.

    A copy into a pod changes files inside a container, which M3's state doesn't hold, so it is
    blocked. The local side is the agent's own machine, also outside M3's model.
    """
    _reject_unmodelled_flags(tree, {"container"})
    namespace = required_namespace(tree.flags)
    if len(tree.args) != 2:
        raise ParseError("kubectl cp needs a source and a destination")
    source = tree.args[0]
    destination = tree.args[1]
    if ":" in destination:
        raise ParseError("cp into a pod changes files inside a container, which M3 doesn't model")
    if ":" not in source:
        raise ParseError("kubectl cp needs a pod as its source (POD:PATH)")
    pod = source.split(":", 1)[0]
    if pod == "" or "/" in pod:
        raise ParseError("give the pod's namespace with -n, not as NAMESPACE/POD")
    return Action("cp", "pod", pod, namespace, {"change": "none"})


def _parse_edit(tree: CommandAST) -> Action:
    """kubectl edit KIND NAME -n NS: the new content is typed later, so the change is unknown.

    Only kinds M3 has rules for are read; any other kind is blocked as not modelled.
    """
    _reject_unmodelled_flags(tree, set())
    namespace = required_namespace(tree.flags)
    kind, name = resource(tree.args)
    if kind in DEPLOYMENT_ALIASES:
        kind = "deployment"
    elif DELETE_KINDS.get(kind) == "pod":
        kind = "pod"
    else:
        raise ParseError(f"edit of {kind} is not modelled")
    return Action("edit", kind, name, namespace, {"change": "unknown"})


def _reject_unmodelled_flags(tree: CommandAST, allowed: set[str]) -> None:
    """Raise ParseError for any flag that is neither in `allowed` nor in COMMON_FLAGS."""
    for name in tree.flags:
        if name not in allowed and name not in COMMON_FLAGS:
            raise ParseError(f"flag --{name} isn't modelled for kubectl {tree.verb}")


def required_namespace(flags: dict) -> str:
    """The -n value. Raises ParseError if it is missing or empty."""
    namespace = flags.get("namespace", "")
    if namespace == "":
        raise ParseError("a namespaced command must give -n")
    return namespace


def resource(args: tuple[str, ...] | list[str]) -> tuple[str, str]:
    """Return (kind as typed, in lower case, name) for exactly one object: 'KIND NAME' or 'KIND/NAME'."""
    pairs = kubectl_ast.objects(list(args))
    if len(pairs) != 1 or pairs[0][1] == "":
        raise ParseError("expected one object, as TYPE NAME or TYPE/NAME")
    return pairs[0]


def _effect_of(patch_text: str) -> tuple[str, int | None]:
    """Which one part of a deployment a patch touches, read from the patch JSON itself."""
    raise NotImplementedError


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build one JSON object, refusing a key given twice.

    Python keeps the last value of a repeated key; kubectl or the API server might not, so M3
    could check a different value from the one that runs.
    """
    raise NotImplementedError


def _labels_or_annotations_only(metadata: Any) -> bool:
    """True if a metadata patch sets only labels and/or annotations, each a map of strings.

    Other metadata changes what Kubernetes does with the object (ownerReferences can make it
    garbage-collected, finalizers can block its deletion), which M3 doesn't model.
    """
    raise NotImplementedError
