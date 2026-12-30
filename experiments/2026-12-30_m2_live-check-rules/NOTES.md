# M2 batch: live-check-rules

**What:** the same live check as `2026-12-30_m2_live-check-llm-2`, on the same problem
(`revoke_auth_mongodb-1`), with M2 on its rules only (`ARGUS_M2_USE_LLM=0`): what M2's backup does
when the model is off or fails, fault rules included. One run: it shows what works, not how often.

**Data:** the problems and switches are in `manifest.json`. SREGym's own results are in
`/mnt/d/Research/SREGym/SREGym/results/1230_2357` (not copied here); `results/` here is written by
the score script below.

**Score it:** `python -m argus.diagnosis.eval.score <this folder> --out <this folder>/results`

## Set-up

- Argus `3526acf`: the llm-2 run's code plus the fix for logs that are gone (`42ab449`). SREGym `95b0b857`.
- `ARGUS_M2_USE_LLM=0` on the command line wins over the `.env`'s 1: M2 made no model call, and nor did
  the rest of Argus. SREGym's judge still used `deepseek/deepseek-v4.1-flash-1214`.
- `ARGUS_APPLY_FIXES` off; M3 on, without its cluster-copy programs. `argus_uncommitted_changes: true`
  is the same line-ending noise as in llm-2.

## Observations

- **Time:** 7 min 6 s in all: deploy 163 s, diagnosis stage 21 s, fix stage 19 s, SREGym's fix check
  61 s, cleanup 106 s. Each M2 pass took about 1 s.
- **Diagnosis: passed.** Judge composite 1.00 (D1, D2 and D3 all 1.00). M2 blamed Deployment mongodb-geo,
  the component the fault was put in: the fault rule for a refused login was the first guess (it explains
  geo's crash as well), and geo's log line supported it. p = 0.81 after 3 reads, stop: confident. The
  judge's localization check said "High" confidence here, against "Medium" for llm-2's geo.
- **Logs that are gone, live:** the read of geo's crashed run again got "unable to retrieve container
  logs for containerd://...". It is now noted as no logs, the run now was read instead (28 reads, 27 ok),
  and the answer has no junk evidence line.
- **Fix: not made.** With no template for a refused login, M2 offered a restart of mongodb-geo as a
  stopgap for a person and, with tentative fixes on, sent it to M3, which blocked it (no copy programs).
  A restart brings back no revoked roles, so it would have failed anyway. The hand-over reason was empty,
  so the answer to the judge carried a lone line: "Tentative fixes are on, so M2 also sends this command
  to M3 for checking; a person still decides."
- **Evidence lines:** in both runs the answer's evidence line `E1 (ok): kubectl logs ... -> ...` shows the
  start of the read's output (info lines such as "TLS disabled."), not the line that supported the guess.
