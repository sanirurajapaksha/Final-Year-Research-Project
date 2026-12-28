"""Run M4 alone on hand-written sample records: no cluster, no API calls, no cost.

    python -m argus.orchestration.sample_run

M3's verdicts and the model are fakes, and the prices are made up. This shows that M4's steps work.
It says nothing about whether moving to a stronger model helps.
"""

import json
from pathlib import Path
from unittest.mock import patch

from argus.contracts import ExecutionResult, ProposedAction, SafetyVerdict, TelemetryBatch
from argus.diagnosis.loop.llm_fixer import FixAnswer
from argus.diagnosis.ports.base import LLMUnavailable
from argus.orchestration import spend
from argus.orchestration.execution import handle_action
from argus.orchestration.service import compress

SAMPLE = Path(__file__).resolve().parents[3] / "data" / "fixtures" / "m4" / "sample_run.json"
PRICES = {"sample/cheap": 0.001, "sample/strong": 0.004}  # made-up credits per call
CAP = 0.005


def fake_model(prompt, schema, model, *args, **kwargs):
    """Stands in for the model service: always answers "no fix", at the model's made-up price."""
    reply = {"template": "none", "target": "", "var": "", "value": "", "cited": [], "rationale": "sample"}
    return json.dumps(reply), {"prompt_tokens": 100, "completion_tokens": 20, "cost": PRICES[model]}


def ask_for_fix(llm, rejected):
    llm.structured(
        "fix",
        FixAnswer,
        diagnosis="sample: geo cannot reach mongodb-geo",
        evidence=[],
        templates=[],
        rejected=rejected,
        namespace="hotel-reservation",
    )


def run(path: Path = SAMPLE) -> dict:
    sample = json.loads(path.read_text(encoding="utf-8"))

    # 1. Pack the telemetry for M1.
    batch = TelemetryBatch.model_validate(sample["telemetry"])
    packed = compress(batch)

    # 2. Reads run; a write runs only when M3 (here: the sample verdicts) approves it.
    verdicts = {v["command"]: SafetyVerdict.model_validate(v) for v in sample["verdicts"]}
    ran, blocked = [], []

    def executor(action):
        ran.append(action.command)
        return ExecutionResult(command=action.command, executed=False, output="sample: not run")

    for data in sample["actions"]:
        action = ProposedAction.model_validate(data)
        handled = handle_action(action, gate=lambda a: verdicts[a.command], executor=executor)
        if handled.verdict is not None and handled.execution is None:
            blocked.append(handled.verdict)

    # 3. Cheap model, then the stronger one after the block, then the run cap stops the calls.
    llm = spend.RoutingLLM("sample/cheap", "sample-run", run_cap=CAP, strong_model="sample/strong")
    with patch.object(spend, "complete_json", fake_model):
        ask_for_fix(llm, [])
        moved = llm.escalate(blocked)
        ask_for_fix(llm, [f"{v.command}: blocked by M3 ({v.reason})" for v in blocked])
        try:
            ask_for_fix(llm, [])
            stop = ""
        except LLMUnavailable as error:
            stop = str(error)

    return {
        "records": len(batch.records),
        "json_bytes": packed.original_size,
        "tsv_bytes": packed.compressed_size,
        "ran": ran,
        "blocked": [v.command for v in blocked],
        "moved_up_after": moved,
        "calls": [(c["model"], c["record"]["cost"]) for c in llm.calls],
        "spent": float(llm.spent),
        "stop": stop,
    }


def main() -> None:
    result = run()
    print("SAMPLE RUN (fake model, fake M3 verdicts, made-up prices)")
    print(f"1. telemetry: {result['records']} records, {result['json_bytes']} bytes as JSON,")
    print(f"   {result['tsv_bytes']} bytes as TSV")
    print("2. ran:     " + "\n            ".join(result["ran"]))
    print("   blocked: " + "\n            ".join(result["blocked"]))
    print(f"3. moved to the stronger model after: {result['moved_up_after']}")
    for number, (model, cost) in enumerate(result["calls"], 1):
        print(f"   call {number}: {model}, {cost} credits")
    print(f"   spent {result['spent']} of {CAP}. Next call: {result['stop']}")


if __name__ == "__main__":
    main()
