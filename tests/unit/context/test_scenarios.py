"""M1 on the two hard labelled scenarios: a crashed service that sends no traces, and very few traces.

These tests record what M1 does today, weak spots included. If M1 gets better at one of them, the
test should change with it.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from argus.context.filters import Thresholds, extract_anomalies
from argus.context.ingest import parse_records
from argus.context.isolator import OFF_PATH
from argus.context.service import build_report
from argus.contracts import TelemetryBatch
from argus.orchestration.service import compress

FIXTURES = Path(__file__).resolve().parents[3] / "data" / "fixtures" / "m1"
ALL = ("scenario_01", "scenario_04", "scenario_05")


def load(name):
    folder = FIXTURES / name
    batch = TelemetryBatch.model_validate_json((folder / "telemetry.json").read_text(encoding="utf-8"))
    return batch, json.loads((folder / "ground_truth.json").read_text(encoding="utf-8"))


def pairs(items):
    return Counter(map(tuple, items))


def keys(signals):
    return Counter((signal.service, signal.name) for signal in signals)


def input_keys(batch):
    """Every candidate signal in the input, named the way Stage 1 would name it."""
    parsed = parse_records(batch.records)
    found = [(m.service, m.name) for m in parsed.metrics]
    found += [(entry.service, f"log_{entry.severity.lower()}") for entry in parsed.logs]
    limits = Thresholds()
    for entity in parsed.k8s:
        restarted = entity.status not in limits.crash_statuses and entity.restart_count > limits.max_restarts
        found.append((entity.service, "restart_count" if restarted else entity.status))
    return Counter(found)


@pytest.mark.parametrize("name", ALL)
def test_every_label_names_a_signal_in_the_telemetry(name):
    batch, truth = load(name)
    stage1 = truth["stage1_expected"]
    below = truth.get("evidence_below_stage1", {}).get("signals", [])
    labels = pairs(stage1["relevant"]) + pairs(stage1["noise"]) + pairs(below)
    assert labels <= input_keys(batch)


@pytest.mark.parametrize("name", ALL)
def test_stage1_flags_exactly_the_labelled_signals(name):
    batch, truth = load(name)
    stage1 = truth["stage1_expected"]
    flagged = keys(extract_anomalies(parse_records(batch.records)))
    assert flagged == pairs(stage1["relevant"]) + pairs(stage1["noise"])


@pytest.mark.parametrize("name", ALL)
def test_stage2_loses_no_evidence_and_the_fault_reaches_the_context(name):
    batch, truth = load(name)
    report = build_report(compress(batch))
    assert pairs(truth["stage1_expected"]["relevant"]) <= keys(report.context.kept_signals)
    assert truth["fault"]["service"] in report.context.services


def test_a_crashed_service_without_traces_keeps_the_noise_from_outside_the_graph():
    batch, _ = load("scenario_04")
    report = build_report(compress(batch))
    assert "redis-cart" not in report.graph.services
    assert report.graph.unseen_callees == 2
    pruned = {(item.signal.service, item.reason) for item in report.pruned}
    assert pruned == {("recommendation", OFF_PATH), ("ad", OFF_PATH)}
    # The weak spot: M1 can't tell redis-cart from other services that send no traces.
    assert {"metrics-server", "node-exporter"} <= set(report.context.services)


def test_without_a_failed_trace_stage2_prunes_nothing_and_says_so():
    batch, _ = load("scenario_05")
    report = build_report(compress(batch))
    assert report.pruned == []
    assert report.context.kept_signals == report.stage1
    assert (report.context.failing_services, report.context.entry_point) == ([], None)
    assert "No failing spans" in report.context.notes


def test_traces_and_error_logs_alone_never_name_the_crashed_service():
    # What SREGym's live collector reads. redis-cart shows up only in metrics and pod status.
    batch, _ = load("scenario_04")
    live = [r for r in batch.records if r["kind"] == "span" or r.get("severity") == "ERROR"]
    context = build_report(compress(batch.model_copy(update={"records": live}))).context
    assert "redis-cart" not in context.services
    assert "cart" in context.failing_services
