# M2 batch: live-check-llm

**What:** the first try of the live check in `2026-12-30_m2_live-check-llm-2`; stopped during SREGym's setup (below).

**Data:** the problems and switches are in `manifest.json`.

**Score it:** `python -m argus.diagnosis.eval.score <this folder> --out <this folder>/results`

## Observations

Stopped by hand at 23:09 (IST), during SREGym's setup, at Kaveen's request, to run the same
check from Kaveen's own terminal instead (batch live-check-llm-2). SREGym had installed its monitoring tools in the
`observe` namespace; no app was deployed, no fault injected and Argus never started. Nothing here
is a result.
