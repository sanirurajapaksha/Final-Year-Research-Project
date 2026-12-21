"""SCORE: turn SREGym's results and M2's step logs into the numbers for the thesis.

For each attempt it joins one row of SREGym's results CSV (did the judge pass the diagnosis, its score,
did the fix work) with M2's step log for that attempt (which version of M2 ran, what it read, whether
it kept its first favourite). Attempts are grouped by split (dev, held out, not in the split) and by
version of M2, and never mixed across splits. It writes report.md, attempts.csv and summary.json.

    python -m argus.diagnosis.eval.score <results or experiment folder>... --out <folder>

Held-out hygiene: only RESULT_COLUMNS are read from SREGym's CSV. The judge's reasoning and checklist
quote the expected root cause, so they are never read, stored or printed.
"""

import argparse
import ast
import csv
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from itertools import combinations
from pathlib import Path

from argus.diagnosis.eval.stats import bootstrap_mean, mcnemar, wilson
from argus.diagnosis.loop.trajectory import LIVE_FILE

REPO = Path(__file__).resolve().parents[4]
SPLIT_FILE = REPO / "experiments" / "2026-12-14_m2_holdout" / "results" / "split.json"
SPLITS = ("dev", "held_out", "unlisted")  # report order; unlisted: a problem the split doesn't name
TITLES = {"dev": "Dev problems", "held_out": "Held-out problems", "unlisted": "Problems not in the split"}

# The only SREGym columns read. Never Diagnosis.reasoning or Diagnosis.checklist: they hold the answer.
RESULT_COLUMNS = (
    "problem_id",
    "attempt",
    "run_status",
    "deploy_failed",
    "timed_out",
    "Diagnosis.success",
    "Diagnosis.accuracy",
    "Diagnosis.composite_score",
    "Diagnosis.dimensions",
    "Mitigation.success",
)
REFUTES = {"weak-refute", "strong-refute"}
# M2's switches as the step log's start line names them, and the short name a version label uses.
SWITCHES = {
    "sweep": "sweep",
    "sweep_logs": "logs",
    "second_look": "second-look",
    "judge_answer": "judge-answer",
    "balanced_scoring": "balanced",
    "plan_by_eig": "eig",
    "devils_advocate": "devil",
    "explain_all": "explain-all",
    "two_causes": "two-causes",
}
NO_LOG = "no M2 step log"


@dataclass
class Attempt:
    """One SREGym attempt: SREGym's verdicts and, when M2 logged it, how M2 got there."""

    problem: str
    attempt: int
    split: str
    source: str  # the results CSV it came from
    status: str  # complete, incomplete or deploy failed
    diagnosis: bool | None = None  # None: not graded (stage not run, judge gave no verdict, incomplete)
    score: float | None = None  # the judge's composite score, 0 to 1
    dims: dict[str, float] = field(default_factory=dict)  # the judge's score per dimension
    mitigation: bool | None = None
    variant: str = NO_LOG
    model: str | None = None
    reads: int | None = None
    elapsed_s: float | None = None
    tokens: int | None = None
    stop_reason: str | None = None
    kept_first_leader: bool | None = None
    leader_changes: int | None = None
    reads_on_rivals: int | None = None
    refuted: int = 0  # reads that went against the leader of the moment
    revised: int = 0  # of those, the reads after which another guess led
    diagnoses: int = 0  # diagnose() calls in the attempt: the first is the answer, the rest follow M3
    second_cause: bool | None = None


def load(paths: list[Path], split: dict[str, str], agent: str = "argus") -> list[Attempt]:
    """Every attempt by `agent` under the given folders, a manifest's results folders included."""
    attempts, seen = [], set()
    for csv_path in _result_files(paths):
        if csv_path.parent.parent.name != agent or (key := csv_path.resolve()) in seen:
            continue
        seen.add(key)
        with csv_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                kept = {c: row.get(c, "") for c in RESULT_COLUMNS}  # the judge's answer never gets past here
                attempts.append(_attempt(kept, csv_path, split))
    return sorted(attempts, key=lambda a: (SPLITS.index(a.split), a.problem, a.variant, a.attempt))


def _result_files(paths: list[Path]) -> list[Path]:
    """SREGym's results CSVs. load() keeps the per-problem ones: <agent>/<problem>/*_results.csv.

    The <agent>_ALL_results.csv copy sits beside the agent folders, so the agent check skips it.
    """
    found = []
    for path in paths:
        manifest = path / "manifest.json"
        if manifest.is_file():  # a batch run: its results sit in SREGym's folder
            runs = json.loads(manifest.read_text(encoding="utf-8")).get("runs", [])
            found += _result_files([Path(r["results_dir"]) for r in runs if r.get("results_dir")])
        if path.is_dir():
            found += sorted(path.rglob("*_results.csv"))
    return found


def _attempt(row: dict[str, str], csv_path: Path, split: dict[str, str]) -> Attempt:
    problem = row["problem_id"] or csv_path.parent.name
    number = _int(row["attempt"]) or 1
    broken = _bool(row["deploy_failed"]) or row["run_status"] == "incomplete"
    attempt = Attempt(
        problem=problem,
        attempt=number,
        split=split.get(problem, "unlisted"),
        source=str(csv_path),
        status="deploy failed" if _bool(row["deploy_failed"]) else row["run_status"] or "complete",
    )
    if not broken:  # an infrastructure failure is not M2's failure: neither stage counts
        attempt.diagnosis = _bool(row["Diagnosis.success"])
        attempt.mitigation = _bool(row["Mitigation.success"])
    if attempt.diagnosis is not None:
        attempt.score = _score(row)
        attempt.dims = _dims(row["Diagnosis.dimensions"])
    _add_step_log(attempt, csv_path.parent / f"run_{number}" / LIVE_FILE)
    return attempt


def _add_step_log(attempt: Attempt, path: Path) -> None:
    """What M2's first diagnose() call did: that answer is the one SREGym graded."""
    if not path.is_file():
        return
    runs: dict[str, list[dict]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            runs.setdefault(event.get("run", ""), []).append(event)
    complete = [events for events in runs.values() if any(e["event"] == "finish" for e in events)]
    if not complete:
        return
    events = complete[0]
    start = next((e for e in events if e["event"] == "start"), {})
    finish = next(e for e in events if e["event"] == "finish")
    attempt.variant = variant(start)
    attempt.model = start.get("model")
    attempt.reads = finish.get("reads")
    attempt.elapsed_s = round(finish["elapsed_ms"] / 1000, 1) if "elapsed_ms" in finish else None
    usage = finish.get("usage") or {}
    attempt.tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
    attempt.stop_reason = finish.get("stop_reason")
    attempt.kept_first_leader = finish.get("kept_first_leader")
    attempt.leader_changes = finish.get("leader_changes")
    attempt.reads_on_rivals = finish.get("reads_on_rivals")
    attempt.second_cause = finish.get("second_cause") is not None
    refuting = [e for e in events if e["event"] == "update" and e.get("leader_verdict") in REFUTES]
    attempt.refuted = len(refuting)
    attempt.revised = sum(1 for e in refuting if e.get("switched"))
    attempt.diagnoses = len(complete)


def variant(start: dict) -> str:
    """The version of M2 a run was: its preset, the switches it had on and its model (or rules)."""
    config = start.get("config") or {}
    on = "".join(f" +{short}" for name, short in SWITCHES.items() if config.get(name))
    return f"{config.get('preset') or 'default'}{on} · {start.get('model') or 'rules'}"


def summarize(attempts: list[Attempt]) -> dict:
    """Per split, per version: pass rates with 95% intervals, anchoring, cost; and paired comparisons."""
    out: dict = {}
    for split in SPLITS:
        mine = [a for a in attempts if a.split == split]
        if not mine:
            continue
        groups: dict[str, list[Attempt]] = defaultdict(list)
        for a in mine:
            groups[a.variant].append(a)
        out[split] = {
            "versions": {name: _group(group) for name, group in sorted(groups.items())},
            "comparisons": _compare(groups),
        }
    return out


def _group(group: list[Attempt]) -> dict:
    graded = [a for a in group if a.diagnosis is not None]
    fixed = [a for a in group if a.mitigation is not None]
    both = [a for a in group if a.diagnosis is not None and a.mitigation is not None]
    logged = [a for a in graded if a.variant != NO_LOG]
    scores = [a.score for a in graded if a.score is not None]
    dims = sorted({d for a in graded for d in a.dims})
    reads = sum(a.reads or 0 for a in group)
    refuted = sum(a.refuted for a in group)
    return {
        "attempts": len(group),
        "problems": len({a.problem for a in group}),
        "complete": sum(1 for a in group if a.status == "complete"),
        "diagnosis": _rate(sum(a.diagnosis for a in graded), len(graded)),
        "score": _mean(scores),
        "dims": {d: _mean([a.dims[d] for a in graded if d in a.dims]) for d in dims},
        "mitigation": _rate(sum(a.mitigation for a in fixed), len(fixed)),
        "both": _rate(sum(a.diagnosis and a.mitigation for a in both), len(both)),
        # Anchoring: the answer was M2's first favourite, and the judge failed it.
        "kept_first": _rate(sum(bool(a.kept_first_leader) for a in logged), len(logged)),
        "locked_in": _rate(sum(bool(a.kept_first_leader) and not a.diagnosis for a in logged), len(logged)),
        "revised_after_refute": _rate(sum(a.revised for a in group), refuted),
        "rival_reads": _rate(sum(a.reads_on_rivals or 0 for a in group), reads),
        "reads": _mean([a.reads for a in group if a.reads is not None]),
        "elapsed_s": _median([a.elapsed_s for a in group if a.elapsed_s is not None]),
        "tokens": _mean([a.tokens for a in group if a.tokens is not None]),
        "two_causes": sum(bool(a.second_cause) for a in group),
    }


def _compare(groups: dict[str, list[Attempt]]) -> list[dict]:
    """Each pair of versions on the problems both had graded: who passed where the other failed."""
    per_problem = {name: _by_problem(group) for name, group in groups.items()}
    rows = []
    for a, b in combinations(sorted(per_problem), 2):
        shared = sorted(per_problem[a].keys() & per_problem[b].keys())
        if not shared:
            continue
        pa, pb = per_problem[a], per_problem[b]
        only_a = sum(1 for p in shared if pa[p]["pass"] and not pb[p]["pass"])
        only_b = sum(1 for p in shared if pb[p]["pass"] and not pa[p]["pass"])
        diffs = [
            pb[p]["score"] - pa[p]["score"] for p in shared if None not in (pa[p]["score"], pb[p]["score"])
        ]
        rows.append(
            {
                "a": a,
                "b": b,
                "problems": len(shared),
                "only_a": only_a,
                "only_b": only_b,
                "p": mcnemar(only_a, only_b),
                "score_diff": _mean(diffs),
                "score_diff_ci": bootstrap_mean(diffs),
            }
        )
    return rows


def _by_problem(group: list[Attempt]) -> dict[str, dict]:
    """Per problem: passed in more than half its graded attempts, and its mean judge score."""
    graded: dict[str, list[Attempt]] = defaultdict(list)
    for a in group:
        if a.diagnosis is not None:
            graded[a.problem].append(a)
    return {
        p: {
            "pass": sum(a.diagnosis for a in runs) * 2 > len(runs),
            "score": _mean([a.score for a in runs if a.score is not None]),
        }
        for p, runs in graded.items()
    }


def report(summary: dict, attempts: list[Attempt]) -> str:
    """The Markdown report: one section per split, never one table across them."""
    lines = [
        "# M2 results",
        "",
        f"{len(attempts)} attempts on {len({a.problem for a in attempts})} problems.",
        "Each split is reported alone: dev and held-out numbers are never pooled.",
        "Attempts SREGym couldn't finish (a failed deploy, an incomplete run) don't count as M2's failures.",
        "",
    ]
    for split, part in summary.items():
        versions = part["versions"]
        dims = sorted({d for v in versions.values() for d in v["dims"]})
        lines += [f"## {TITLES[split]}", "", "### Does M2 get it right", ""]
        head = ["Version", "Problems", "Attempts", "Diagnosis passed (95% CI)", "Judge score", *dims]
        head += ["Fault fixed (95% CI)", "Both"]
        lines += _table_head(head)
        for name, v in versions.items():
            row = [name, v["problems"], v["attempts"], _show_rate(v["diagnosis"]), _num(v["score"])]
            row += [_num(v["dims"].get(d)) for d in dims]
            row += [_show_rate(v["mitigation"]), _show_rate(v["both"], ci=False)]
            lines.append(_table_row(row))
        lines += ["", "### Anchoring and cost", ""]
        lines += _table_head(
            [
                "Version",
                "Kept first favourite",
                "Locked in on a wrong first favourite",
                "Changed lead after a read against it",
                "Reads on rivals",
                "Reads",
                "Time (median s)",
                "LLM tokens",
                "Two causes named",
            ]
        )
        for name, v in versions.items():
            lines.append(
                _table_row(
                    [
                        name,
                        _show_rate(v["kept_first"], ci=False),
                        _show_rate(v["locked_in"], ci=False),
                        _show_rate(v["revised_after_refute"], ci=False),
                        _show_rate(v["rival_reads"], ci=False),
                        _num(v["reads"], 1),
                        _num(v["elapsed_s"], 1),
                        _num(v["tokens"], 0),
                        v["two_causes"],
                    ]
                )
            )
        lines += ["", "### Versions compared on the same problems", ""]
        if not part["comparisons"]:
            lines += ["No two versions were graded on the same problem.", ""]
            continue
        lines += [
            "A problem passes for a version when more than half its graded attempts passed. "
            "p: exact McNemar test on the problems where only one version passed; it is not corrected "
            "for the number of pairs, so read many pairs with care.",
            "",
        ]
        lines += _table_head(
            ["A", "B", "Problems", "Only A passed", "Only B passed", "p", "Score B - A (95% CI)"]
        )
        for c in part["comparisons"]:
            ci = c["score_diff_ci"]
            diff = "n/a" if c["score_diff"] is None else f"{c['score_diff']:+.2f}"
            if ci:
                diff += f" ({ci[0]:+.2f} to {ci[1]:+.2f})"
            lines.append(
                _table_row([c["a"], c["b"], c["problems"], c["only_a"], c["only_b"], f"{c['p']:.3f}", diff])
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write(out: Path, attempts: list[Attempt], summary: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(report(summary, attempts), encoding="utf-8")
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    rows = [asdict(a) | {"dims": json.dumps(a.dims)} for a in attempts]
    with (out / "attempts.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(Attempt.__dataclass_fields__))
        writer.writeheader()
        writer.writerows(rows)


def load_split(path: Path) -> dict[str, str]:
    """problem id -> dev or held_out, from the held-out split's split.json."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {**{p: "dev" for p in data["dev"]}, **{p: "held_out" for p in data["held_out"]}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "paths", nargs="+", type=Path, help="SREGym results folders or batch experiment folders"
    )
    parser.add_argument(
        "--out", required=True, type=Path, help="where report.md, attempts.csv, summary.json go"
    )
    parser.add_argument("--agent", default="argus", help="the agent whose attempts count (default argus)")
    parser.add_argument("--split", type=Path, default=SPLIT_FILE, help="the held-out split's split.json")
    args = parser.parse_args(argv)
    attempts = load(args.paths, load_split(args.split), args.agent)
    if not attempts:
        print(f"no {args.agent} attempts found under {', '.join(map(str, args.paths))}", file=sys.stderr)
        return 1
    summary = summarize(attempts)
    write(args.out, attempts, summary)
    print(f"{len(attempts)} attempts scored; report: {args.out / 'report.md'}")
    return 0


def _rate(passes: int, n: int) -> dict:
    return {"passes": int(passes), "n": n, "rate": passes / n if n else None, "ci": wilson(int(passes), n)}


def _mean(values: list) -> float | None:
    return statistics.fmean(values) if values else None


def _median(values: list) -> float | None:
    return statistics.median(values) if values else None


def _bool(value: str) -> bool | None:
    text = str(value or "").strip().lower()
    return True if text in {"true", "1", "yes"} else False if text in {"false", "0", "no"} else None


def _int(value: str) -> int | None:
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _float(value: str) -> float | None:
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _score(row: dict[str, str]) -> float | None:
    """The judge's composite score, 0 to 1. Older rows have only accuracy, 0 to 100."""
    composite = _float(row["Diagnosis.composite_score"])
    if composite is not None:
        return composite
    accuracy = _float(row["Diagnosis.accuracy"])
    return None if accuracy is None else accuracy / 100


def _dims(text: str) -> dict[str, float]:
    """{dimension id: score} from the dict SREGym wrote into the CSV (a Python literal, not JSON)."""
    try:
        value = ast.literal_eval(text) if text else {}
    except (ValueError, SyntaxError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(k): float(v["score"])
        for k, v in value.items()
        if isinstance(v, dict) and _float(v.get("score")) is not None
    }


def _show_rate(r: dict, ci: bool = True) -> str:
    if not r["n"]:
        return "n/a"
    text = f"{r['passes']}/{r['n']} ({r['rate']:.0%})"
    if ci and r["ci"]:
        text += f" [{r['ci'][0]:.0%}-{r['ci'][1]:.0%}]"
    return text


def _num(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _table_head(cells: list[str]) -> list[str]:
    return [_table_row(cells), _table_row(["---"] * len(cells))]


def _table_row(cells: list) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


if __name__ == "__main__":
    sys.exit(main())
