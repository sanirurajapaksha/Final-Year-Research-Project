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

M2 reads its environment variables below. A value set in code wins over each of them.

| Variable | Unset (default) | Set |
|---|---|---|
| `ARGUS_M2_USE_LLM` | M2 runs on its rules only | `1`: M2 may ask the team's model (`ARGUS_LLM_API_KEY`, `ARGUS_LLM_MODEL`) and falls back to its rules |
| `ARGUS_M2_TENTATIVE_FIXES` | M2 proposes a write only when its reads confirm the cause | `1`: an unconfirmed fix still goes to M3, labelled TENTATIVE. Keep it off wherever the executor is real |
| `ARGUS_M2_PRESET` | `ach_rca`, the full method | The version of M2 to run: `greedy`, `A2`, `A3`, `A4`, `ach_rca` or `A5-hop` (see `core/config.py`). Any other value stops the run |
| `ARGUS_M2_TRAJECTORY` | no step-by-step log | `on`: each diagnosis logs every step of the loop (see Trajectory below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_SWEEP` | M2 knows only what M1 sends | `on`: before guessing, M2 reads the namespace and the nodes, volumes and network policies under it itself (see Sweep below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_SWEEP_LOGS` | the sweep reads no logs | `on`, with `ARGUS_M2_SWEEP=on`: the sweep also reads each workload's logs and keeps their error lines, cleaned of secrets and IP addresses (see Logs below). On without the sweep stops the run, and so does any value but on or off |
| `ARGUS_M2_SECOND_LOOK` | each problem the sweep sees counts at once | `on`, with `ARGUS_M2_SWEEP=on`: when some component's every problem began only moments ago, M2 waits and sweeps again, and what is gone by then is past only (see Second look below). Can add up to 3.5 minutes. On without the sweep stops the run, and so does any value but on or off |
| `ARGUS_M2_JUDGE_ANSWER` | the top hypothesis is a short label, then M2's report | `on`: the top hypothesis says where the fault started, what is wrong (with the exact values) and its effect, the way SREGym's judge checks an answer (see Answer below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_BALANCED_SCORING` | today's verdict weights and score prompt | `on`: mirror-image verdict weights capped at 5, a quote from the output for every support or refute, the case for and against each hypothesis, a mixed hypothesis order and less weight for a repeat read of one place (see Scoring below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_EIG` | M2 runs its favourite's read first | `on`: in the versions whose `use_eig` is set (`A3`, `A4`, `ach_rca`, `A5-hop`), M2 runs the read that best tells its hypotheses apart (see Planning below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_DEVILS_ADVOCATE` | M2 stops as soon as its stop rule is met | `on`: before it stops for the first time, M2 runs the test of its strongest rival, once (see Devil's advocate below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_EXPLAIN_ALL` | M2 stops without asking what its cause leaves unexplained | `on`: before it stops for the first time, M2 runs one read aimed at a failing component the cause doesn't explain, if there is one (see Explain every symptom below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_TWO_CAUSES` | M2 answers with one cause | `on`: when the top guess and a guess about a component it doesn't explain were each borne out by their own reads, both are the answer, each with its fix (see Two causes below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |
| `ARGUS_M2_FAULT_RULES` | without the model, M2 guesses from its short table of common faults | `on`: rule mode names the fault M1 or the sweep sees now (a taint the pods don't tolerate, a node that is gone, an image that can't be pulled, a deployment scaled to 0, a refused database login) with its exact values, and tests it with a read that shows it (see Fault rules below). `off`, `0`, `false`, `no` keep it off; any other value stops the run |

`ARGUS_M2_PRESET` lets a SREGym run test any version of M2 without changing how the agent builds M2's config. `DiagnosisConfig(k=2)` keeps `k=2` whatever the variable says, and `preset(name)` never reads it. Every trajectory names the version in its start line. `use_eig` counts only with `ARGUS_M2_EIG=on`: without it, `A2` and `A3` run the same.

## Trajectory

With `ARGUS_M2_TRAJECTORY=on`, every `diagnose()` call appends its steps to `m2_trajectory.jsonl` next to the agent's run log: in `AGENT_LOGS_DIR` (SREGym's folder for the run), or in `logs/argus` when that is unset. Each call is its own run, and every line carries its `run` id. If the file can't be written, M2 logs a warning and returns the same diagnosis. The experiment scripts write the same lines, without `blocked`, through `run_logged`.

| Line | What it holds |
|---|---|
| `start` | the time, `blocked` (how many commands M3 had blocked: 0 for a first diagnosis), the model, the prompt versions and the config (version of M2, namespace, flags) |
| `sweep` | with the sweep on: the namespace, its reads (`command`, `ok`, `note`), its lines `now` and `past`, and `changes` (deployments changed since they were created). With `ARGUS_M2_SECOND_LOOK=on` also `second_look`: `after_s` (how long after the first sweep the second ran; 0 when none was needed), `checked` (the problems it looked at again) and `passed` (the past lines they became) |
| `hypothesis` | one per guess: component, layer, fault, test, expected output, source |
| `init`, `update`, `rehypothesize`, `revive` | the beliefs after the step and the `leader`, the guess M2 believes most (`H0`: none of them). After the first step also `leader_before` and `switched` |
| `update` | one per read: the read (`evidence`, `command`, `ok`), the guess it tested (`hyp_id`, `tested_component`), `tests` (`leader` or `rival`), `leader_verdict` (what the read said about the leader) and every guess's grade |
| `plan` | with `ARGUS_M2_EIG=on`, just before the read it chose: why that read (see Planning below) |
| `revive` | with `ARGUS_M2_DEVILS_ADVOCATE=on`, when the rival to check had been pruned: `revived`, the rival put back in play |
| `devils_advocate` | with `ARGUS_M2_DEVILS_ADVOCATE=on`, just after the rival's read: the `leader`, the `rival`, the read (`evidence`), `leader_after` and `held` (whether M2 still stopped on the same leader) |
| `coverage` | with `ARGUS_M2_EXPLAIN_ALL=on`, at the first stop: the `leader` and its component (`cause`), the failing components it `explained`, left `unexplained` and could not tell (`unlinked`), and when a read ran for one: the component (`gap`), the guess read (`checked`), the read (`evidence`), `leader_after` and `held`. Just after that read's update, or before the finish line when no read ran |
| `llm_call` | one per model call in the loop: task, prompt version and hash, tokens, status |
| `finish` | the answer (`top`, `top_component`, `p`, `stop_reason`), the cost, and the anchoring facts: `first_leader`, `first_tested`, `kept_first_leader`, `leader_changes`, `reads_on_leader`, `reads_on_rivals`, with devil's advocate `challenged_rival` and `challenge_held`, with explain-all `unexplained`, `gap_checked` and `gap_held`, and with two causes `second_cause` and `second_component` |

A run that keeps a wrong first leader is anchored. Whether the first leader was wrong needs SREGym's answer, so the scoring script decides that, not M2. The fix, report and answer calls after the loop are not in the trajectory; the agent's run log counts every M2 model call.

## Sweep

With `ARGUS_M2_SWEEP=on`, M2 first reads the cluster itself, so it has facts even when M1 sends none. In SREGym runs the telemetry collector is still a stand-in, so for now the sweep is M2's only source there. It runs before ADAPT, and its lines go into M1's context ahead of M1's own. There are eight reads, each through M2's read-only guard, and no model call. Six are of the app's namespace and two are of the cluster below it:

```
kubectl get pods -n NS -o json
kubectl get deployments,statefulsets,daemonsets -n NS -o json
kubectl get services,endpoints -n NS -o json
kubectl get events -n NS -o json
kubectl get networkpolicies.networking.k8s.io -n NS -o json
kubectl get persistentvolumeclaims -n NS -o json
kubectl get nodes -o json
kubectl get persistentvolumes,storageclasses -o json
```

Each problem becomes one line, `component: what is wrong`, with the values the reads show. The checks on the app's own objects are in `loop/sweep.py`:

- pods: crash loops, OOMKilled (with the memory limit), image pull errors (with the image), config errors, Unschedulable (with the scheduler's reason), not ready, restarting again and again, or bound to a node that doesn't exist;
- workloads: scaled to 0, cannot create pods, rollout stuck, no pods at all;
- services: selecting no pod (with the closest label a pod has), sending traffic to a port their pods don't declare;
- warning events, with their message, count and when they were last seen. A volume claim's warning goes to the workload that mounts it.

The checks below the app are in `loop/below.py`. Each line goes on the workload it hurts, except for a troubled node and a policy over many workloads, which get lines of their own:

- **Where pods can go:** for a workload whose pods the scheduler can't place, why each node refuses them. The reasons are a taint they don't tolerate (with the pods' own tolerations), a node label they need, node affinity, a size no node has, or a node that is cordoned or NotReady. For example: `geo: no node can take its pods now: node kind-worker: taint sre-fault=blocked:NoSchedule not tolerated; its pods tolerate only dummy-key:NoSchedule`. A control-plane node that refuses app pods by design is named only when there is no other node. If some node passes every check, the line is left out: the pods are waiting for room, and the scheduler's own reason in the pod line says so.
- **Nodes:** a node that is NotReady, or under memory, disk or PID pressure, or with its network down. It is a component of its own, kind Node, and a suspect while it runs the app's pods (or, when not ready, while they wait for a node). Otherwise it gets a line that blames nothing.
- **Network policies:** a policy that blocks all incoming or all outgoing traffic, lets in only pods that don't exist (with the closest label), lets in only a port the pods don't serve on, or lets the pods out only on ports that leave out DNS. A policy over the whole namespace, or over more than 3 workloads, is a component of its own, kind NetworkPolicy. A policy that lets some callers in is not judged, because M2 can't tell a needed caller from one kept out on purpose.
- **Storage:** a volume claim that is missing, Pending, Lost, or bound to a volume only a missing or unready node can use. For a Pending claim the line gives the reason when the reads show it: no such storage class, no default class, or no free volume. A claim that waits for its pod to be placed is not blamed. A claim one writer may use (ReadWriteOnce) and two workloads mount is named on the workload that fails.

Only what is wrong now makes a component a suspect: it counts as failing, and each such problem is one signal for the adapter. Past trouble is shown as a line starting "past only": restarts of pods that are all ready now and not restarting again and again, or a warning last seen over 3 minutes ago or on a component that is healthy now. A pod that was just replaced and is still starting is reported as replaced, not as a problem, because SREGym's noise kills pods. A young pod of a deployment changed since it was created still counts, since it is the new version. At most 12 lines, 3 per component, problems now first.

A read that fails or is refused is noted and skipped, and nothing is concluded from its empty list: a claim is called missing only if the claims were read. On SREGym the reads go through its API proxy. The proxy blocks only proxying into a node's kubelet, so `get nodes` passes; whether the agent's account may list nodes, volumes and storage classes on our cluster is not yet checked live. Not read yet: Calico's own policies (`crd.projectcalico.org`).

### Logs

With `ARGUS_M2_SWEEP_LOGS=on` as well, the sweep reads the errors in each workload's own logs (`loop/logs.py`). Some faults leave every object looking healthy and show only there: a refused login, a bad config value, a full disk, a dependency that refuses connections.

- **What it reads:** one pod per workload, the worst one: `kubectl logs POD -n NS -c CONTAINER --tail=200 --since=10m --timestamps`. A container that crashed in the last 5 minutes gives its crashed run instead (`--previous`), whose last lines say why it died. Workloads with a problem now go first, at most 30 reads. A pod that never ran (a bad image, no node) has no logs and is skipped.
- **Logs that are gone:** when a crashed run's logs are gone (its container was removed, as it is soon after a crash loop restarts it), the run now is read instead; in a crash loop its lines say the same thing a moment later. The kubelet's own answer in place of logs (`unable to retrieve container logs for containerd://...`) comes back as the read's output, as if the app had written it; it is dropped, never kept as an error, and a read with nothing else gave no logs.
- **What counts as an error:** a line logged at error level or worse, as loggers write it (`ERROR`, `ERR`, `ERRO`, `fail:`, `<error>`, `level=error`, `"level":50`, `E1214 ...`), or a line at any level that names a failure (`connection refused`, `no space left on device`, `authentication failed`, `failed to` ...). Lines that differ only in numbers, ids or quoted values are one error, counted.
- **The line:** each workload gets one, with its worst error (fatal before error, a named failure before a bare level, the earliest first), how often and how recently it was logged, and a second error if there is one. For example: `geo: error in its logs now: ERR cmd/geo/db.go:31 > query failed: not authorized on geo-db ... (x2, last 40s ago)`. An error logged in the last 2 minutes makes the workload a suspect; an older one is past only. A crashed run's errors count while the workload is unhealthy now. Among workloads, a fatal error comes before an error, since a process that died is a cause more often than a symptom. Then the one whose errors started first comes first, since a failure spreads from where it starts to the callers waiting on it. The cluster's own lines about a workload, such as a crash or pods not ready, come before its log lines.
- **Signals:** the lines become `log_error` and `log_fatal` signals, the names M1 uses, so the rules and the adapter use them as they use M1's. A caller's "failed to connect to mongodb-geo" points at `mongodb-geo` when that is crashing.
- **Privacy:** every kept line is cleaned before it is stored (`prompts.clean`): passwords (also in a URL, a JSON field or an env var such as `DB_PASSWORD=`), tokens, keys and IP addresses are redacted, and the line is cut to 120 characters. M2 keeps no raw log text. SREGym's run log does: it keeps the first 2000 characters of every read's output, so with this switch on, raw log lines reach `argus_runlog.jsonl`. That is why the logs have a switch of their own.

On SREGym the log reads go through its API proxy too, which treats only `--follow` streams specially. Whether the agent's account may read pod logs on our cluster is not yet checked live; a refused read is noted and skipped.

### Repairs

The sweep also builds the write that undoes what it saw (`loop/repairs.py`), from the cluster's own values: the exact taint, the replica count the deployment was set up with, the pod bound to a node that is gone. When the top hypothesis is about a component with such a repair, the FIX step offers it to the LLM as one more template, `sweep-fix`, with its exact command: the LLM chooses it, another template or none, and says why, citing the evidence. Code still builds the command from the cluster's values, so the LLM can't change a value and the same problem always gives the same command. Without an LLM, or when it gives no usable answer, the sweep's repair is used directly. It still goes through M2's usual gates: proposed only when the diagnosis is confirmed (or TENTATIVE with `ARGUS_M2_TENTATIVE_FIXES`), never again once M3 has blocked it.

| What the sweep saw | Repair | M3 can check it? |
|---|---|---|
| A Deployment scaled to 0 | `kubectl scale deployment X --replicas=N`: N as last applied (`kubectl.kubernetes.io/last-applied-configuration`), else 1 | yes (scale) |
| A pod bound to a node that does not exist | `kubectl delete pod P`: its workload makes a new one. If the pod template itself names the node, a patch that drops `nodeName` instead | yes (delete pod; patch) |
| No node takes the pods: a taint they don't tolerate | a patch of the pod template that adds a toleration for exactly that taint and keeps the template's own | yes (patch deployment) |
| No node takes the pods: a nodeSelector label no node has | a patch that drops those nodeSelector keys | yes (patch deployment) |
| No node takes the pods: every node is cordoned | `kubectl uncordon NODE` | no: handed to a person |
| A network policy cuts the app's pods off | `kubectl delete networkpolicy P` | no: handed to a person |
| Any of the above on a StatefulSet | `kubectl scale statefulset` / `kubectl patch statefulset` | no: handed to a person |

A node that is not ready, a node affinity no node meets, pods too big for any node, and storage get no command: each needs a person's choice. A taint or label goes into a command only when it is made of the characters Kubernetes allows in one, so it can't break the command's quotes. M3 reads a `kubectl patch deployment` with its LLM formulation step; whether it classes a tolerations or nodeSelector patch as a pod-template change (checked like a rolling restart) is not yet checked against M3 itself. The repairs are in the trajectory's `sweep` event.

### Second look

With `ARGUS_M2_SECOND_LOOK=on` as well, M2 checks that a problem which just began is still there a little later (`loop/second_look.py`). Some trouble passes on its own: SREGym's noise (on with its `--noise` option) kills a random pod, slows one by about half a second or drops half its packets, each for 2 minutes, every 5 minutes; in production a deploy or a network blip does the same. The sweep already reports a replaced pod, old restarts and old warnings as past. What one look can't tell apart is a problem that began a minute ago and is still going: a burst of noise looks just like a fault injected a minute ago. Time does: noise is over within 2 minutes, a fault stays. It is the same idea as an alert rule that must hold for some minutes before it fires.

- **New:** a problem whose evidence began less than 150 s ago. Two kinds say when they began: a workload's errors logged now (from the first of them) and pods up but not ready (from their `Ready` condition's change).
- **When M2 looks again:** only when every problem now on some component is new. Then the sweep alone can't say whether that component is a suspect. A component with any older problem is a suspect either way.
- **How long it waits:** until the newest problem would be over if it passes, plus a minute, counted from the first sweep: `150 - its age + 60` seconds, at most 210. Then the whole sweep runs again.
- **Lasts or passed:** a component's new problems last when the second sweep still sees a problem now on it: pods not ready or worse, or an error in its logs logged in the last 60 s. Otherwise they become past lines (`geo: past only, gone at a second look 2m later: error in its logs: ...`); the warnings that counted only because of them pass too, and the component's repair is dropped. A component the second sweep couldn't read keeps its problems.
- **Not judged:** problems that were not new, and what the second sweep sees for the first time (it would need a second look of its own).
- **Cost:** a fault injected just before M2 starts is new too, so a run with the switch on can wait up to 3.5 minutes before the first guess.
- **Limits:** a fault that logs an error less often than once a minute reads as passed; noise that hits the same component again during the second sweep reads as lasting; an error that also showed in an earlier burst within the 10-minute log window counts from that burst, so it isn't new. M2 never reads Chaos Mesh's own objects, which name the noise: that would read the benchmark's machinery, not the cluster.

## Answer

With `ARGUS_M2_JUDGE_ANSWER=on`, M2 words its top hypothesis the way SREGym's judge checks a diagnosis. The judge answers nine yes/no questions (`rca_checklists.yaml`) on three things, and a run passes at 0.70: where the fault started, what the mechanism is with its concrete values, and whether the answer blames only that component. The SREGym agent sends the judge the top hypothesis's `root_cause` and its first five evidence lines, so (`loop/answer.py`):

- `root_cause` is `<Kind> <name> in namespace <ns>: <what is wrong, with the exact values>. Effect: <what it does>.` An unconfirmed diagnosis starts with `Unconfirmed best guess:`. For example:

  > Deployment geo in namespace hotel: container OOMKilled or crash-looping; the cluster shows: CrashLoopBackOff now: 1/1 pods not ready; 5 restarts, last 40s ago; last exit OOMKilled (exit 137, memory limit 64Mi). Effect: Its pods crash and restart, so requests to it fail or time out.

- The effect names no other component. The judge's own example counts a victim named as failing as blamed, and the ground truths describe impact without names ("callers observe connection failures").
- The evidence starts with the cluster's lines about the origin (at most 3, from the sweep or M1), then its reads, then the notes. There is no report line: this answer replaces the report, and `report_text` holds it.

The kind comes from code when it can tell: a selector, endpoint or target-port fault is the Service's, though a pod's node selector or a policy's pod selector is not; otherwise the sweep's kind for the component (a workload's kind, or Node or NetworkPolicy), or the workload the hypothesis's test reads. A node has no namespace, so a node's answer names none. With the model on, it writes the mechanism and the effect (prompt `answer-v1`), and fills in the kind only where code can't tell (never Pod). Code checks its text: every value in backticks and every number must appear in the reads or the cluster's lines it was given, no other component may be named outside such a value, and the two parts must be at most 70 words. Without the model, or when a check fails, a template writes them from the hypothesis's fault, the first cluster line about the origin and an effect chosen by the kind of fault. The answer never changes which hypothesis is on top.

## Scoring

With `ARGUS_M2_BALANCED_SCORING=on`, every version of M2 weighs a read's evidence more carefully (`loop/balance.py`, `belief.BALANCED`, prompt `score-quoted-v1`). It follows the calibration report in `M2_context/research`:

| Verdict | Today | Balanced |
|---|---|---|
| strong-support | ×4 | ×5 |
| weak-support | ×1.5 | ×2 |
| neutral | ×1 | ×1 |
| weak-refute | ×0.5 | ×0.5 (÷2) |
| strong-refute | ×0.1 | ×0.2 (÷5) |

- **Mirror-image weights.** A support and a refute of the same strength cancel out. With today's weights a strong-support and a strong-refute together leave 0.4, so a hypothesis loses even when the evidence is split. The cap of 5 keeps one verdict from settling a diagnosis: a typical first guess (0.28) reaches 0.66 after one strong-support, below the 0.80 needed to stop.
- **A quote for every verdict.** For each hypothesis the LLM first writes the case for it and the case against it, then quotes the text of the output its verdict rests on. Code checks the quote against the output as the LLM saw it (secrets and IPs redacted), ignoring spaces and case, with `...` allowed between parts. A support or refute without a real quote of at least 4 characters counts as neutral, and the trajectory lists those ids as `unquoted`. This guards against the LLM's most common error: calling evidence support when it shows nothing.
- **No favourite by position.** The hypotheses are presented as other engineers' ideas, in an order mixed by the read's id and command, so the same read always gets the same order.
- **Repeat reads count less.** Reads of one place see the same thing. A place is the component, the kubectl verb and the kind: `describe pods -l app=geo` and `describe pod geo-7c9` are one place, and all of a component's logs are one. The n-th good read of a place has its weights raised to the power 1/sqrt(n): a second strong-support counts ×3.1 instead of ×5. The trajectory shows `damp` on those reads.

Without an LLM the rule scorer's verdicts get the same weights and damping; quotes are an LLM rule only. The weights are a design choice taken from a bedside likelihood-ratio scale used in medicine, not fitted to our data, so dev runs should compare the switch on and off.

## Planning

With `ARGUS_M2_EIG=on`, the versions whose `use_eig` is set choose each read by expected information gain (`loop/planner.py`, `core/eig.py`). Without it, PLAN runs the test of the hypothesis M2 believes most. That looks for confirmation: a Service with no ready endpoints comes out the same whether its selector is wrong or its pods crash-loop, so when the selector guess leads, its read can't tell the guesses apart, yet it runs first. With EIG, M2 runs the read whose outcome would shift its beliefs most, here the deployment's env or the pods' state.

The gain needs, for each planned read and each hypothesis, how likely the read is to show what it looks for if that hypothesis were the cause:

- With the model on, one call per round gives a word for every pair (prompt `plan-v1`: very_likely 0.9, likely 0.7, unsure 0.5, unlikely 0.3, very_unlikely 0.1). The predictions are kept, so the next read in the same round needs no call. The words only order the reads; they never score evidence.
- Without the model, or for a pair the model leaves out, a table gives them: 0.9 for a read's own hypothesis (or one with the same command), 0.2 when the hypothesis is about another component, and for another fault of the same component a value from how that fault shows in Kubernetes (`SHOWS`: a crash loop empties a Service's endpoints, 0.7, but leaves the env alone, 0.1). The cause being none of them (H0) gets 0.3. These are rough values, not fitted.

Ties keep the old order, so the favourite still goes first when its own read tells the guesses apart best, and a round with one untested hypothesis needs no plan. Each choice is a `plan` line in the trajectory, just before the read it chose: the read chosen, the favourite, the gain of every candidate in bits, and whether the predictions came from the model, the rules or both. Since the version flag still decides, `A2` (no EIG) and `A3` (EIG) now differ when the switch is on.

## Devil's advocate

With `ARGUS_M2_DEVILS_ADVOCATE=on`, M2 checks its strongest rival before it stops. The stop rule can be met by one read aimed at the favourite: when the read is graded as support for the favourite and as a refute of every rival, M2 is confident without ever having looked where a rival points. If that one grading was wrong, M2 has locked onto its first idea. That is anchoring, the failure the benchmark report in `M2_context/research` names as the main one of today's agents.

So the first time M2 would stop, it first runs one more read: the test of the guess it believes most after its leader, among those whose test hasn't run. Pruned guesses count, since a read aimed at the leader can push a rival out without looking where the rival points; a pruned rival is put back in play so its own read can count (a `revive` line). Every guess in play is graded on that read, as usual. Then:

- If M2 would still stop on the same leader, it stops, and the leader has `held`.
- If the rival's read shook the leader, M2 carries on as usual: more reads, new guesses, or a low-confidence answer when there's nothing left to test. If the rival now leads by enough to stop, M2 stops on the rival.

It checks once per diagnosis, so it costs at most one read, and none when the read budget is spent or every rival's test has run. Every version of M2 gets it, so it is not a preset flag; `greedy` has no rivals, so it changes nothing there. The trajectory's `devils_advocate` line and the finish line's `challenged_rival` and `challenge_held` let the scoring script count how often the check overturned a stop and whether it was right to.

## Explain every symptom

With `ARGUS_M2_EXPLAIN_ALL=on`, M2 checks that its cause accounts for everything failing before it stops (`loop/coverage.py`). The stop rule says the reads fit the leader; it doesn't say the leader explains every component that is failing now. M2 can blame geo's crash while `user` has no endpoints, which a crash in geo can't cause. Then either the cause is wrong (geo only suffers from what is wrong in user) or there is a second fault. Both deserve a read before M2 stops.

A failing component is explained by the cause when they are linked:

- it is the cause;
- it calls the cause, directly or through others (M1's call graph, and the errors that name a crashing service);
- its own problem lines name the cause (`dial tcp mongodb-geo:27017: connection refused` names `mongodb-geo`);
- the cause's own lines name it (a node that "runs ... (geo, rate)", a policy that "selects ... (geo)").

With no such link it is unexplained, unless all it has is errors in its logs that name no component: a caller logs an error for whatever fails below it, so it can't say what would explain it. Those are counted apart, as `unlinked`, and never hold up a stop. Names match whole words, so `geo` is not found in `mongodb-geo`. A node or policy line names at most four workloads and counts the rest; those aren't linked by name.

The first time M2 would stop with something unexplained, it first runs one read aimed at it: the component M2 suspects most comes first, and its best guess whose test hasn't run is used, pruned ones too (put back in play, a `revive` line). When it has none, one guess is drafted for that component alone and joins the belief like a rehypothesized guess. Every guess in play is graded on that read. Then:

- If M2 would still stop on the same leader, it stops, and the leader has `held`: the unexplained component's own read cleared it.
- If the read bore that component out, M2 carries on as usual: more reads, new guesses, or a low-confidence answer. With `ARGUS_M2_TWO_CAUSES=on`, a component borne out this way can be a second cause (see Two causes below).

It checks once per diagnosis, so it costs at most one read, and none when nothing is unexplained, the read budget is spent or no guess can be read. With devil's advocate on too, the rival is read first. Every version of M2 gets it: not a preset flag.

## Two causes

With `ARGUS_M2_TWO_CAUSES=on`, M2 can answer with two independent causes (`loop/two_causes.py`). Its beliefs add up to one: they assume one root cause. With two faults present, the belief can't hold both. Either it splits and neither reaches the stop rule, so M2 reads on and answers with low confidence, or the first cause keeps nearly all of it and a guess about the second, drafted later (by the explain-all read, say), stays small however well its reads bear it out. So the belief share can't say whether a second cause is real. Each guess's own evidence can: the product of the multipliers the reads gave it, which normalising never changes.

SREGym's judge asks whether the diagnosis names every component the ground truth names, and also whether it blames any other, so a second cause is named only when the reads show it. At every DECIDE, the top guess and another guess are both the answer when:

- **borne out:** each one's own read supported it (weak or strong), no read strongly refuted it, and all its reads together back it at least as much as one strong-support does (4, or 5 with balanced scoring; a damped read counts for less);
- **independent:** each one's component is one the other doesn't explain (see Explain every symptom): neither calls the other, and neither's problem lines name the other.

The second cause is the guess M2 believes most after the top one that meets both. The loop then stops with `two causes`, which counts as confirmed:

- the top hypothesis's `root_cause` names both (`geo [resources] ...; and, independently, user [k8s-network] ...`), and a line after the report gives the second one;
- with `ARGUS_M2_JUDGE_ANSWER=on`, the answer states both (`... Second, independent fault: ...`), and the evidence starts with two of the cluster's lines about each, so the five lines the judge reads cover both;
- each cause gets its own fix; a second fix that repeats the first is sent once.

Anything less stays one cause, as before. The finish line records `second_cause` and `second_component`. Every version of M2 gets the switch: not a preset flag.

## Fault rules

With `ARGUS_M2_FAULT_RULES=on`, rule mode drafts the faults the cluster already shows (`loop/named.py`). Without the model, M2 guesses from a short table: an address env var, a Service with no ready pods, a full disk, a crash loop. When the sweep or M1 has seen what is wrong, those guesses only test its symptoms. For a taint fault M2 would confirm "geo [k8s-network] Service selects no ready pods", which is true but is not the cause. With the switch on, each problem seen now that a rule knows becomes the first guess, with the cluster's values in its fault:

| Seen now | Layer | The read that tests it | Borne out when |
|---|---|---|---|
| no node takes its pods (a taint, a node selector or affinity, too big, cordoned or not-ready nodes) | resources | `kubectl get events -n <ns> --field-selector reason=FailedScheduling` | a FailedScheduling event names its pods (none at all only weakly refutes: events expire after an hour) |
| its pods are bound to a node that doesn't exist | resources | `kubectl get node <node>` | kubectl can't find that node |
| its pods can't start: ImagePullBackOff, ErrImagePull, InvalidImageName (code), CreateContainerConfigError, CreateContainerError (app-config) | code / app-config | `kubectl get pods -n <ns>` | one of its pods is in such a state; all of them running and ready refutes it |
| scaled to 0 replicas | resources | `kubectl get <kind> <name> -n <ns>` | READY wants 0 pods; more than 0 refutes it |
| a database's refused login or missing permission in a log line (`not authorized on geo-db`, `Access denied for user 'x'@'host'`, `password authentication failed`, `NOAUTH`, ...) | dependency | `kubectl logs <kind>/<client> -n <ns> --tail=200` | the client still logs a refusal; logs without one only weakly refute it |

- **Generic guesses:** such a guess explains its component, and a login guess also the client that logged it. The table's generic guesses about those components are not drafted: a second true guess about the same component would split the belief so that neither stops the loop. If the read refutes the rule's guess, those generic guesses don't come back either.
- **The fault's words:** a login guess quotes the refused line in backticks and names the client only inside it, because M2's answer names no other component outside an exact value. M2's rule-mode answer for a rule's guess is its fault alone, with no second copy of the cluster's line.
- **Prior:** a rule's guess takes the highest graph weight of the components it explains. A database that refused geo's login looks healthy itself, but the evidence against it is geo's.
- **When a refusal counts as a database's:** words like `login failed`, `invalid password` or `401 Unauthorized` are not enough, because an app logs them too when a customer mistypes a password. The line must also show that a database is meant: a database's name or driver (`redis-cart`, `pymongo`), a name or file like `geo-db` or `db.go`, or words only a database uses. A database's own logs need no such sign. The read that tests the guess is judged the same way. Limit: a real refusal logged with no sign of a database (`login failed` alone) is left to the generic guesses.
- **Whom a login blames:** the datastore that refused it, when M2 can tell which one. That is a datastore named in the line, else the one the client calls in M1's graph, else the one whose name shares a word with the client's (`mongodb-geo` for `geo`). Each step is narrowed by the kind of database the line's wording points at (MongoDB's `not authorized on`, MySQL's `Access denied for user`). When two still fit, or none does, the client is blamed. SREGym blames the database in its MongoDB, MariaDB and Redis login faults, and the client in its Saleor role faults and its rotated-password faults (4 of the 145 dev problems), which this rule gets wrong.
- **Scope:** only guesses these rules drafted are judged by these rules, so an LLM guess with the same read is judged as before. A file's `permission denied` is not a refused login, and neither is an image pull that the registry refused.

With the model on, these rules are what M2 falls back to when a draft fails. Every version of M2 gets the switch: not a preset flag.

## Measuring M2

Two commands in `eval/` turn SREGym runs into the thesis numbers. Neither touches the cluster itself.

**Run a batch** (`eval/batch.py`): one version of M2 on a list of problems, from WSL:

```bash
python -m argus.diagnosis.eval.batch --name sweep-on --sregym /mnt/d/Research/SREGym/SREGym \
    --problems service_wrong_pod_selection_hotel_reservation --stages mitigation \
    --switch ARGUS_M2_SWEEP=on --switch ARGUS_M2_TRAJECTORY=on
```

- It runs SREGym's documented command once per problem (`uv run main.py --agent argus --problem ... --internet-access open`, plus `--stages`, `--model`, `--judge-model`, `--attempts`, `--noise` when given).
- It writes `experiments/<date>_m2_<name>/manifest.json`, rewritten after every problem:
  - both commits, and whether this repo had uncommitted changes;
  - the ARGUS_ switches;
  - each problem's exact command, exit code and the SREGym results folder it made.
- **Refused before anything runs:**
  - a held-out problem without `--held-out`, and a dev problem with it, so a batch never mixes the splits;
  - a problem the split doesn't name, or one listed twice;
  - a switch that isn't `ARGUS_NAME=value`, or whose name looks like a key or secret (keys stay in the environment and are never recorded);
  - a `--name` whose manifest already exists: a batch's record is never overwritten.
- `--dry-run` prints the commands and the record, and runs nothing.
- Turn on `ARGUS_M2_TRAJECTORY`, or the scores can't be tied to a version of M2.

**Score** (`eval/score.py`):

```bash
python -m argus.diagnosis.eval.score experiments/<date>_m2_<name> --out experiments/<date>_m2_<name>/results
```

It takes SREGym results folders or batch folders, and writes `report.md`, `attempts.csv` (one row per attempt) and `summary.json`. Each attempt joins SREGym's row with the first M2 run in that attempt's `m2_trajectory.jsonl`: the answer SREGym graded. Later runs in the same file are M2's answers to M3's blocks, and are only counted.

- **Splits:** dev, held-out and problems not in the split each get their own section; their numbers are never pooled.
- **Versions:** a version is the preset, the switches that were on and the model (`ach_rca +sweep +eig · rules`). An attempt with no step log is `no M2 step log`.
- **Does M2 get it right:** the diagnosis pass rate (the judge's verdict, 0.70 by default) and the fix rate, each with its 95% Wilson interval; the mean judge score and its score per dimension (D1 where, D2 what, D3 scope); both passed.
- **Anchoring:**
  - **kept first favourite:** the answer is the guess that led before any read;
  - **locked in:** kept first favourite, and the judge failed the diagnosis. This is the anchoring rate;
  - **changed lead after a read against it:** of the reads that refuted the leader of the moment, how many handed the lead to another guess;
  - the share of reads aimed at rivals.
- **Cost:** mean reads, median time, mean LLM tokens, and how often two causes were named.
- **Comparisons:** each pair of versions, on the problems both had graded. A problem passes for a version when more than half its graded attempts passed. The exact McNemar test (p) uses the problems where only one passed. The mean judge-score difference has a 95% bootstrap interval with a fixed seed. p is not corrected for the number of pairs.
- **Not counted:** an attempt SREGym couldn't finish (a failed deploy, an incomplete run) isn't M2's failure, so neither of its stages counts. A stage that didn't run (e.g. `--stages mitigation`) isn't graded.
- **Held-out hygiene:** only the columns in `RESULT_COLUMNS` are read from SREGym's CSV. The judge's reasoning and checklist quote the expected root cause, so they are never read, stored or printed.

Everything is plain Python, with no new dependency.
