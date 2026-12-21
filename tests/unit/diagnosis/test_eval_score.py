import csv
import json

import pytest

from argus.diagnosis.core.config import preset
from argus.diagnosis.core.models import Candidate, DiagContext
from argus.diagnosis.eval.score import NO_LOG, load, main, summarize, variant, write
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.trajectory import LIVE_FILE, run_logged
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor

# Example B, as in test_trajectory: the fault is in cart, but frontend looks guilty first.
CTX = DiagContext(
    namespace="demo", candidates=[Candidate(service="frontend", weight=1.5), Candidate(service="cart")]
)
REFUTE_ALL = {"H1": "strong-refute", "H2": "strong-refute", "H3": "strong-refute"}

SPLIT = {"dev_a": "dev", "dev_b": "dev", "held_a": "held_out"}
ANSWER = "THE-EXPECTED-ROOT-CAUSE"  # what the judge's reasoning quotes: must never come out
DIMS = "{'D1': {'name': 'Localization', 'score': 1.0}, 'D2': {'name': 'Characterization', 'score': 0.5}}"


def _example_b(name: str) -> Controller:
    """greedy keeps its refuted first guess; ach_rca lets go of it and lands on cart."""
    cart = {**REFUTE_ALL, "H4": "strong-support", "H5": "strong-refute", "H6": "strong-refute"}
    llm = FakeLLM({"score": [{"verdicts": REFUTE_ALL}, {"verdicts": cart}]})
    reads = FakeReadExecutor(
        {
            "kubectl get deployment frontend -n demo -o json": "env looks fine",
            "kubectl get deployment cart -n demo -o json": "env: REDIS_ADDR missing",
        }
    )
    return Controller(preset(name, namespace="demo"), llm, reads)


def row(problem, attempt=1, diagnosis="True", **more):
    return {
        "problem_id": problem,
        "attempt": attempt,
        "run_status": "complete",
        "Diagnosis.success": diagnosis,
        "Diagnosis.composite_score": "0.8" if diagnosis == "True" else "0.3",
        "Diagnosis.dimensions": DIMS,
        "Diagnosis.reasoning": f"Expected: {ANSWER}",
        "Diagnosis.checklist": f"[{{'evidence': '{ANSWER}'}}]",
        "Mitigation.success": "True",
        **more,
    }


def results(root, problem, rows, agent="argus", run="1221_1000"):
    """SREGym's layout: results/<run>/<agent>/<problem>/<problem>_<agent>_results.csv and run_<n>/."""
    folder = root / run / agent / problem
    folder.mkdir(parents=True, exist_ok=True)
    fields = sorted({k for r in rows for k in r})
    with (folder / f"{problem}_{agent}_results.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return folder


def step_log(folder, attempt, *versions):
    """A real M2 step log for that attempt: one diagnose() call per version given, in order."""
    path = folder / f"run_{attempt}" / LIVE_FILE
    for i, name in enumerate(versions):
        run_logged(_example_b(name), CTX, f"{name}-{i}", path)
    return path


def test_each_attempt_joins_sregyms_verdict_to_m2s_own_step_log(tmp_path):
    greedy = results(tmp_path, "dev_a", [row("dev_a", diagnosis="False")])
    step_log(greedy, 1, "greedy")
    full = results(tmp_path, "dev_b", [row("dev_b")])
    step_log(full, 1, "ach_rca")
    a, b = load([tmp_path], SPLIT)
    assert (a.problem, a.variant, a.diagnosis, a.score) == ("dev_a", "greedy · rules", False, 0.3)
    assert (a.kept_first_leader, a.refuted, a.revised, a.diagnoses) == (True, 1, 0, 1)
    assert (b.problem, b.variant, b.diagnosis, b.score) == ("dev_b", "ach_rca · rules", True, 0.8)
    assert (b.kept_first_leader, b.refuted, b.revised, b.leader_changes) == (False, 1, 1, 2)
    assert b.dims == {"D1": 1.0, "D2": 0.5} and b.mitigation is True and b.reads == 2
    assert a.second_cause is False and b.second_cause is False


def test_anchoring_counts_a_wrong_answer_that_was_the_first_favourite(tmp_path):
    step_log(results(tmp_path, "dev_a", [row("dev_a", diagnosis="False")]), 1, "greedy")
    step_log(results(tmp_path, "dev_b", [row("dev_b", diagnosis="True")]), 1, "greedy")
    v = summarize(load([tmp_path], SPLIT))["dev"]["versions"]["greedy · rules"]
    assert (v["kept_first"]["passes"], v["kept_first"]["n"]) == (2, 2)
    assert (v["locked_in"]["passes"], v["locked_in"]["n"]) == (1, 2)  # only the failed one is anchoring
    assert (v["revised_after_refute"]["passes"], v["revised_after_refute"]["n"]) == (0, 2)
    assert v["diagnosis"]["rate"] == 0.5 and v["diagnosis"]["ci"] is not None


def test_the_judges_reasoning_and_checklist_never_leave_the_csv(tmp_path):
    step_log(results(tmp_path, "held_a", [row("held_a")]), 1, "ach_rca")
    attempts = load([tmp_path], SPLIT)
    write(tmp_path / "out", attempts, summarize(attempts))
    for name in ("report.md", "attempts.csv", "summary.json"):
        assert ANSWER not in (tmp_path / "out" / name).read_text(encoding="utf-8")
    assert ANSWER not in repr(attempts)


def test_dev_and_held_out_are_reported_apart_and_an_unknown_problem_on_its_own(tmp_path):
    results(tmp_path, "dev_a", [row("dev_a")])
    results(tmp_path, "held_a", [row("held_a", diagnosis="False")])
    results(tmp_path, "new_one", [row("new_one")])
    summary = summarize(load([tmp_path], SPLIT))
    assert list(summary) == ["dev", "held_out", "unlisted"]
    assert summary["dev"]["versions"][NO_LOG]["diagnosis"]["rate"] == 1.0
    assert summary["held_out"]["versions"][NO_LOG]["diagnosis"]["rate"] == 0.0
    no_log = summary["held_out"]["versions"][NO_LOG]
    assert no_log["kept_first"]["n"] == no_log["locked_in"]["n"] == 0  # no step log: anchoring unknown
    write(tmp_path / "out", load([tmp_path], SPLIT), summary)
    text = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    dev, held, unlisted = (text.index(t) for t in ("## Dev", "## Held-out", "## Problems not in"))
    assert dev < held < unlisted


def test_an_attempt_sregym_could_not_finish_is_not_counted_as_m2s_failure(tmp_path):
    rows = [
        row("dev_a", 1),
        row("dev_a", 2, diagnosis="False", run_status="incomplete"),
        row("dev_a", 3, diagnosis="", deploy_failed="True", **{"Mitigation.success": ""}),
        row("dev_a", 4, run_status="", deploy_failed="True", **{"Mitigation.success": "False"}),
    ]
    results(tmp_path, "dev_a", rows)
    attempts = load([tmp_path], SPLIT)
    assert [a.status for a in attempts] == ["complete", "incomplete", "deploy failed", "deploy failed"]
    assert [a.diagnosis for a in attempts] == [True, None, None, None]
    assert [a.mitigation for a in attempts] == [True, None, None, None]
    assert [a.score for a in attempts] == [0.8, None, None, None]  # an ungraded attempt has no score
    v = summarize(attempts)["dev"]["versions"][NO_LOG]
    assert (v["attempts"], v["complete"], v["diagnosis"]["n"], v["mitigation"]["n"]) == (4, 1, 1, 1)


def test_a_mitigation_only_run_counts_the_fix_and_grades_no_diagnosis(tmp_path):
    only_fix = row("dev_a", diagnosis="")
    del only_fix["Diagnosis.composite_score"], only_fix["Diagnosis.dimensions"]
    results(tmp_path, "dev_a", [only_fix])
    (a,) = load([tmp_path], SPLIT)
    assert (a.diagnosis, a.score, a.dims, a.mitigation) == (None, None, {}, True)
    v = summarize([a])["dev"]["versions"][NO_LOG]
    assert v["diagnosis"]["rate"] is None and v["mitigation"]["rate"] == 1.0 and v["both"]["n"] == 0


def test_an_older_row_without_a_composite_score_uses_accuracy(tmp_path):
    old = row("dev_a")
    del old["Diagnosis.composite_score"]
    results(tmp_path, "dev_a", [{**old, "Diagnosis.accuracy": "66.67", "Diagnosis.dimensions": "not a dict"}])
    (a,) = load([tmp_path], SPLIT)
    assert a.score == pytest.approx(0.6667) and a.dims == {}


def test_only_the_agents_own_rows_count_once_each(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a")])
    (folder.parent.parent / "argus_ALL_results.csv").write_text(
        (folder / "dev_a_argus_results.csv").read_text()
    )
    results(tmp_path, "dev_a", [row("dev_a")], agent="stratus")
    assert len(load([tmp_path, tmp_path / "1221_1000"], SPLIT)) == 1
    assert [a.problem for a in load([tmp_path], SPLIT, agent="stratus")] == ["dev_a"]


def test_a_batch_folder_points_at_the_results_sregym_kept(tmp_path):
    sregym = tmp_path / "sregym" / "results"
    results(sregym, "dev_a", [row("dev_a")])
    batch = tmp_path / "experiment"
    batch.mkdir()
    runs = [
        {"problem": "dev_a", "results_dir": str(sregym / "1221_1000")},
        {"problem": "x", "results_dir": None},
    ]
    (batch / "manifest.json").write_text(json.dumps({"runs": runs}))
    assert [a.problem for a in load([batch], SPLIT)] == ["dev_a"]


def test_the_first_diagnose_call_is_the_answer_and_later_ones_only_counted(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a")])
    path = step_log(folder, 1, "greedy", "ach_rca")
    with path.open("a", encoding="utf-8") as f:  # a call cut off before its finish line: not a diagnosis
        f.write(json.dumps({"run": "cut", "event": "start", "config": {"preset": "A2"}}) + "\n\n")
    (a,) = load([tmp_path], SPLIT)
    assert (a.variant, a.kept_first_leader, a.diagnoses) == ("greedy · rules", True, 2)


def test_a_version_names_its_preset_switches_and_model():
    start = {
        "model": "openrouter/x/y",
        "config": {"preset": "A3", "sweep": True, "two_causes": True, "eig": 1},
    }
    assert variant(start) == "A3 +sweep +two-causes · openrouter/x/y"
    assert variant({}) == "default · rules"


def test_llm_tokens_and_time_come_from_the_finish_line(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a")])
    start = {"run": "r", "event": "start", "model": "m", "config": {"preset": "ach_rca"}}
    finish = {"run": "r", "event": "finish", "reads": 3, "elapsed_ms": 1234.0, "second_cause": "H2"}
    finish["usage"] = {"calls": 4, "prompt_tokens": 100, "completion_tokens": 20}
    (folder / "run_1").mkdir()
    (folder / "run_1" / LIVE_FILE).write_text("\n".join(json.dumps(e) for e in (start, finish)))
    (a,) = load([tmp_path], SPLIT)
    assert (a.tokens, a.elapsed_s, a.reads, a.second_cause, a.model) == (120, 1.2, 3, True, "m")
    v = summarize([a])["dev"]["versions"]["ach_rca · m"]
    assert (v["tokens"], v["elapsed_s"], v["two_causes"]) == (120, 1.2, 1)


def test_two_versions_are_compared_only_on_the_problems_both_had_graded(tmp_path):
    for problem, greedy, full in (
        ("dev_a", "False", "True"),
        ("dev_b", "False", "True"),
        ("dev_d", "True", "True"),
    ):
        step_log(results(tmp_path, problem, [row(problem, diagnosis=greedy)], run="g"), 1, "greedy")
        step_log(results(tmp_path, problem, [row(problem, diagnosis=full)], run="f"), 1, "ach_rca")
    step_log(results(tmp_path, "dev_c", [row("dev_c")], run="f"), 1, "ach_rca")  # only one version ran it
    (c,) = summarize(load([tmp_path], {**SPLIT, "dev_c": "dev", "dev_d": "dev"}))["dev"]["comparisons"]
    assert (c["a"], c["b"], c["problems"], c["only_a"], c["only_b"]) == (
        "ach_rca · rules",
        "greedy · rules",
        3,
        2,
        0,  # dev_d passed under both: it splits nothing
    )
    assert c["p"] == 0.5 and c["score_diff"] == pytest.approx(-1 / 3) and c["score_diff_ci"] is not None


def test_a_problem_passes_for_a_version_only_when_most_of_its_attempts_did(tmp_path):
    rows = [row("dev_a", 1), row("dev_a", 2, diagnosis="False")]  # one of two: not a pass
    for attempt in (1, 2):
        step_log(results(tmp_path, "dev_a", rows, run="g"), attempt, "greedy")
    step_log(results(tmp_path, "dev_a", [row("dev_a")], run="f"), 1, "ach_rca")
    (c,) = summarize(load([tmp_path], SPLIT))["dev"]["comparisons"]
    assert (c["only_a"], c["only_b"]) == (1, 0)  # A is ach_rca: it passed where greedy split 1-1


def test_no_shared_problem_means_no_comparison(tmp_path):
    step_log(results(tmp_path, "dev_a", [row("dev_a")], run="g"), 1, "greedy")
    step_log(results(tmp_path, "dev_b", [row("dev_b")], run="f"), 1, "ach_rca")
    attempts = load([tmp_path], SPLIT)
    summary = summarize(attempts)
    assert summary["dev"]["comparisons"] == []
    write(tmp_path / "out", attempts, summary)
    assert "No two versions were graded" in (tmp_path / "out" / "report.md").read_text()


def test_the_command_writes_the_three_files_or_says_it_found_nothing(tmp_path, capsys):
    split = tmp_path / "split.json"
    split.write_text(json.dumps({"dev": ["dev_a"], "held_out": ["held_a"]}))
    assert main([str(tmp_path / "empty"), "--out", str(tmp_path / "o"), "--split", str(split)]) == 1
    assert "no argus attempts" in capsys.readouterr().err
    step_log(results(tmp_path / "r", "dev_a", [row("dev_a")]), 1, "ach_rca")
    assert main([str(tmp_path / "r"), "--out", str(tmp_path / "o"), "--split", str(split)]) == 0
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == ["attempts.csv", "report.md", "summary.json"]
    written = list(csv.DictReader((tmp_path / "o" / "attempts.csv").open(encoding="utf-8")))
    assert written[0]["variant"] == "ach_rca · rules" and json.loads(written[0]["dims"])["D1"] == 1.0


def test_a_rules_only_run_counts_no_tokens(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a")])
    run_logged(Controller(preset("ach_rca", namespace="demo")), CTX, "rules", folder / "run_1" / LIVE_FILE)
    (a,) = load([tmp_path], SPLIT)
    assert a.tokens == 0 and a.model is None


def test_each_attempt_reads_its_own_step_log(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a", 1), row("dev_a", 2)])
    step_log(folder, 1, "greedy")
    step_log(folder, 2, "ach_rca")
    assert [a.variant for a in load([tmp_path], SPLIT)] == ["ach_rca · rules", "greedy · rules"]


def test_time_is_the_median_so_one_slow_run_does_not_hide_the_rest(tmp_path):
    folder = results(tmp_path, "dev_a", [row("dev_a", n) for n in (1, 2, 3)])
    for n, ms in ((1, 1000.0), (2, 2000.0), (3, 30000.0)):
        start = {"run": "r", "event": "start", "config": {"preset": "ach_rca"}}
        finish = {"run": "r", "event": "finish", "elapsed_ms": ms}
        (folder / f"run_{n}").mkdir()
        (folder / f"run_{n}" / LIVE_FILE).write_text("\n".join(json.dumps(e) for e in (start, finish)))
    assert summarize(load([tmp_path], SPLIT))["dev"]["versions"]["ach_rca · rules"]["elapsed_s"] == 2.0
