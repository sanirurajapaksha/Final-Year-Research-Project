"""Send saved prompts to several models and record each reply with its tokens and cost.

The prompts come from runs with ARGUS_M4_PROMPT_DIR set (see spend.py). Every model gets the same
questions, each under its own cost cap. This compares replies and cost only: nothing here runs a
command, so it can't say whether a reply would have solved the problem.

    python -m argus.orchestration.replay prompts.jsonl --model A --model B --cap 0.05 --out out.jsonl
"""

import argparse
import json
import uuid
from pathlib import Path

from dotenv import load_dotenv

from argus.llm.client import LLMError
from argus.orchestration.spend import BudgetStop, RoutingLLM

SENT = ("prompt", "schema", "timeout_s", "max_tokens", "reasoning")


def replay(rows: list[dict], models: list[str], cap: float) -> list[dict]:
    """One result per model and saved prompt. A model that reaches its cap gets no more calls."""
    results = []
    for model in models:
        client = RoutingLLM(model, uuid.uuid4().hex, cap)
        for number, row in enumerate(rows):
            result = {"model": model, "row": number, "task": row["task"], "reply": "", "record": {}}
            try:
                result["reply"], result["record"] = client.complete(**{key: row[key] for key in SENT})
                result["status"] = "ok" if result["reply"] else "empty"
            except BudgetStop as exc:
                result["status"] = str(exc)
            except LLMError as exc:
                result["status"] = f"error: {exc}"
            results.append(result)
    return results


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Replay saved prompts on several models.")
    parser.add_argument("prompts", type=Path)
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--cap", type=float, required=True, help="OpenRouter credits, per model")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    rows = [json.loads(line) for line in args.prompts.read_text(encoding="utf-8").splitlines() if line]
    results = replay(rows, args.model, args.cap)
    args.out.write_text("".join(json.dumps(r) + "\n" for r in results), encoding="utf-8")
    for model in args.model:
        mine = [r for r in results if r["model"] == model]
        answered = sum(r["status"] == "ok" for r in mine)
        cost = sum(r["record"].get("cost") or 0 for r in mine)
        print(f"{model}: {answered} of {len(mine)} answered, {cost:.6f} credits")


if __name__ == "__main__":
    load_dotenv(".env")  # ARGUS_LLM_API_KEY; here so that tests never read it
    main()
