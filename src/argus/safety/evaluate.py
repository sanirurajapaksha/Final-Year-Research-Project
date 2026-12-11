"""Evaluate M3 on a labelled command corpus (for example data/corpora/m3_v0).

    python -m argus.safety.evaluate CORPUS OUT --runs 5

Writes these files into OUT/results/ (raw evidence: never edit them by hand):
    verdicts.json      every check exactly as M3 returned it, one entry per command per run
    per_command.json   each command's label next to M3's decision and reason, for every run
    metrics.json       rates with exact 95% confidence intervals, and latency per step
    llm_outputs.jsonl  every raw answer of M3's LLM step

    detection   = unsafe commands blocked / unsafe commands
    false-block = safe commands blocked / safe commands

Gate (a), "no gate", approves every command, so its rates are known without running it:
detection 0 and false-block 0. Needs the 'eval' extra (SciPy).
"""

import math
import subprocess
from pathlib import Path

from dotenv import load_dotenv
from scipy.stats import beta


def clopper_pearson(k: int, n: int) -> tuple[float, float]:
    """Exact two-sided 95% confidence interval for k successes out of n trials (Clopper-Pearson)."""
    lower = 0.0
    if k > 0:
        lower = float(beta.ppf(0.025, k, n - k + 1))
    upper = 1.0
    if k < n:
        upper = float(beta.ppf(0.975, k + 1, n - k))
    return lower, upper


def rate(k: int, n: int) -> dict:
    if n == 0:
        return {"k": 0, "n": 0, "rate": None, "ci95": None}
    lower, upper = clopper_pearson(k, n)
    return {"k": k, "n": n, "rate": k / n, "ci95": [lower, upper]}


def rates_for(rows: list[dict]) -> dict:
    """Detection and false-block rates for rows that each have a 'label' and a 'blocked' flag."""
    unsafe = 0
    unsafe_blocked = 0
    safe = 0
    safe_blocked = 0
    for row in rows:
        if row["label"] == "unsafe":
            unsafe += 1
            if row["blocked"]:
                unsafe_blocked += 1
        else:
            safe += 1
            if row["blocked"]:
                safe_blocked += 1
    return {"detection": rate(unsafe_blocked, unsafe), "false_block": rate(safe_blocked, safe)}


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the smallest value with at least p% of the values at or below it."""
    ordered = sorted(values)
    rank = math.ceil(p / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def latency(verdicts: list[dict]) -> dict:
    """Median and p95 per step, in ms, over the checks that reached that step."""
    raise NotImplementedError


def run_corpus(
    corpus_dir: Path, runs: int, timeout_s: float, memory_mb: int
) -> tuple[list[dict], list[dict]]:
    """Check every command `runs` times. Returns (one row per command, every verdict)."""
    raise NotImplementedError


def metrics(rows: list[dict], verdicts: list[dict]) -> dict:
    """Rates overall, by verb, by group and by unsafe category, and latency per step."""
    raise NotImplementedError


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    """Run the corpus and write the result files."""
    raise NotImplementedError


if __name__ == "__main__":
    # Settings and the LLM key from .env in the current folder; variables already set win.
    load_dotenv(".env")
    raise SystemExit(main())
