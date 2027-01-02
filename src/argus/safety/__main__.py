"""Check write commands with M3 from the command line (Linux: the cluster copy needs it).

    python -m argus.safety --snapshot SNAPSHOT.json "kubectl scale deployment geo --replicas=1 -n hr"
    python -m argus.safety --context kind-kind        (no command: type commands one after another)

The cluster state is a snapshot: a JSON file in the shape effects.cluster_copy.read_snapshot
returns (--snapshot), or read now from a live cluster, read only (--context). --save-snapshot FILE
also writes the snapshot it read, with the context's namespace, so the same test can be run again.
The copy's binaries (kube-apiserver and etcd) are in --copy-bin, or in ARGUS_M3_COPY_BIN.
The rules file (rules.py) is --rules, or ARGUS_M3_RULES; every rule in use is printed first.

One command: exit code 0 for APPROVE, 1 for BLOCK (also when a human has to decide). No command: type
one command per line; an empty line or Ctrl-D ends. Exit code 2: no snapshot, a wrong rules file, or
the copy could not start.
The copy's start-up times and every object it could not load are printed first, to stderr.
"""

import argparse
import json
import os
import sys

from dotenv import load_dotenv

from argus.safety.effects.cluster_copy import CopyError, context_namespace, read_snapshot, real_kubectl
from argus.safety.rules import RulesError, describe, load_rules
from argus.safety.verify import DEFAULT_WORK_DIR, Verifier


def main(argv: list[str] | None = None) -> int:
    """Read the arguments, check the command(s) with a Verifier and print each verdict."""
    args = parse_args(argv)
    try:
        rules = load_rules(args.rules)
    except RulesError as error:
        print("the rules file: " + str(error), file=sys.stderr)
        return 2
    try:
        snapshot, namespace = load_snapshot(args)
    except (OSError, ValueError, CopyError) as error:
        print("could not get the snapshot: " + str(error), file=sys.stderr)
        return 2
    if args.namespace:
        namespace = args.namespace

    if not args.copy_bin:
        print("no copy binaries: pass --copy-bin or set ARGUS_M3_COPY_BIN", file=sys.stderr)
        return 2
    print("rules in use:", file=sys.stderr)
    for line in describe(rules, snapshot["objects"]):
        print("  " + line, file=sys.stderr)
    verifier = Verifier(
        snapshot, args.copy_bin, args.work_dir, namespace, args.timeout, args.memory_mb, rules
    )
    try:
        # Start the copy now, so its start-up time and load notes are shown once, before any command.
        try:
            verifier.start()
        except Exception as error:
            print(
                "the cluster copy could not start: " + type(error).__name__ + ": " + str(error),
                file=sys.stderr,
            )
            return 2
        show_setup(verifier)
        if args.command:
            verdict = verifier.check(args.command)
            show(verdict, args)
            if verdict.decision == "APPROVE":
                return 0
            return 1
        while True:
            try:
                command = input("command> ")
            except EOFError:
                break
            if command.strip() == "":
                break
            show(verifier.check(command), args)
        return 0
    finally:
        verifier.stop()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m argus.safety", description="Check kubectl write commands with M3."
    )
    parser.add_argument(
        "command", nargs="?", help="one command, in quotes; leave out to type commands one by one"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", help="the cluster snapshot, a JSON file")
    source.add_argument("--context", help="read the snapshot from this kube context now (read only)")
    parser.add_argument("--save-snapshot", help="with --context: also write the snapshot to this new file")
    parser.add_argument(
        "--namespace", help="namespace for commands without -n (default: the context's, or 'default')"
    )
    parser.add_argument(
        "--copy-bin",
        default=os.environ.get("ARGUS_M3_COPY_BIN", ""),
        help="folder with the kube-apiserver and etcd binaries (default: ARGUS_M3_COPY_BIN)",
    )
    parser.add_argument(
        "--work-dir", default=DEFAULT_WORK_DIR, help="the copy's folder; it is deleted and made again"
    )
    parser.add_argument(
        "--rules",
        default=os.environ.get("ARGUS_M3_RULES", ""),
        help="the rules file, TOML (default: ARGUS_M3_RULES; without one: the built-in rules)",
    )
    parser.add_argument("--timeout", type=float, default=5.0, help="solver time limit in seconds (default 5)")
    parser.add_argument(
        "--memory-mb", type=int, default=512, help="solver memory cap in MB, Linux only (default 512)"
    )
    parser.add_argument("--json", action="store_true", help="print each verdict as JSON")
    parser.add_argument("--formula", action="store_true", help="also print the formula Z3 was given")
    args = parser.parse_args(argv)
    if args.save_snapshot and not args.context:
        parser.error("--save-snapshot needs --context")
    return args


def load_snapshot(args: argparse.Namespace) -> tuple[dict, str]:
    """The snapshot, and the namespace for commands without -n."""
    if args.snapshot:
        with open(args.snapshot, encoding="utf-8") as f:
            snapshot = json.load(f)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("objects"), list):
            raise ValueError(args.snapshot + " is not a snapshot: it has no 'objects' list")
        return snapshot, snapshot.get("namespace", "default")

    if args.save_snapshot and os.path.exists(args.save_snapshot):
        raise ValueError(args.save_snapshot + " exists; a saved snapshot is never overwritten")
    run = real_kubectl()
    print("reading a snapshot of context " + args.context + " (read only) ...", file=sys.stderr)
    snapshot = read_snapshot(args.context, run)
    namespace = context_namespace(args.context, run)
    # Kept with the snapshot: with the wrong namespace, a command without -n would hit
    # "not found" on the copy and pass as "no change".
    snapshot["namespace"] = namespace
    print(str(len(snapshot["objects"])) + " objects read", file=sys.stderr)
    if args.save_snapshot:
        with open(args.save_snapshot, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=1)
    return snapshot, namespace


def show(verdict, args: argparse.Namespace) -> None:
    """Print one verdict: as JSON, or as short readable lines."""
    if args.json:
        print(verdict.model_dump_json(indent=2))
        return
    z3_result = verdict.z3_result or "not reached"
    decision = verdict.decision
    if verdict.needs_human:
        decision = "ASK A HUMAN (blocked until a person allows it)"
    print(decision + "  (Z3: " + z3_result + ", decided at: " + verdict.stage + ")")
    print("  why: " + verdict.reason)
    if verdict.effects:
        print("  what it changes:")
        for effect in verdict.effects:
            line = "    " + effect["action"] + " " + effect["object"]
            if effect.get("because"):
                line = line + "  (because " + effect["because"] + ")"
            print(line)
            for change in effect.get("changes", []):
                print(
                    "      "
                    + change["field"]
                    + ": "
                    + short(change["before"])
                    + " -> "
                    + short(change["after"])
                )
    if verdict.counterexample:
        for name, values in verdict.counterexample.items():
            print("  counterexample, " + name + ": " + json.dumps(values))
    if args.formula and verdict.formula:
        print("  formula: " + json.dumps(verdict.formula, indent=2))
    print("  time in ms: " + times_text(verdict.timings_ms))


def show_setup(verifier) -> None:
    """Print, to stderr, how long the copy took to start and every object it could not load."""
    print("copy ready, time in ms: " + times_text(verifier.setup_ms), file=sys.stderr)
    for line in verifier.load_errors:
        print("  not loaded: " + line, file=sys.stderr)
    if verifier.copy.incomplete_kinds:
        kinds = ", ".join(sorted(verifier.copy.incomplete_kinds))
        print(
            "  kinds the copy doesn't hold completely (a search there goes to a human): " + kinds,
            file=sys.stderr,
        )


def times_text(timings: dict[str, float]) -> str:
    """'prefilter 0.1, effects 200.0': each step and its milliseconds."""
    times = []
    for stage, ms in timings.items():
        times.append(stage + " " + str(round(ms, 1)))
    return ", ".join(times)


def short(value) -> str:
    """A value as JSON, cut to 80 characters."""
    text = json.dumps(value)
    if len(text) > 80:
        return text[:77] + "..."
    return text


if __name__ == "__main__":
    # Settings from .env in the current folder; variables already set win.
    load_dotenv(".env")
    raise SystemExit(main())
