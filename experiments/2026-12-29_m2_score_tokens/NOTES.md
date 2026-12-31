# M2's score call on DeepSeek V4.1 Flash (29 Dec 2026)

**What:** M2's real `score` prompt (score-v2) sent to `deepseek/deepseek-v4.1-flash-1214` under five settings, 9 calls each: scenario_01's three canned reads, 3 times. For every call `results/calls.jsonl` keeps the status, whether the verdict is right, output and thinking tokens, the host that answered, the time and the cost.

**Why:** Nethmi's run on 29 Dec (host not pinned) had two `score` calls come back empty after using all 3000 output tokens. D-32 asks for M2's settings to be checked on this model, and D-33 runs it on DeepSeek's own host only.

**Model id:** on 29 Dec, OpenRouter listed DeepSeek's own host only for the dated id `deepseek/deepseek-v4.1-flash-1214` (71 hosts in all). The undated `deepseek/deepseek-v4.1-flash` had 29 hosts, none of them DeepSeek.

**Code:** commit `d8e5a4d` (branch `fix/m2-score-tokens`). Run by Kaveen in WSL from the repository root, with the key from `.env` exported into the shell:
```
PYTHONPATH=src ~/argus-venv/bin/python experiments/2026-12-29_m2_score_tokens/run.py
```

**Data:** `data/fixtures/m2/scenario_01/reads.json`, hand-written. No cluster, nothing executed.

## Results

| Setting | Answered | Verdict right | Output tokens, median / max | Seconds, median / max | Hosts |
|---|---|---|---|---|---|
| today's (3000, thinking low), any host | 9/9 | 9/9 | 801 / 1463 | 3.8 / 8.9 | 8 different hosts in 9 calls |
| today's, DeepSeek's host | 0/9 | - | - | - | refused |
| 8000, low, DeepSeek's host | 0/9 | - | - | - | refused |
| 4000, thinking budget 1024, DeepSeek's host | 0/9 | - | - | - | refused |
| 3000, thinking off, DeepSeek's host | 0/9 | - | - | - | refused |

Cost: $0.0023 in all, every cent from the "any host" calls.

## What I observed

- **Every call pinned to DeepSeek's host was refused by OpenRouter** with HTTP 404 in about 0.1 s, before any model ran: "No endpoints found for deepseek/deepseek-v4.1-flash-1214. Every candidate endpoint was removed during routing: ... Filter by Guardrails removed deepseek (Paid model t...". The script kept only the first 300 characters of the error, so the reason is cut off; it now keeps 2000. The words point at the OpenRouter account's privacy guardrails (paid hosts that may train on prompts), which would be a setting of the key's account, not of M2.
  - **Confirmed** the same day with one 5-token request pinned to DeepSeek (refused, no cost). OpenRouter's full reason: "Filter by Guardrails removed deepseek (Paid model training violation (account settings))". The key's account doesn't allow paid hosts that may train on prompts, and DeepSeek's own API is one of them. Whatever account runs D-33's reported runs needs that allowed, or every call fails and M2 falls back to its rules.
- **Any host: no empty replies this time.** Thinking used 70 to 1419 tokens and the answer about 45 more, so the 3000 cap was never reached. Nethmi's two empty replies came from hosts that thought until the cap ran out; with about 70 hosts, which one answers changes from call to call (8 different hosts in 9 calls here).
- "Thinking low" is not a hard limit: one host thought for 1419 tokens with a 3000 cap.
- No call came near M2's 60 s limit for `score`.

## Limits

- One hand-written scenario, three reads, n = 9 per setting: a check of the settings, not an accuracy figure.
- Nothing here measures DeepSeek's own host yet, which is the host D-33 runs on.
