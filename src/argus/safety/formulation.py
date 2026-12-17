"""Step 1b: the Formulation Agent (LLM), only for commands the parser can't read.

The LLM describes what the command changes as a small typed object. M3 validates it against the
schema, cross-checks it against the command text, and blocks on any doubt.

LLM output is data: it is validated, never executed. Every raw answer is kept in a JSONL log.
Privacy: the whole command, including any values in it, is sent to the LLM provider and written to
that log. Don't put secrets in commands.
"""

from typing import Literal

from pydantic import BaseModel

from argus.safety.command import parser

LLM_TIMEOUT_S = 20.0


class FormulationError(ValueError):
    """The command can't be formulated safely, so it is blocked."""


class PatchIR(BaseModel):
    """What the LLM says a patch does."""

    kind: Literal["deployment", "other"]
    name: str
    namespace: str
    effect: Literal["set_replicas", "pod_template_change", "metadata_only", "unknown"]
    replicas: int


# The same fields as PatchIR, as the JSON Schema the model must answer in.
SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["deployment", "other"]},
        "name": {"type": "string"},
        "namespace": {"type": "string"},
        "effect": {
            "type": "string",
            "enum": ["set_replicas", "pod_template_change", "metadata_only", "unknown"],
        },
        "replicas": {"type": "integer"},
    },
    "required": ["kind", "name", "namespace", "effect", "replicas"],
    "additionalProperties": False,
}


def handles(command: str) -> bool:
    """True for the commands this step formulates: the ones the parser can't read."""
    raise NotImplementedError


def formulate(command: str, model: str, log_path: str) -> parser.Action:
    """Ask the LLM what the command changes, check the answer, and return it as an Action.

    Raises FormulationError if the answer is missing, malformed or disagrees with the command text.
    """
    raise NotImplementedError


def _log(log_path: str, command: str, model: str, raw: str, usage: dict) -> None:
    """Append one raw LLM answer to the JSONL log. Every raw answer is evidence."""
    raise NotImplementedError
