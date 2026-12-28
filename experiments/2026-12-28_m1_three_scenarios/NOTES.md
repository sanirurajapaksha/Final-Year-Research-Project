# M1 on three labelled scenarios

Date: 2026-12-28 (one label corrected and the script rerun on 2026-12-29)
Owner: Minidu Weerasinghe

## What was run
`python experiments/2026-12-28_m1_three_scenarios/run.py` from the repository root. Commit, versions and input hashes are in `config.json`.

- **Data:** three hand-written, **synthetic** scenarios in `data/fixtures/m1/`. **n = 3.**

| Scenario | Fault | What makes it hard |
|---|---|---|
| `scenario_01` | cart is missing `CART_ADDR` | Nothing: the failing traces reach the faulty service |
| `scenario_04` (new) | redis-cart crash-loops | It sends no traces, so the graph can't name it |
| `scenario_05` (new) | mongodb-reservation: the reservation service lost its database permissions | Sampling kept two requests, and both succeeded |

- **Numbering:** 02 and 03 are skipped because `data/fixtures/demo/` already uses those names.
- **Labels:** a signal is evidence if the fault caused it, even if Stage 1's thresholds can't flag it (`evidence_below_stage1`). The evidence and noise labels were written before M1 was run on the new scenarios and weren't changed afterwards. M1's code wasn't changed either.
- **One label was changed after the results were seen:** the faulty service in `scenario_05`, from `reservation` to `mongodb-reservation`. Saniru pointed out in review that the permission is lost in the database, and that SREGym's own version of this fault (`revoke_auth_mongodb`) expects the database as the answer. The change makes M1's result worse: the faulty service now reaches the context in 2 of 3 scenarios, not 3 of 3. The numbers in the table don't use this label, so they are the same.
- **A borderline label, kept:** redis-cart's INFO log "Ready to accept connections" in `scenario_04` counts as evidence, because the crash caused the restart. It is a normal start-up message, though, and nobody could find the fault from it. Without it, the lost evidence over all three would be 4 of 22 (0.182), not 5 of 23 (0.217).
- **Denominator:** metric, log and k8s records. Spans build the graph and aren't candidate signals.
- No model was called and no cluster was used.

## Results (`results/summary.json`)

| Scenario | Strategy | Kept | Evidence kept | Noise kept | NRR | Labelled NRR | False-prune rate |
|---|---|---|---|---|---|---|---|
| `scenario_01` | `stage1` | 8 / 21 | 5 / 5 | 3 / 16 | 0.619 | 0.812 | 0.0 |
| | `failing_path` | 5 / 21 | 5 / 5 | 0 / 16 | 0.762 | 1.0 | 0.0 |
| `scenario_04` | `stage1` | 14 / 32 | 9 / 12 | 5 / 20 | 0.562 | 0.75 | 0.25 |
| | `failing_path` | 12 / 32 | 9 / 12 | 3 / 20 | 0.625 | 0.85 | 0.25 |
| `scenario_05` | `stage1` | 9 / 28 | 4 / 6 | 5 / 22 | 0.679 | 0.773 | 0.333 |
| | `failing_path` | 9 / 28 | 4 / 6 | 5 / 22 | 0.679 | 0.773 | 0.333 |
| **All three** | `stage1` | 31 / 81 | 18 / 23 | 13 / 58 | 0.617 | 0.776 | 0.217 |
| | `failing_path` | 26 / 81 | 18 / 23 | 8 / 58 | **0.679** | **0.862** | **0.217** |

"All three" adds up the signals, so a scenario with more signals weighs more.

## What this shows
- **The faulty service reached the context in 2 of 3 scenarios**, given metrics, logs, traces and pod status.
- **`scenario_05`: M1 misses the faulty database.** The only evidence from mongodb-reservation is an INFO log, which is below Stage 1's threshold. M2 still has a lead: reservation's kept errors say "not authorized on reservation-db".
- **Stage 2 threw away no evidence.** All 5 lost evidence signals were lost in Stage 1: two informational logs, a WARN log, a Deployment that is `Unavailable`, and `grpc_error_rate`, a metric with no threshold.
- **`scenario_04`: Stage 2 helps only partly.** It prunes recommendation and ad, but keeps metrics-server and node-exporter, because M1 can't tell them from redis-cart: none of them sends traces. node-exporter is crash-looping too, so M2 sees two crashed services.
- **`scenario_05`: Stage 2 does nothing.** With no failed trace there is no failing path, so its output is the same as Stage 1's. The context's `notes` say so.
- **With traces and error logs only, M1 also misses redis-cart in `scenario_04`.** That is what the SREGym collector (PR #64) reads. The context names cart, checkout and frontend, but not the service that crashed. Its evidence is in the memory metric and the pod status, which aren't collected yet.

## What it doesn't show
- The scenarios are synthetic and few, and were chosen because they are hard for M1. The averages are not an estimate of how M1 does on real incidents.
- Claude Code wrote the new scenarios and labels for Minidu, and had read M1's code first. The labels were checked on 2026-12-28 in Saniru's PR review, which was done with Claude Code; the two label notes above come from that review. No person has checked every label yet.
- M2 wasn't run, so this doesn't say whether the noise left in the context leads to a wrong diagnosis.

## Next
1. Collect pod status in SREGym runs.
2. Flag a Deployment that is `Unavailable`, and give `grpc_error_rate` a threshold. Test this on new scenarios, not only on these.
3. The static-topology fallback, for when no failed trace was sampled.
