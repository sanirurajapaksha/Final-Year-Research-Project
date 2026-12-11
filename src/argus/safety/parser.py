"""Step 1: read the command (no LLM).

Turns one kubectl command into a structured action: what the command changes, and on which object.
Run the pre-filter first: this module assumes a single, plain kubectl command.

Rules that stay:
- An unknown flag is rejected, not ignored: ignoring a flag could change what the command does.
- A namespaced command must give -n: without it, kubectl uses its current context's namespace,
  which M3 can't see, so M3 could check a different object from the one that is changed.
- Anything it can't read raises ParseError, and the command is blocked.
"""

from dataclasses import dataclass, field
from typing import Any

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


class ParseError(ValueError):
    """The command isn't in a form M3 can read, or is malformed."""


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
    raise NotImplementedError


def split_args(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split the tokens after 'kubectl' into positional words (after the subcommand) and flags."""
    raise NotImplementedError


def _reject_unknown_flags(flags: dict[str, str], allowed: set[str]) -> None:
    """Raise ParseError if any flag isn't in `allowed`."""
    raise NotImplementedError


def required_namespace(flags: dict[str, str]) -> str:
    """The -n value. Raises ParseError if it is missing or empty."""
    raise NotImplementedError


def _read_flag(tokens: list[str], i: int) -> tuple[str, str, int]:
    """Read one flag starting at tokens[i]; return (canonical name, value, next index)."""
    raise NotImplementedError


def _canonical(raw_flag: str) -> str:
    """One name per flag: -n and --namespace -> "namespace", -p and --patch -> "patch", and so on."""
    raise NotImplementedError


def resource(positional: list[str]) -> tuple[str, str]:
    """Return (kind as typed, in lower case, name) from 'KIND NAME' or 'KIND/NAME'."""
    raise NotImplementedError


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
