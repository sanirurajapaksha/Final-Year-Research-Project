"""Split SREGym's problems into a dev set and a held-out set for M2, before M2 is built for more faults.

Usage: python run.py <path to the SREGym clone>   (writes results/split.json next to this file)

Only problem ids are read, never a problem's settings or ground truth:
  - the static registry: the string keys of the big dict in conductor/problems/registry.py;
  - the ports to Frappe, Saleor and Slack Spine: the first string of each value of SOURCE_PORTS in
    conductor/problems/apps/*/ports.py (the ported problem's id; the key is the fault it ports);
  - the SLO problems: the "problem_id" field of each fault.json under conductor/problems/apps (the
    file also holds the answer, so no other field is read).
Problems are grouped into families, so that one fault on several apps or services, or in a few variants,
is all dev or all held out. Families holding a problem already seen while building M2 are dev. A third of
the families, drawn with a fixed seed, are held out.
"""

import ast
import json
import random
import re
import subprocess
import sys
from pathlib import Path

SEED = 20261214
HELD_OUT_SHARE = 1 / 3
# Seen while building M2, before this split: always dev.
SEEN = {
    "wrong_service_selector_social_network": "its problem file was read",
    "taint_no_toleration_social_network": "its problem file was read",
    "k8s_target_port-misconfig": "its problem file was read (retired; its Slack Spine port is registered)",
    "slack_distractor_volume_seq_lock": "Incident Arena task 019, most likely this problem, was read",
    "service_wrong_pod_selection_hotel_reservation": "the example problem in docs/sregym/run-argus.md",
}
APP_SUFFIXES = ("_hotel_reservation", "_social_network", "_astronomy_shop", "_hotel_res", "_social_net")
VARIANT = re.compile(r"(-\d+|_single|_replicated|_long_delay)$")
# Names that differ by more than an app or a variant marker but stand for one fault.
SAME_FAULT = (
    (r"gitea_mysql_regional_failover_(large|small)", "gitea_mysql_regional_failover"),  # two sizes
    (r"gitlab_notification_.+", "gitlab_notification"),  # one incident in three versions
    (r"(ad|cart|payment|product_catalog)_service_failure", "shop_service_failure"),  # four services
    (r"failed_readiness_probe|readiness_probe_misconfiguration", "readiness_probe_misconfiguration"),
    (r"service_wrong_pod_selection|wrong_service_selector", "wrong_service_selector"),
    (r"slack_seq_lock_leak|slack_distractor_volume_seq_lock", "slack_seq_lock_leak"),
)
ID = re.compile(r"[a-z0-9][a-z0-9_-]*")


def family(problem_id: str) -> str:
    """The fault a problem id stands for, without its app or variant: wrong_service_selector_hotel_reservation
    -> wrong_service_selector, revoke_auth_mongodb-2 -> revoke_auth_mongodb."""
    name = problem_id.removeprefix("astronomy_shop_")
    for suffix in APP_SUFFIXES:
        name = name.removesuffix(suffix)
    name = VARIANT.sub("", name)
    return next((fault for pattern, fault in SAME_FAULT if re.fullmatch(pattern, name)), name)


def registry_ids(problems: Path) -> list[str]:
    tree = ast.parse((problems / "registry.py").read_text(encoding="utf-8"))
    best: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
            best = keys if len(keys) > len(best) else best
    return best


def ported_ids(problems: Path) -> dict[str, str]:
    """Ported problem id -> the id of the fault it ports."""
    out: dict[str, str] = {}
    for ports in sorted(problems.glob("apps/*/ports.py")):
        for node in ast.walk(ast.parse(ports.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.AnnAssign | ast.Assign) and isinstance(node.value, ast.Dict)):
                continue
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if not any(isinstance(t, ast.Name) and t.id == "SOURCE_PORTS" for t in targets):
                continue
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                first = next(
                    (
                        n.value
                        for n in ast.walk(value)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)
                    ),
                    None,
                )
                if isinstance(key, ast.Constant) and first:
                    out[first] = key.value
    return out


def slo_ids(problems: Path) -> list[str]:
    return sorted(
        json.loads(p.read_text(encoding="utf-8"))["problem_id"] for p in problems.rglob("fault.json")
    )


def main() -> None:
    clone = Path(sys.argv[1])
    problems = clone / "sregym" / "conductor" / "problems"
    commit = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    ).stdout.strip()
    ported = ported_ids(problems)
    families: dict[str, set[str]] = {}
    for problem_id in [*registry_ids(problems), *slo_ids(problems)]:
        families.setdefault(family(problem_id), set()).add(problem_id)
    for problem_id, source in ported.items():
        families.setdefault(family(source), set()).add(problem_id)
    every = sorted(set().union(*families.values()))
    if not all(ID.fullmatch(p) for p in every):
        raise SystemExit("an id does not look like a problem id: the extraction needs a look")
    seen_families = {family(p) for p in SEEN}
    if not seen_families <= set(families):
        raise SystemExit(f"a seen problem has no family: {sorted(seen_families - set(families))}")

    open_families = sorted(f for f in families if f not in seen_families)
    random.Random(SEED).shuffle(open_families)
    held_out_families = sorted(open_families[: round(len(families) * HELD_OUT_SHARE)])
    held_out = sorted(p for f in held_out_families for p in families[f])
    dev = sorted(p for p in every if p not in held_out)

    result = {
        "sregym_commit": commit,
        "seed": SEED,
        "held_out_share_of_families": HELD_OUT_SHARE,
        "seen": SEEN,
        "counts": {
            "problems": len(every),
            "families": len(families),
            "held_out_problems": len(held_out),
            "held_out_families": len(held_out_families),
            "dev_problems": len(dev),
        },
        "held_out_families": held_out_families,
        "held_out": held_out,
        "dev": dev,
        "families": {f: sorted(ps) for f, ps in sorted(families.items())},
    }
    out = Path(__file__).parent / "results" / "split.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"sregym_commit": commit, **result["counts"]}))


if __name__ == "__main__":
    main()
