"""M2's score call on DeepSeek V4.1 Flash: does an answer come back, and how many tokens does it use?

Why: Nethmi's run on 29 Dec (host not pinned) had two score calls come back empty after using all
3000 output tokens. D-32 asks for M2's settings to be checked on this model, and D-33 runs it on
DeepSeek's own host only. This sends M2's real score prompt under a few settings and keeps, for every
call: whether an answer came back, whether the verdict is right, the output and thinking tokens,
which host answered, the time taken and the cost.

Data: scenario_01's three canned reads (data/fixtures/m2/scenario_01/reads.json, hand-written), each
with a known right verdict, as in experiments/2026-10-21_m2_llm_live. No cluster, nothing executed.

Run from the repository root, in a shell where ARGUS_LLM_API_KEY is set:
    python experiments/2026-12-29_m2_score_tokens/run.py --dry-run   # shows the requests, sends nothing
    python experiments/2026-12-29_m2_score_tokens/run.py
About 45 calls in all, well under $1. Writes results/ next to this file (a later run: --results NAME),
and never overwrites an earlier run.

The request body is the one argus.llm.client.complete_json sends, except for the settings below and
the host pin (`provider`), which the shared client can't set. The key is read from the environment
and never printed or written.
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from argus.diagnosis.demo import scenario_reads
from argus.diagnosis.loop.controller import ScoreAnswer
from argus.diagnosis.ports.openrouter import strict_schema
from argus.diagnosis.prompts import PROMPTS
from argus.llm.client import OPENROUTER_URL

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODEL = "deepseek/deepseek-v4.1-flash-1214"  # the only V4.1 Flash id DeepSeek's own host serves (29 Dec)
M2_TIMEOUT_S = PROMPTS["score"].timeout_s  # what M2 allows a score call; longer counts as an error
CALL_TIMEOUT_S = 180.0  # here: long enough to see how far past M2's limit a call goes

ANY_HOST = {"require_parameters": True}  # what the shared client sends today
DEEPSEEK_ONLY = {"order": ["deepseek"], "allow_fallbacks": False, "require_parameters": True}  # D-33
SETTINGS = {
    "now, any host": {"max_tokens": 3000, "reasoning": {"effort": "low"}, "provider": ANY_HOST},
    "now, DeepSeek host": {"max_tokens": 3000, "reasoning": {"effort": "low"}, "provider": DEEPSEEK_ONLY},
    "8000, low": {"max_tokens": 8000, "reasoning": {"effort": "low"}, "provider": DEEPSEEK_ONLY},
    "4000, thinking budget 1024": {
        "max_tokens": 4000,
        "reasoning": {"max_tokens": 1024},
        "provider": DEEPSEEK_ONLY,
    },
    "3000, thinking off": {"max_tokens": 3000, "reasoning": {"enabled": False}, "provider": DEEPSEEK_ONLY},
}

DEPLOYMENT = "kubectl get deployment cart -n default -o json"
HYPOTHESES = {
    "H1": "cart [app-config] missing or wrong dependency address env var | expects: CART_ADDR absent",
    "H2": "cart [k8s-network] Service selects no ready pods | expects: no ready addresses",
    "H3": "cart [resources] container OOMKilled or crash-looping | expects: OOMKilled or CrashLoop",
}
EXPECTED = {  # read -> (the hypothesis it tests, the right verdict), as in the 21 Oct run
    DEPLOYMENT: ("H1", "strong-support"),
    "kubectl get endpoints cart -n default": ("H2", "strong-refute"),
    "kubectl describe pods -n default -l app=cart": ("H3", "strong-refute"),
}


def body(prompt: str, setting: dict) -> dict:
    return {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": setting["max_tokens"],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "strict": True, "schema": strict_schema(ScoreAnswer)},
        },
        "provider": setting["provider"],
        "reasoning": setting["reasoning"],
    }


def send(payload: dict, key: str) -> tuple[dict | None, str, float]:
    """(reply, error, seconds). The whole call is limited to CALL_TIMEOUT_S, as in the shared client."""
    request = urllib.request.Request(
        OPENROUTER_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    out: dict = {}

    def post() -> None:
        try:
            with urllib.request.urlopen(request, timeout=CALL_TIMEOUT_S) as response:
                out["reply"] = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # the body says why (no key in it)
            out["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:2000]}"
        except Exception as exc:  # noqa: BLE001 - a failed call is a result here
            out["error"] = f"{type(exc).__name__}: {exc}"

    start = time.monotonic()
    worker = threading.Thread(target=post, daemon=True)
    worker.start()
    worker.join(CALL_TIMEOUT_S)
    seconds = round(time.monotonic() - start, 2)
    if worker.is_alive():
        return None, f"no answer within {CALL_TIMEOUT_S} s", seconds
    return out.get("reply"), out.get("error", ""), seconds


def judge(reply: dict | None, error: str, hyp: str, expected: str) -> dict:
    """One call's row: status (ok | empty | invalid | error), the verdicts, and the reply's numbers."""
    if reply is None:
        return {"status": "error", "error": error}
    choice = (reply.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = reply.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    row = {
        "host": reply.get("provider"),
        "finish_reason": choice.get("finish_reason"),
        "native_finish_reason": choice.get("native_finish_reason"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens"),
        "cost": usage.get("cost"),
        "reasoning_chars": len(message.get("reasoning") or ""),  # the thinking itself is not kept
        "reply": message.get("content"),
    }
    text = message.get("content")
    if not text:
        return {**row, "status": "empty"}
    try:
        verdicts = ScoreAnswer.model_validate_json(text).by_id()
    except ValueError:
        return {**row, "status": "invalid"}
    return {**row, "status": "ok", "verdicts": verdicts, "right": verdicts.get(hyp) == expected}


def summary(rows: list[dict]) -> dict:
    out = {}
    for name in SETTINGS:
        mine = [r for r in rows if r["setting"] == name]
        answered = [r for r in mine if r["status"] != "error"]

        def spread(key: str, among: list[dict]) -> dict:
            values = [r[key] for r in among if isinstance(r.get(key), (int, float))]
            return {"median": statistics.median(values), "max": max(values)} if values else {}

        out[name] = {
            "calls": len(mine),
            **{s: sum(r["status"] == s for r in mine) for s in ("ok", "empty", "invalid", "error")},
            "right": sum(bool(r.get("right")) for r in mine),
            "completion_tokens": spread("completion_tokens", answered),
            "reasoning_tokens": spread("reasoning_tokens", answered),
            "seconds": spread("seconds", mine),
            "over_m2_timeout": sum(r["seconds"] > M2_TIMEOUT_S for r in mine),
            "hosts": sorted({str(r.get("host")) for r in answered}),
            "cost_usd": round(sum(r.get("cost") or 0 for r in mine), 6),
        }
    return out


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repeats", type=int, default=3, help="runs of each read under each setting")
    parser.add_argument("--dry-run", action="store_true", help="show the requests, send nothing")
    parser.add_argument("--results", default="results", help="folder next to this file for this run")
    args = parser.parse_args()

    reads = scenario_reads()
    template = PROMPTS["score"]
    prompts = {
        command: template.render(command=command, output=reads.run(command).output, hypotheses=HYPOTHESES)
        for command in EXPECTED
    }
    if args.dry_run:
        for name, setting in SETTINGS.items():
            shown = body(prompts[DEPLOYMENT], setting)
            shown["messages"] = [
                {"role": "user", "content": f"<score prompt, {len(prompts[DEPLOYMENT])} chars>"}
            ]
            shown["response_format"] = "<strict ScoreAnswer schema>"
            print(f"{name}: {json.dumps(shown)}")
        print(f"\n{len(SETTINGS) * len(EXPECTED) * args.repeats} calls; nothing was sent.")
        return

    key = os.environ.get("ARGUS_LLM_API_KEY", "")
    if not key:
        sys.exit("ARGUS_LLM_API_KEY is not set in this shell.")
    results = HERE / args.results
    if results.exists() and any(results.iterdir()):
        sys.exit(f"{results} already has a run; give a new --results folder.")
    results.mkdir(exist_ok=True)

    config = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": MODEL,
        "prompt": {"task": "score", "version": template.version},
        "settings": SETTINGS,
        "repeats": args.repeats,
        "m2_timeout_s": M2_TIMEOUT_S,
        "call_timeout_s": CALL_TIMEOUT_S,
        "commit": git("rev-parse", "HEAD"),
        "uncommitted_changes": bool(git("status", "--porcelain", "--untracked-files=no")),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "command": " ".join(["python", *sys.argv]),
    }
    (results / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    rows = []
    with (results / "calls.jsonl").open("w", encoding="utf-8") as calls:
        for run in range(args.repeats):
            for command, (hyp, expected) in EXPECTED.items():
                for name, setting in SETTINGS.items():  # interleaved, so a slow minute hits every setting
                    reply, error, seconds = send(body(prompts[command], setting), key)
                    row = {"setting": name, "run": run, "read": command, "seconds": seconds}
                    row |= judge(reply, error, hyp, expected)
                    rows.append(row)
                    calls.write(json.dumps(row) + "\n")
                    calls.flush()
                    tokens = row.get("completion_tokens")
                    print(f"{name:28} run {run} {row['status']:7} {seconds:6.1f}s {tokens} tokens")
    (results / "summary.json").write_text(json.dumps(summary(rows), indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary(rows), indent=2))


if __name__ == "__main__":
    main()
