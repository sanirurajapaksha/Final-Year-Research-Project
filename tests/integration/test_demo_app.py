"""The dashboard page, driven by Streamlit's own test runner. Skipped without the 'demo' extra."""

import json
import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "argus" / "demo" / "app.py"
CART_ADDR = "Cart can't reach its cache (CART_ADDR missing)"
OUT_OF_MEMORY = "Cart keeps crashing (out of memory)"
DISK_FULL = "Hotel search fails (MongoDB disk full)"


@pytest.fixture
def page(monkeypatch, tmp_path):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("ARGUS_M3_LLM_LOG", str(tmp_path / "llm.jsonl"))
    app = AppTest.from_file(str(APP)).run(timeout=60)
    app.sidebar.toggle[0].set_value(False)  # no presenting pauses in tests
    return app


def run_sample(app, name: str):
    app.sidebar.selectbox[0].set_value(name)
    app.sidebar.button[0].click().run(timeout=120)
    assert not app.exception
    return app


def test_before_a_run_the_page_asks_for_an_incident(page):
    assert not page.exception
    assert any("Run the incident" in info.value for info in page.info)


def table_with_columns(app, *columns):
    matches = [table.value for table in app.table if set(columns) == set(table.value.columns)]
    assert len(matches) == 1
    return matches[0]


def test_m4_compression_and_routing_controls(page):
    app = run_sample(page, OUT_OF_MEMORY)
    checks = table_with_columns(app, "check", "passed")
    assert checks["passed"].all()
    compression = app.session_state["stages"][1]["details"]
    assert any(compression["tsv"].strip() == code.value.strip() for code in app.code)
    assert any(button.label == "Download orchestration report" for button in app.get("download_button"))
    assignments = table_with_columns(app, "task_id", "model_id", "estimated_cost_units", "quality", "layer")
    assert assignments.iloc[0]["model_id"] == "fake-primary"
    attempts = table_with_columns(app, "task_id", "model_id", "status", "charged_estimated_units", "reason")
    assert list(attempts["status"]) == ["timeout", "success"]

    app.slider[0].set_value(4).run(timeout=60)
    assert not app.exception
    tasks = table_with_columns(app, "task_id", "status", "reason")
    assert tasks.iloc[0]["status"] == "budget_exhausted"

    app.slider[0].set_value(1).run(timeout=60)
    assert not app.exception
    assert any("infeasible" in text.value for text in app.markdown)
    assert app.warning


@pytest.mark.parametrize("sample", [CART_ADDR, OUT_OF_MEMORY, DISK_FULL])
def test_pipeline_uses_descriptive_names_without_module_numbers(page, sample):
    app = run_sample(page, sample)
    visible = [
        element.value
        for kind in ("markdown", "caption", "success", "error", "info", "warning")
        for element in app.get(kind)
    ]
    visible += [element.label for element in app.get("expander")]
    visible += [element.label for element in app.get("download_button")]
    page_text = "\n".join(visible)
    for label in (
        "Prepare Telemetry",
        "Build Context",
        "Diagnose Cause",
        "Verify Safety",
        "Revise Plan",
        "Execute Action",
    ):
        assert label in page_text
    assert re.search(r"\bM[1-4]\b", page_text) is None
    for old_name in ("Context Analysis", "Root Cause Diagnosis", "Safety Verification"):
        assert old_name not in page_text
    context = app.session_state["stages"][2]["details"]["context"]
    assert any(json.loads(item.value) == context for item in app.json)


@pytest.mark.parametrize("model_outcome", ["Success", "Invalid output", "Model error"])
def test_m4_replay_other_primary_outcomes(page, model_outcome):
    app = run_sample(page, OUT_OF_MEMORY)
    app.selectbox[0].set_value(model_outcome).run(timeout=60)
    assert not app.exception
    tasks = table_with_columns(app, "task_id", "status", "reason")
    assert tasks.iloc[0]["status"] == "succeeded"
