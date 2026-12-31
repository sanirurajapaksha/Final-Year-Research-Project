# M2 batch: live-check-llm-2

**What:** the first live check of the whole of M2 with the model, on one dev problem:
`revoke_auth_mongodb-1` (Hotel Reservation; the login of mongodb-geo's user is revoked), on the kind
cluster of Kaveen's laptop. It checks that the sweep, the log reads, the model calls, the fault rules,
the fix proposal and the answer all work on a real SREGym cluster. One run: it shows what works, not
how often (the 95% interval of 1/1 is 21%-100%).

**Data:** the problems and switches are in `manifest.json`. SREGym's own results are in
`/mnt/d/Research/SREGym/SREGym/results/1230_2312` (not copied here); `results/` here is written by
the score script below.

**Score it:** `python -m argus.diagnosis.eval.score <this folder> --out <this folder>/results`

## Set-up

- Argus `7f5a078` (branch `fix/m2-score-tokens`: PR #68, fix 4, feature 9), SREGym `95b0b857`.
- Model `deepseek/deepseek-v4.1-flash-1214` through OpenRouter, host not pinned: this account blocks
  DeepSeek's own host (see `2026-12-29_m2_score_tokens`). SREGym's judge used the same model.
- `ARGUS_APPLY_FIXES` off: approved fixes are logged, not run. M3 on, without its cluster-copy programs.
- The manifest's `argus_uncommitted_changes: true` is line-ending noise: WSL's git sees 315 files that
  differ only in line endings; ignoring line endings, nothing was changed.

## Observations

- **Time:** 7 min 37 s in all: deploy 176 s, diagnosis stage 32 s, fix stage 37 s, SREGym's fix
  check 61 s, cleanup 84 s. Each M2 pass took about 14 s.
- **Diagnosis: passed.** Judge composite 1.00 (D1, D2 and D3 all 1.00). M2 blamed Deployment geo, with
  the refused log line quoted (`not authorized on geo-db ...`), p = 0.83 after 3 reads, stop: confident.
  The judge took geo as matching the target, mongodb-geo. The fault rule's guess (mongodb-geo refuses
  its clients' login) was added late, when M2 drafted again, and its read supported it, but it ended
  at 0.04: a stricter judge could mark the blame on the client down.
- **Model calls:** 14 (7 per stage: 2 draft, 3 score, 1 fix, 1 answer), none failed; 30,337 input and
  3,616 output tokens, $0.0038. No empty `score` reply: the longest used 415 output tokens.
- **Reads:** 60, none failed. SREGym's agent account (`sregym-agent`) could read nodes, network
  policies, volumes and claims, events and previous crash logs (D-36).
- **Fix: not made.** M2 proposed `kubectl rollout restart deployment/geo -n hotel-reservation`. M3
  blocked it: "no copy binaries: pass copy_bin (kube-apiserver and etcd)". The next round proposed only
  a read, so Argus handed in an empty fix and SREGym's check failed (geo 0/1 ready). A restart cannot
  bring back a revoked login: the user's roles on mongodb-geo have to be granted again. So this fix
  would have failed even with M3 working: a gap in M2's fixes for login faults.
- **Junk evidence (fixed in `42ab449`):** in the diagnosis stage, the read of geo's crashed run came
  just after the crash loop had removed that container, and the kubelet answered "unable to retrieve
  container logs for containerd://...". The sweep kept that as geo's error line, and the answer showed
  it as evidence. Such lines are now dropped, and the run now is read instead.
- **Noise:** M1's context and M2's sweep both carried consul's "CA is uninitialized" warnings, harmless
  in Hotel Reservation. The model drafted a consul guess and M2 spent one read on it: belief in geo
  dipped from 0.79 to 0.58, then rose to 0.83.
