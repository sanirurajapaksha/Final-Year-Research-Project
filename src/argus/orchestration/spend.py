"""M4's model client: every call is recorded with what it cost, under a per-run cap (Doc D-19).

RoutingLLM answers M2's LLMClient port, so M2 uses it unchanged. Every task goes to the low-cost
model it is given. With a stronger model set, one thing moves it up: M3 blocks a command, names a
broken rule and gives a counterexample. From then on the `fix` task uses the stronger model. A block
without those (M3 couldn't read the cluster, or timed out) doesn't move up. A block with them can
still rest on a fact M3 didn't know and took the worst value for; that case does move up.

The cap is in OpenRouter credits, as the reply's `usage.cost` is. A call's price is known only after
the call, so the run can pass the cap by at most one call. A reply without a cost stops a capped run,
because the cap can't be kept without it. A failed or timed-out call returns no usage, so anything
the provider billed for it is not counted.

With ARGUS_M4_PROMPT_DIR set, every prompt is also saved there, so replay.py can send the same
questions to other models later. Prompts hold cluster evidence: keep that folder out of git.
"""

import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path

from argus.contracts import GateDecision
from argus.diagnosis.ports.base import LLMUnavailable, T
from argus.diagnosis.ports.openrouter import MAX_TOKENS, TIMEOUT_S, strict_schema
from argus.diagnosis.prompts import PROMPTS
from argus.llm.client import LLMError, complete_json

STOPPED = "stopped: budget"


class BudgetStop(LLMError):
    """The run's cost cap does not allow another model call."""


def token_record(usage: dict) -> dict:
    """OpenRouter's usage in SREGym's field names. input_tokens includes cached input."""
    details = usage.get("prompt_tokens_details") or {}
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": int(details.get("cached_tokens") or 0),
        "cache_creation_input_tokens": int(details.get("cache_write_tokens") or 0),
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


class RoutingLLM:
    """One run's model calls. `run_cap` is in OpenRouter credits; None records without capping."""

    def __init__(
        self, model: str, session_id: str, run_cap: float | None = None, strong_model: str = ""
    ) -> None:
        if not model:
            raise ValueError("model must be set")
        if run_cap is not None and not run_cap > 0:
            raise ValueError("run_cap must be a positive number of credits")
        if strong_model and run_cap is None:
            raise ValueError("a stronger model needs a run_cap")
        self.model = model
        self.strong_model = strong_model
        self.escalated = False
        self.session_id = session_id
        self.run_cap = None if run_cap is None else Decimal(str(run_cap))
        self.spent = Decimal(0)
        self.stopped = ""  # why the run stopped calling the model; empty while it may call
        self.usage = {"calls": 0, "failed": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.calls: list[dict] = []

    def escalate(self, verdicts) -> str:
        """Move `fix` up if a BLOCK names a rule and has a counterexample. Returns that command, or "" if nothing moved."""
        if not self.strong_model or self.escalated:
            return ""
        for v in verdicts:
            if v.decision == GateDecision.BLOCK and v.violated_invariants and v.counterexample:
                self.escalated = True
                return v.command
        return ""

    def complete(
        self,
        prompt: str,
        schema: dict,
        timeout_s: float = TIMEOUT_S,
        max_tokens: int = MAX_TOKENS,
        reasoning: dict | None = None,
        model: str = "",
    ) -> tuple[str, dict]:
        """complete_json under the cap. Returns (text, record of tokens and cost)."""
        if self.stopped:
            raise BudgetStop(self.stopped)
        text, usage = complete_json(
            prompt,
            schema,
            model or self.model,
            timeout_s,
            max_tokens,
            reasoning=reasoning,
            session_id=self.session_id,
        )
        cost = usage.get("cost")
        record = token_record(usage) | {"cost": cost}
        if cost is not None:
            self.spent += Decimal(str(cost))
        if self.run_cap is not None:
            if cost is None:
                self.stopped = f"{STOPPED} (a reply had no cost, so the cap can't be kept)"
            elif self.spent >= self.run_cap:
                self.stopped = f"{STOPPED} ({self.spent} of {self.run_cap} credits spent)"
        return text, record

    def structured(self, task: str, schema: type[T], **variables) -> T:
        """M2's LLMClient port. A budget stop is LLMUnavailable, so M2 goes on with its rules."""
        template = PROMPTS.get(task)
        if template is None:
            raise LLMUnavailable(f"no prompt for task {task!r}")
        if self.stopped:
            raise LLMUnavailable(f"{task}: {self.stopped}")
        request = {
            "prompt": template.render(**variables),
            "schema": strict_schema(schema),
            "timeout_s": template.timeout_s or TIMEOUT_S,
            "max_tokens": template.max_tokens or MAX_TOKENS,
            "reasoning": template.reasoning,
        }
        prompt = request["prompt"]
        self._save_prompt({"session_id": self.session_id, "task": task} | request)
        self.usage["calls"] += 1
        model = self.strong_model if task == "fix" and self.escalated else self.model
        try:
            text, record = self.complete(**request, model=model)
        except LLMError as exc:
            self.usage["failed"] += 1
            self._keep(task, template.version, model, prompt, {}, f"error: {exc}", "error")
            raise LLMUnavailable(f"{task}: {exc}") from exc
        self.usage["prompt_tokens"] += record["input_tokens"]
        self.usage["completion_tokens"] += record["output_tokens"]
        if not text:
            self.usage["failed"] += 1
            self._keep(task, template.version, model, prompt, record, text, "empty")
            raise LLMUnavailable(f"{task}: empty reply, the token budget ran out before the answer")
        try:
            answer = schema.model_validate_json(text)
        except ValueError:
            self.usage["failed"] += 1
            self._keep(task, template.version, model, prompt, record, text, "invalid")
            raise
        self._keep(task, template.version, model, prompt, record, text, "ok")
        return answer

    def _save_prompt(self, row: dict) -> None:
        folder = os.environ.get("ARGUS_M4_PROMPT_DIR")
        if not folder:
            return
        Path(folder).mkdir(parents=True, exist_ok=True)
        with (Path(folder) / "prompts.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def _keep(
        self, task: str, version: str, model: str, prompt: str, record: dict, reply, status: str
    ) -> None:
        """One call, in the shape M2's client keeps it (the run log reads it), plus the cost record."""
        usage = {}
        if record:
            usage = {"prompt_tokens": record["input_tokens"], "completion_tokens": record["output_tokens"]}
        self.calls.append(
            {
                "task": task,
                "prompt_version": version,
                "model": model,
                "session_id": self.session_id,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
                "prompt_chars": len(prompt),
                "status": status,
                "usage": usage,
                "record": record,  # empty when the call failed: no usage came back
                "reply": reply,
            }
        )
