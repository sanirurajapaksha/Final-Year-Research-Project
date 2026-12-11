"""The run log: one JSON line per event, so a member can see what happened in a run.

It goes to AGENT_LOGS_DIR/argus_runlog.jsonl, the folder SREGym gives each run next to its own logs.
Model calls are logged with tokens in SREGym's field names: input_tokens (cached input included) and
output_tokens (reasoning included), as OpenRouter reports them.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

FILE_NAME = "argus_runlog.jsonl"


class RunLog:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.file = path.open("a", encoding="utf-8")
        self.calls_logged: dict[str, int] = {}  # per module: how many of its client's calls are logged
        self.input_tokens = 0
        self.output_tokens = 0

    def write(self, event: str, **fields) -> None:
        """Append one event. Values that aren't JSON (times, enums) are written as text."""
        record = {"time": datetime.now(UTC).isoformat(), "event": event}
        record.update(fields)
        self.file.write(json.dumps(record, default=str) + "\n")
        self.file.flush()

    def model_calls(self, client, module: str) -> None:
        """Log the calls `client` made since the last time, with their tokens.

        M2's OpenRouter client keeps its calls in a `calls` list. A client without one (M2's
        rules-only stand-in) made no calls.
        """
        calls = getattr(client, "calls", [])
        already = self.calls_logged.get(module, 0)
        for call in calls[already:]:
            usage = call.get("usage", {})
            input_tokens = int(usage.get("prompt_tokens") or 0)
            output_tokens = int(usage.get("completion_tokens") or 0)
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.write(
                "llm_call",
                module=module,
                task=call.get("task"),
                model=call.get("model"),
                status=call.get("status"),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
            )
        self.calls_logged[module] = len(calls)

    def totals(self) -> dict:
        """The run's model calls and tokens so far."""
        return {
            "llm_calls": sum(self.calls_logged.values()),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
        }

    def close(self) -> None:
        self.file.close()


def open_runlog() -> RunLog:
    """The run log in SREGym's folder for this run, or in logs/argus when run by hand."""
    folder = os.environ.get("AGENT_LOGS_DIR", "logs/argus")
    return RunLog(Path(folder) / FILE_NAME)
