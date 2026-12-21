"""BATCH: run a list of SREGym problems with one version of M2, and record exactly what was run.

    python -m argus.diagnosis.eval.batch --name <name> --sregym <SREGym folder> --problems <id>... \
        [--stages mitigation] [--model openrouter/...] [--attempts N] [--noise] \
        [--switch ARGUS_M2_SWEEP=on ...] [--held-out] [--dry-run]

It makes experiments/<date>_m2_<name>/ with a manifest.json: both commits, the exact command per problem,
M2's switches and the SREGym results folder each problem produced; score.py reads it. The manifest is
rewritten after every problem, so a batch that stops halfway still records what ran.

Guards:
- held-out problems run only with --held-out, and then every problem must be held out: a batch never
  mixes the splits, so the held-out set can't be spent by accident.
- a problem the split doesn't name is refused: its split is unknown.
- only ARGUS_ switches are set or recorded. Names that look like a key or secret are refused, and no
  value is read from any file.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from argus.diagnosis.eval.score import REPO, SPLIT_FILE, load_split

AGENTS_YAML = REPO / "src" / "argus" / "integrations" / "sregym" / "agents.yaml"
SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
# Switches recorded from the environment the batch inherits, besides the ones passed with --switch.
RECORDED = re.compile(r"^ARGUS_(M[1-4](_[A-Z_]+)?|APPLY_FIXES)$")

Runner = Callable[[list[str], Path, dict[str, str]], int]


class BatchError(ValueError):
    """A batch that must not start: the reason says which problem or switch."""


def check_problems(problems: list[str], split: dict[str, str], held_out: bool) -> None:
    """Refuse a batch that would spend held-out problems by accident, or mix the splits."""
    if not problems:
        raise BatchError("no problems given")
    unknown = [p for p in problems if p not in split]
    if unknown:
        raise BatchError(f"not in the split, so its split is unknown: {', '.join(unknown)}")
    wrong = [p for p in problems if (split[p] == "held_out") != held_out]
    if wrong and held_out:
        raise BatchError(f"--held-out given, but these are dev problems: {', '.join(wrong)}")
    if wrong:
        raise BatchError(f"held-out problems need --held-out (and a batch of their own): {', '.join(wrong)}")
    if len(set(problems)) != len(problems):
        raise BatchError("a problem is listed twice")


def parse_switches(pairs: list[str]) -> dict[str, str]:
    """NAME=VALUE pairs for ARGUS_ switches only; anything that looks like a secret is refused."""
    switches = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name.startswith("ARGUS_"):
            raise BatchError(f"a switch is ARGUS_NAME=value: {pair!r}")
        if SECRET.search(name):
            raise BatchError(
                f"{name} looks like a secret: set it in the environment, never on a command line"
            )
        switches[name] = value
    return switches


def command(problem: str, args: argparse.Namespace) -> list[str]:
    """SREGym's command for one problem, as docs/sregym/run-argus.md gives it."""
    cmd = ["uv", "run", "main.py", "--agent", "argus", "--problem", problem, "--internet-access", "open"]
    if args.stages:
        cmd += ["--stages", *args.stages]
    if args.model:
        cmd += ["--model", args.model]
    if args.judge_model:
        cmd += ["--judge-model", args.judge_model]
    if args.attempts != 1:
        cmd += ["--n-attempts", str(args.attempts)]
    if args.noise:
        cmd.append("--noise")
    return cmd


def run_batch(args: argparse.Namespace, runner: Runner | None = None, environ: dict | None = None) -> Path:
    """Run each problem in turn and keep the manifest up to date. Returns the experiment folder."""
    environ = dict(os.environ if environ is None else environ)
    check_problems(args.problems, load_split(args.split), args.held_out)
    switches = parse_switches(args.switch)
    folder = (
        REPO / "experiments" / f"{datetime.now(UTC):%Y-%m-%d}_m2_{args.name}"
        if args.out is None
        else args.out
    )
    manifest_path = folder / "manifest.json"
    if manifest_path.exists():
        raise BatchError(
            f"{manifest_path} exists: a batch's record is never overwritten, pick another --name"
        )
    sregym = Path(args.sregym)
    env = {**environ, **switches}
    env.setdefault("SREGYM_AGENT_REGISTRY", str(AGENTS_YAML))
    env.setdefault("ARGUS_PYTHON", sys.executable)
    status = _git(REPO, "status", "--porcelain", "--untracked-files=no")  # None: git couldn't tell
    manifest = {
        "name": args.name,
        "split": "held_out" if args.held_out else "dev",
        "argus_commit": _git(REPO, "rev-parse", "HEAD"),
        "argus_uncommitted_changes": None if status is None else bool(status),
        "sregym_commit": _git(sregym, "rev-parse", "HEAD"),
        "switches": {
            k: v
            for k, v in sorted(env.items())
            if (k in switches or RECORDED.match(k)) and not SECRET.search(k)
        },
        "problems": list(args.problems),
        "runs": [],
    }
    if args.dry_run:
        for problem in args.problems:
            print(" ".join(command(problem, args)))
        print(json.dumps({k: v for k, v in manifest.items() if k != "runs"}, indent=2))
        return folder
    folder.mkdir(parents=True, exist_ok=True)
    notes = folder / "NOTES.md"
    if not notes.exists():
        notes.write_text(NOTES.format(name=args.name), encoding="utf-8")
    runner = runner or _run
    for problem in args.problems:
        before = _result_dirs(sregym)
        started = datetime.now(UTC).isoformat()
        code = runner(command(problem, args), sregym, env)
        made = sorted(_result_dirs(sregym) - before)
        manifest["runs"].append(
            {
                "problem": problem,
                "command": command(problem, args),
                "started": started,
                "ended": datetime.now(UTC).isoformat(),
                "exit_code": code,
                "results_dir": str(made[-1]) if len(made) == 1 else None,
                "results_dirs_seen": [str(d) for d in made],  # not exactly one: check by hand
            }
        )
        _save(manifest_path, manifest)
    _save(manifest_path, manifest)
    return folder


NOTES = """# M2 batch: {name}

**What:** fill in what this batch tests and why.

**Data:** the problems and switches are in `manifest.json`.

**Score it:** `python -m argus.diagnosis.eval.score <this folder> --out <this folder>/results`

## Observations
"""


def _result_dirs(sregym: Path) -> set[Path]:
    """SREGym makes one folder under results/ per run of main.py."""
    root = sregym / "results"
    return {p.resolve() for p in root.iterdir() if p.is_dir()} if root.is_dir() else set()


def _run(cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
    return subprocess.call(cmd, cwd=cwd, env=env)


def _git(folder: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return done.stdout.strip()


def _save(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--name", required=True, help="the experiment's name: experiments/<date>_m2_<name>/")
    p.add_argument("--sregym", required=True, type=Path, help="the SREGym folder (where main.py is)")
    p.add_argument("--problems", nargs="+", default=[], help="SREGym problem ids, run in this order")
    p.add_argument("--stages", nargs="+", help="SREGym stages, e.g. mitigation (default: all)")
    p.add_argument("--model", help="openrouter/<vendor>/<model> for Argus and, by default, the judge")
    p.add_argument("--judge-model", help="the judge's model, if not --model")
    p.add_argument("--attempts", type=int, default=1, help="attempts per problem (default 1)")
    p.add_argument("--noise", action="store_true", help="SREGym's passing noise (needs Chaos Mesh)")
    p.add_argument("--switch", action="append", default=[], help="ARGUS_NAME=value for this batch")
    p.add_argument("--held-out", action="store_true", help="run held-out problems: the final runs only")
    p.add_argument("--split", type=Path, default=SPLIT_FILE, help="the held-out split's split.json")
    p.add_argument("--out", type=Path, help="the experiment folder (default experiments/<date>_m2_<name>)")
    p.add_argument("--dry-run", action="store_true", help="print the commands and the record, run nothing")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.name):
        print("--name: lower-case letters, digits, - and _ only", file=sys.stderr)
        return 2
    try:
        folder = run_batch(args)
    except BatchError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    if not args.dry_run:
        print(f"done; record: {folder / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
