# M2: Multi-Hypothesis Diagnostic RCA

**Owner:** Kaveen Pasindumal

**Role in the flow:** Semantic Context Object (via M4) → **M2** → hypotheses + proposed actions. Read actions run freely; each write action goes M2 → M4 → M3. M3's BLOCK verdicts (with counterexamples) come back to M2 as `feedback`.

**Entry point:** `service.diagnose(SemanticContext, feedback) -> DiagnosisResult` (stub for now).

**Planned work** (from the proposal and the PP1 plan; yours to confirm or replace):
- Function 1: hypothesis generation and a belief-state tracker, producing ranked root-cause hypotheses with probabilities.
- Function 2: tree search and a read/write splitter. Reads are the next diagnostic steps; writes are routed to M4 → M3.
- Metrics: diagnostic F1, mean time to correct diagnosis, mitigation accuracy.

**One rule that affects everyone:** `ProposedAction.command` must be the exact string that will run. M3 checks that string, so nothing downstream may rewrite it.

**Internal layout:** up to you. Put tests in `tests/unit/diagnosis/`.

## Switches

M2 reads three environment variables. A value set in code wins over each of them.

| Variable | Unset (default) | Set |
|---|---|---|
| `ARGUS_M2_USE_LLM` | M2 runs on its rules only | `1`: M2 may ask the team's model (`ARGUS_LLM_API_KEY`, `ARGUS_LLM_MODEL`) and falls back to its rules |
| `ARGUS_M2_TENTATIVE_FIXES` | M2 proposes a write only when its reads confirm the cause | `1`: an unconfirmed fix still goes to M3, labelled TENTATIVE. Keep it off wherever the executor is real |
| `ARGUS_M2_PRESET` | `ach_rca`, the full method | The version of M2 to run: `greedy`, `A2`, `A3`, `A4`, `ach_rca` or `A5-hop` (see `core/config.py`). Any other value stops the run |

`ARGUS_M2_PRESET` lets a SREGym run test any version of M2 without changing how the agent builds M2's config. `DiagnosisConfig(k=2)` keeps `k=2` whatever the variable says, and `preset(name)` never reads it. A trajectory written by `run_logged` names the version in its start line. Until the loop reads `use_eig`, `A2` and `A3` run the same.
