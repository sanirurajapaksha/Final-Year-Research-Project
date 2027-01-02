# M2's held-out SREGym problems (14 Dec 2026)

**What:** SREGym's problems split into two lists:
- a **dev** set, which M2 may be built and tried on;
- a **held-out** set, which nobody on M2 opens until the final runs.

Only problem ids were read.

**Why:** from here, M2 learns more kinds of fault: nodes, network policies, storage, logs and new fixes. Suppose those checks were written while looking at the same problems we then score on. The score would then show how well M2 fits those problems, not how it does on a fault it has not met. Scoring the held-out third separately gives that second number honestly.

**Code:** `run.py` in this folder, as committed with this folder. It was run on branch `feat/m2-more-faults`, before that commit; the parent commit is `1c306da`. It reads the SREGym clone at commit `95b0b8577d2daa66bf97b8709a9f879a287e87a6`.

**Data:** problem ids only, from three places in the SREGym clone:
- the static registry: the keys of the big dict in `sregym/conductor/problems/registry.py`;
- the ports to Frappe, Saleor and Slack Spine: `SOURCE_PORTS` in `sregym/conductor/problems/apps/*/ports.py`, which gives each ported id and the fault it ports;
- the SLO problems: the `problem_id` field of each `fault.json` under `sregym/conductor/problems/apps`. These files also hold the answer, so no other field is read and nothing else is printed.

**Command:** run from the repository root, in WSL:
```
python3 -I experiments/2026-12-14_m2_holdout/run.py /mnt/d/Research/SREGym/SREGym
```
It prints the counts and writes `results/split.json`. Running it again gives the same file: checked by its sha256.

## Results

|  | problems | families |
|---|---|---|
| all | 214 | 123 |
| held out | 69 | 41 |
| dev | 145 | 82 |

`results/split.json` has:
- `held_out` and `dev`: the two problem lists;
- `held_out_families`;
- `families`: every family with its problems;
- the seed and the seen problems.

## How problems were grouped

A family is one fault, and a whole family is either dev or held out. That way the same fault can't sit in both lists.

- **Merged by code:** ids that differ only by app are one family. The apps are hotel reservation, social network and astronomy shop, plus a port to Frappe, Saleor or Slack Spine. So are ids that differ only by a variant marker (`-1`/`-2`, `_single`/`_replicated`, `_long_delay`).
- **Merged by hand:** six groups whose names differ by more, but which stand for one fault (`SAME_FAULT` in `run.py`):
  - `gitea_mysql_regional_failover`: `_large` and `_small`;
  - `gitlab_notification`: three versions of one incident;
  - `shop_service_failure`: the failure of the ad, cart, payment and product catalog services in the astronomy shop;
  - `readiness_probe_misconfiguration`: also `astronomy_shop_failed_readiness_probe`;
  - `wrong_service_selector`: also `service_wrong_pod_selection` (a Service that selects the wrong pods);
  - `slack_seq_lock_leak`: also `slack_distractor_volume_seq_lock`.
- **Kept apart:** faults that are related but different, for example `auth_miss_mongodb` and `revoke_auth_mongodb`, or the two RPC retry storms. A check written for one may help the other. That carry-over is what the held-out score should measure.

Seed 20261214. A third of the families, 41 of 123, were drawn from the families with no seen problem.

## Seen problems: always dev

These were seen while building M2, before this split:

| Problem | Why it counts as seen |
|---|---|
| `wrong_service_selector_social_network` | its problem file was read |
| `taint_no_toleration_social_network` | its problem file was read |
| `k8s_target_port-misconfig` | its problem file was read. It is retired, but its Slack Spine port is registered. |
| `slack_distractor_volume_seq_lock` | Incident Arena task 019 was read, and is most likely this problem |
| `service_wrong_pod_selection_hotel_reservation` | the example problem in `docs/sregym/run-argus.md`, so any live run uses it |

A search of the repository and the M2 context pack found no other problem id. The search covered text files only; the PDF reports were not searched.

## A first run, replaced

The first run of `run.py`, with the same seed, grouped some faults wrongly:
- It treated `_large`/`_small` as a variant marker, so `resource_request_too_small` and `resource_request_too_large` became one family.
- The six hand merges were not in yet.
- Two seen problems were not listed: the target-port problem and the run guide's example.

I saw that run's held-out list while checking its families. I then changed the grouping only, not the draw, and ran again. The second run is the split. Changing the families changes what the seed draws, so the two draws differ. The first run's file was overwritten. It was never committed or used.

## Rules from here

- Nobody on M2 opens a held-out problem until the final runs: not its files, its answer or its `fault.json`. Using its name is fine.
- Live runs while building use dev problems only.
- In the final results, dev and held-out scores are reported separately.
- If SREGym is updated, keep this split; don't run it again on the new commit, since that would redraw it. A new problem in a held-out family is held out; any other new problem is dev.

## Two held-out families to report apart (added 2 Jan 2027)

The split stays as it is. In the final results, give the scores of these two families (4 problems) on their own line, and the held-out score both with and without them.

- **`network_policy_block`** (also `network_policy_block_slack_spine`): it was already run on the laptop M2 is built on, and this list missed it.
  - **Before the split:** Stratus ran it twice on 8 Dec. The search for seen problems covered this repository and the M2 context pack, not SREGym's `results/` folder, so it didn't find these runs.
  - **After the split:** Stratus ran it twice on 30 Dec; one of those runs stopped early. That broke the rule above that live runs use dev problems only.
  - **What was seen:** the result files hold the answer. Claude, the AI assistant used to build M2, read it on 2 Jan 2027 while checking that the project was ready for the final runs. Whether anyone read it earlier isn't recorded.
  - **Effect on M2:** M2's check for network policies was written on 15 Dec (`322270e`), after the first two runs, so a link can't be ruled out. Nothing about network policies in M2 has changed since the 30 Dec runs. Argus itself has not run this problem here.
- **`incorrect_image`** (also `incorrect_image_slack_spine`): M2's handling of a wrong image was changed after seeing that kind of fault, though not this problem.
  - **What happened:** Minidu made a wrong-image fault by hand for #66, and M2 ranked the wrong service first. `b61a224` (29 Dec) fixed the ranking, and `7f5a078` (29 Dec) added a rule that names the image fault.
  - **What was seen:** in the review of #68, Saniru found no sign that anyone opened the SREGym problem.

## Limits

- Families come from names, not from what the problems do, since the problems were not opened. Two differently named faults may still be the same fault, or one name may cover two.
- This split covers only what M2's work has seen. The other modules may have used some held-out problems. If the team wants one held-out set for all of Argus, this list can be the start, with every teammate's seen problems moved to dev.
- It is unverified which held-out problems run on our kind cluster. Some need apps that may be too big for it.
- One seed, one split.
