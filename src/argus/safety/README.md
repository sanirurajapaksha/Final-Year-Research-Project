# M3: Proactive Formal Verification Safety Layer

**Owner:** Saniru Rajapaksha

**What it does:** checks one write command against the cluster state before the command runs, and answers APPROVE or BLOCK. A BLOCK carries the reason and, when Z3 finds one, a counterexample.

**Status (12/12/2026): being rebuilt.** Most function bodies are empty (`raise NotImplementedError`), so every check fails, and a failed check blocks. The working PP1 version is on `main`.

## Entry points
- `verify.verify(command, state) -> Verdict`: M3's own entry point. Plain inputs, so it works with any agent's commands and can be tested on its own.
- `gate.check(ProposedAction, snapshot=None, settings=None) -> SafetyVerdict`: the Argus adapter. M4's execution handler and the SREGym agent call it.
- `python -m argus.safety --state STATE.json`: the command line.

## The flow

| Step | File | What it does | Status |
|---|---|---|---|
| 0 | `prefilter.py` | One plain kubectl command? No pipes, compound commands, substitution, `$` or `#`, redirects, interactive or stdin forms. No LLM. | kept |
| 1 | `parser.py` | The command → what it changes, and on which object. No LLM. | to rebuild |
| 1b | `formulation.py` | The LLM, only for commands the parser can't read. Its answer is checked against the command text. | to rebuild |
| 2 | `extractor.py` | The cluster state → facts: replicas, the minimum from the PodDisruptionBudget, rolling-update limits, PVCs in use. Read-only. No LLM. | to rebuild |
| 3 | `compiler.py` | Facts + change → the Z3 formula for this command, then solve it. | to rebuild |
| 3 | `worker.py`, `sandbox.py` | Run the compiler in a separate process with a time limit (plus CPU and memory caps on Linux). | kept |
| 4 | `verify.py` | Runs the steps in order and maps Z3's raw answer to APPROVE or BLOCK. | to rebuild |
| — | `policy.py` | The protected namespaces. | kept |
| — | `gate.py` | The Argus adapter. | to rebuild |
| — | `__main__.py` | The command line. | to rebuild |
| — | `evaluate.py` | Detection and false-block rates with exact 95% CIs on a labelled corpus. | statistics kept; the rest to rebuild |

## Rules
- Keep Z3's raw result (`sat` / `unsat` / `unknown`) separate from the decision (APPROVE / BLOCK).
- On the negated safety property: `unsat` → APPROVE; `sat` → BLOCK with the counterexample; `unknown`, timeout or error → BLOCK.
- Never `exec` or `eval` LLM output. The solver runs only in the sandboxed worker, which reads data and runs no generated code.
- The extractor uses read-only verbs only: get, list, watch.
- Every rule needs tests with at least one safe and one unsafe case, plus edge cases: 0 or negative replicas, integer overflow, missing resources.
- Time each step separately and keep raw result files.
- The CPU and memory caps need Linux or macOS. On Windows only the time limit applies.

## Sandbox settings
Environment variables, see `.env.example`:
- `ARGUS_SOLVER_TIMEOUT_S` (default 5): wall-clock limit per check.
- `ARGUS_SOLVER_MEMORY_MB` (default 512): address-space cap for the worker (Linux only). 256 MB was too small on Fedora (`MemoryError`).

Tests go in `tests/unit/safety/`.
