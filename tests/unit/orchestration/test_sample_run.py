"""The sample run keeps M4's rules: only approved writes run, a block moves up, the cap stops."""

import json

from pydantic import TypeAdapter

from argus.contracts.telemetry import TelemetryRecord
from argus.orchestration.sample_run import SAMPLE, run


def test_the_sample_records_fit_the_contract():
    records = json.loads(SAMPLE.read_text(encoding="utf-8"))["telemetry"]["records"]

    TypeAdapter(list[TelemetryRecord]).validate_python(records)


def test_the_sample_run():
    result = run()

    assert [command.split()[1] for command in result["ran"]] == ["get", "rollout"]
    assert [command.split()[1] for command in result["blocked"]] == ["scale"]
    assert [model for model, _ in result["calls"]] == ["sample/cheap", "sample/strong"]
    assert result["spent"] == 0.005
    assert "stopped: budget" in result["stop"]
