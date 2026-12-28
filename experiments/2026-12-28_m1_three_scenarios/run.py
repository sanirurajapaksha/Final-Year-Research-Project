"""M1 on three labelled scenarios: no filter, Stage 1 alone, and Stage 1 + Stage 2.

Run from the repository root:  python experiments/2026-12-28_m1_three_scenarios/run.py
Writes results/ next to this file. Don't overwrite an earlier run: copy this script to a new
dated folder instead.
"""

import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path

import pydantic

from argus.context.ingest import parse_records
from argus.context.metrics import StageCounts, stage_counts
from argus.context.service import STRATEGIES, build_report
from argus.contracts import TelemetryBatch
from argus.orchestration.service import compress

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIXTURES = ROOT / "data" / "fixtures" / "m1"
SCENARIOS = ("scenario_01", "scenario_04", "scenario_05")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def ratios(counts: StageCounts) -> dict:
    return {
        "kept_signals": counts.kept,
        "kept_evidence": counts.kept_evidence,
        "kept_noise": counts.kept_noise,
        "nrr": round(counts.nrr, 3),
        "labelled_nrr": round(counts.labelled_nrr, 3),
        "false_prune_rate": round(counts.false_prune_rate, 3),
    }


def run_scenario(name: str) -> tuple[dict, dict[str, StageCounts]]:
    folder = FIXTURES / name
    batch = TelemetryBatch.model_validate_json((folder / "telemetry.json").read_text(encoding="utf-8"))
    truth = json.loads((folder / "ground_truth.json").read_text(encoding="utf-8"))
    # All evidence counts, including what Stage 1's thresholds can't flag: M1 loses that too.
    below = truth.get("evidence_below_stage1", {}).get("signals", [])
    evidence = truth["stage1_expected"]["relevant"] + below
    fault_service = truth["fault"]["service"]

    parsed = parse_records(batch.records)
    raw = len(parsed.metrics) + len(parsed.logs) + len(parsed.k8s)
    compressed = compress(batch)

    counts = {"no_filter": StageCounts(raw, raw, len(evidence), len(evidence))}
    strategies = {"no_filter": ratios(counts["no_filter"])}
    for strategy in STRATEGIES:
        report = build_report(compressed, strategy=strategy)
        context = report.context
        counts[strategy] = stage_counts(raw, context.kept_signals, evidence)
        strategies[strategy] = ratios(counts[strategy]) | {
            "fault_service_in_context": fault_service in context.services,
            "context_services": context.services,
        }

    # SREGym's live collector reads traces and error logs only, so check what M1 says without the rest.
    error_levels = {"ERROR", "CRITICAL", "FATAL"}
    live = [r for r in batch.records if r["kind"] == "span" or r.get("severity") in error_levels]
    live_context = build_report(compress(batch.model_copy(update={"records": live}))).context

    return {
        "provenance": truth["provenance"],
        "fault_service": fault_service,
        "spans": len(parsed.spans),
        "stage1_input_signals": raw,
        "labelled_evidence": len(evidence),
        "evidence_below_stage1": len(below),
        "labelled_noise": raw - len(evidence),
        "strategies": strategies,
        "failing_path": {
            "failing_services": context.failing_services,
            "entry_point": context.entry_point,
            "dependencies": context.dependencies,
            "pruned": [
                {"service": item.signal.service, "name": item.signal.name, "reason": item.reason}
                for item in report.pruned
            ],
            "notes": context.notes,
        },
        "traces_and_error_logs_only": {
            "kept_signals": len(live_context.kept_signals),
            "fault_service_in_context": fault_service in live_context.services,
            "context_services": live_context.services,
        },
    }, counts


def main() -> None:
    results = {name: run_scenario(name) for name in SCENARIOS}
    # Totals add the signals of all scenarios up, so a scenario with more signals weighs more.
    pooled = {}
    for strategy in ("no_filter", *STRATEGIES):
        parts = [counts[strategy] for _, counts in results.values()]
        pooled[strategy] = ratios(
            StageCounts(
                raw=sum(c.raw for c in parts),
                kept=sum(c.kept for c in parts),
                evidence=sum(c.evidence for c in parts),
                kept_evidence=sum(c.kept_evidence for c in parts),
            )
        )
    summary = {
        "n_scenarios": len(SCENARIOS),
        "scenarios": {name: scenario for name, (scenario, _) in results.items()},
        "all_scenarios": pooled,
    }
    files = ("telemetry.json", "ground_truth.json")
    inputs = [FIXTURES / name / file for name in SCENARIOS for file in files]
    this = HERE.relative_to(ROOT).as_posix()
    config = {
        "command": f"python {this}/run.py",
        "commit": git("rev-parse", "HEAD"),
        "uncommitted_changes_outside_this_folder": bool(
            git("status", "--porcelain", "--", ".", f":(exclude){this}")
        ),
        "python": sys.version.split()[0],
        "pydantic": pydantic.VERSION,
        "platform": platform.platform(),
        # Line endings are normalised, so the hashes match on Windows and Linux.
        "input_sha256": {
            path.relative_to(ROOT).as_posix(): hashlib.sha256(
                path.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
            for path in inputs
        },
        "model": "None; M1 makes no model calls.",
    }

    out = HERE / "results"
    out.mkdir(exist_ok=True)
    for path, data in ((out / "summary.json", summary), (HERE / "config.json", config)):
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
