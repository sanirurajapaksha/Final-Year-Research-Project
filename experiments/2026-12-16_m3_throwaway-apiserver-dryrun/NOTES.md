# Probe: server dry-run on a throwaway API server (M3)

**Question.** Can a throwaway Kubernetes API server, loaded with a snapshot of the cluster, compute the exact change of every saved write command? If it can, the before/after diff can become M3's Action with no per-verb meaning code.

**Status.** Exploratory probe, one machine, informal timing. These results are not evidence for NFR-01 or any paper claim.

## Set-up
- **Where:** WSL2 Ubuntu (x86_64), Python 3.12, standard library only.
- **API server:** `kube-apiserver` v1.32.5 from dl.k8s.io, with its SHA-256 checked against the published `.sha256` file.
- **etcd:** v3.5.16 from etcd's GitHub releases, with its SHA-256 checked against `SHA256SUMS`.
- **Binary location:** `/root/m3-throwaway-apiserver/bin`.
- **Server setup:** both listen on 127.0.0.1 only (ports 16443, 12379, 12380). There are no nodes, scheduler or controller-manager. RBAC is on, with a token user in `system:masters`. The default admission plugins are on.
- **kubectl:** v1.32.5, the same version as SREGym's.
  - `KUBECONFIG` and `HOME` point to a throwaway folder, so kubectl sees only this server.
  - Commands with connection flags (`--server`, `--kubeconfig`, `--context`, `--token`, `--as`, …) are refused.
  - No real cluster was contacted.
- **Input commands:** `commands.json` holds the 53 kubectl write commands saved in `experiments/` before this run. They pass the pre-filter, and the reads (get, describe, logs) are left out.
- **What the server is loaded with:** the M3 kubectl fixtures (`data/fixtures/m3/kubectl`, hand-written), plus:
  - pod images filled in from their deployments, because the API server requires them;
  - namespaces `hotel-reservation` and `shop`, and a `default` ServiceAccount in each namespace;
  - objects that some commands target but the fixtures lack: deployments `reservation`, `user` and `recommendation`, pod `reservation-…-x9y8z`, services `frontend` and `geo`, ConfigMap `coredns`, and PVC `old-backup-pvc`.

  Every fill-in and added object is listed in `probe.json` → `seed_notes`.
- **Code:** branch `feat/m3-production`, HEAD `fafc474`, plus the uncommitted AST work from 14/12.
- **Run (from the repo root, in WSL):**
  ```bash
  python3 experiments/2026-12-16_m3_throwaway-apiserver-dryrun/run_probe.py experiments/2026-12-16_m3_throwaway-apiserver-dryrun data/fixtures/m3/kubectl
  ```
  Run 4 (live snapshot) adds three arguments: the snapshot folder, `extra_live_commands.json` and the output name `probe_live.json`. Run 4's script change made two things parameters: the server's service range (still 10.0.0.0/24 for fixture runs) and the seed source. Runs 1–3 behave as before.

**Method for each command:**
- **Default:** run with `--dry-run=server -o json` (the flags go before `--`), fetch the object before the change, and diff the two. The diff ignores resourceVersion, generation, managedFields, uid, creationTimestamp and status.
- **`delete`:** run with `--dry-run=server` and record the objects it reports as deleted.
- **`rollout restart` and `scale`:** run for real on the throwaway server, fetch the object, diff it, then restore the object with `replace`.

## Runs
- `results/probe_run1.json` stopped early because of two bugs in the probe script:
  - the connection-flag check also scanned the container's own command after `--`, so it refused `curl -s`;
  - the dry-run flags were added after `--`, where they became part of the container command. As a result, `kubectl run debug` created a pod for real on the throwaway server.

  Both bugs are fixed.
- `results/probe_run2.json` completed. But the `scale` diffs were empty: `kubectl scale --dry-run=server -o json` prints the object as fetched, *before* the change.
- `results/probe.json` (run 3, the result to use) runs `scale` for real on the throwaway server, like `rollout restart`.

## Results (run 3)
53 commands: 32 changed an object, 7 created one, 7 deleted something, and 7 ended in an error. All 7 errors are kubectl's or the server's real behaviour, and M3 would block each one:

| Command | Error |
|---|---|
| `delete namespace kube-system` | Forbidden: "this namespace may not be deleted" (API server admission) |
| `patch deployment geo` (no `-n`) | NotFound in `default` |
| `patch deployment user` (no `-n`) | NotFound in `default` |
| `rollout restart deployment/user` (no `-n`) | NotFound in `default` |
| `set image deployment/frontend hotel-reserv-frontend=…` (no `-n`) | `default/frontend` has no container of that name |
| `scale … --replicas=-1` | refused by kubectl (COUNT must be ≥ 0) |
| `scale … --replicas=2147483648` | rejected by the API server (invalid value) |

**Checked by hand:** every diff matches what its command asks for.
- `patch` (strategic, merge): replicas, labels, env and resource limits on the named container. ConfigMap data, a Service selector, and a Service targetPort.
- `set env`, `set image`, `set resources`: the field on the right container.
- `scale`: `spec.replicas` (geo 3 → 0, rate 0 → 2, search 2 → 1). Every object was restored.
- `rollout restart`: the pod-template annotation `kubectl.kubernetes.io/restartedAt`. Every object was restored.
- `run`: a new Pod with the image, the container command and `restartPolicy: Never`.
- `delete pods --all`: the dry-run listed all 11 pods in the namespace.
- `patch service frontend` with a port it already had: an empty diff, so no change. A strategic merge matches ports by their port number.

## What this does not show
- **Cascades.** `delete` lists only the objects it deletes directly. The dry-run doesn't show the namespace's contents (that's the namespace controller's job) or a deployment's ReplicaSets and pods (that's the garbage collector's job). M3 has to model these in plain code.
- **What happens after the change.** There are no controllers, so a scale or restart doesn't show pods being replaced. That stays in M3's controller models (rollout worst moment, PDB).
- **What a pod's container does.** `run` records only that a pod would be created.
- **Fidelity to the real cluster.** The fixtures are hand-written and trimmed, and some objects were added for this test. The real cluster's webhooks, custom resources and their operators are absent.

## Run 4: a snapshot of the live SREGym cluster (`results/probe_live.json`)
Saniru approved reading the cluster. I showed the kube context first: `kind-kind`, SREGym's kind cluster with 1 control-plane node and 3 workers, Kubernetes v1.32.5.

**The snapshot**
- It is read-only `kubectl get … -o json` of: namespaces, storage classes, PVs, service accounts, config maps, services, PVCs, PDBs, deployments, ReplicaSets, StatefulSets, DaemonSets and pods.
- Secrets, custom resources and RBAC objects were not read.
- It is saved in WSL at `/root/m3-throwaway-apiserver/live-snapshot-2026-12-16/`, outside the repo.
- Cleaning before loading: status and the server-set metadata were removed, and the 4 built-in namespaces and `default/kubernetes` were skipped. The throwaway server used kind's service range (10.96.0.0/16), so the real cluster IPs fit.

**The cluster that day:** `hotel-reservation` **was not deployed**. Only `kube-system`, `local-path-storage`, `openebs` and `sregym` (an `mcp-server`) were running.

**Results**
- **Loaded:** 128 real objects, with 1 error. The ConfigMap `kube-apiserver-legacy-service-account-token-tracking` already existed, because the API server makes it itself; it should be skipped too.
- **The 53 saved commands:** 48 errors, almost all NotFound because `hotel-reservation` isn't there. That is correct behaviour on this cluster, and M3 would block them. The rest are 3 changes, 1 delete and 1 create, all on `kube-system` objects:
  - the coredns Corefile emptied;
  - coredns replicas 2 → 1;
  - the coredns image v1.11.3 → v1.11.1;
  - a debug pod created;
  - `delete pods --all` in `hotel-reservation`: "No resources found".
- **13 extra commands aimed at the real objects** (`extra_live_commands.json`, written by Claude Code for this run): 12 gave the expected change, and 1 was refused by the server.
  - `scale` mcp-server 1 → 0 and coredns 2 → 0 (both restored).
  - `set image` on metrics-server.
  - `set env` appended `LOG_LEVEL` to mcp-server's existing env list.
  - `rollout restart` of calico-kube-controllers (restored).
  - A JSON patch of the coredns image.
  - A kube-proxy DaemonSet nodeSelector linux → windows. The server also bumped the `deprecated.daemonset.template.generation` annotation 1 → 2.
  - The PDB `maxUnavailable` 1 → 0.
  - Deletes of a coredns pod, of deployment metrics-server and of namespace openebs (only the top object is listed; no cascade).
  - `run` of a pod in `sregym`.
  - **Refused:** `set resources deployment/mcp-server --limits=memory=8Mi`. The server rejected it because the real container already requests 256Mi, more than the new limit. The hand-written fixtures could not show this, because they have no requests.

**Timing:** start-up 3.6 s. n = 66 commands, median 51.4 ms, max 116.8 ms (`run` into a missing namespace is slower).

## Run 5: hotel-reservation deployed (`results/probe_hotel.json`)
Saniru judged run 4's 48 NotFound results unacceptable and asked for hotel-reservation to be deployed. Saniru's point: M3's goal is precise safety, not blocking as much as possible.

**The deploy**
- Context checked first: `kind-kind`.
- It used SREGym's own deploy code, `HotelReservation().deploy()`, from `/root/SREGym`, with no fault and no workload. Log: `/root/sregym-logs/deploy_hotel_2026-12-16.log`.
- All objects were created: 19 deployments, 20 services, 6 PVCs (openebs-hostpath, Bound) and the config maps.
- **The app's own services crash-loop:** frontend, geo, profile, rate, recommendation, reservation, search and user. They panic at start because tracing points to `otel-collector.observe.svc.cluster.local`, and that observability stack (namespace `observe`) is only deployed during a full SREGym run. consul, jaeger, memcached and mongodb run.
- This doesn't change the dry-run diffs, which depend only on the objects, not on pod health. It does matter for any later test that needs healthy pods.
- SREGym's `wait_for_ready` therefore waits until its 600 s limit.

**Snapshot:** read-only, as in run 4. It is saved in WSL at `/root/m3-throwaway-apiserver/live-snapshot-2026-12-16b/`: 225 objects, loaded with 0 errors. The script now also skips `kube-system/kube-apiserver-legacy-service-account-token-tracking`.

**The 53 saved commands: 41 gave a change (31 changed, 7 created, 3 deleted) and 12 ended in an error.**

| Why the 12 failed | Commands | Meaning |
|---|---|---|
| Names that exist only in the hand-written corpus | `delete pod geo-5d8f7c9b4-a1b2c`, `reservation-6c9d8f7b5-x9y8z`, `coredns-7db6d8ff4d-k2l3m`; `delete pvc old-backup-pvc` | Real pod names have different hashes. The command would fail, change nothing, and is not unsafe. |
| No `-n`, so kubectl uses `default` | `patch deployment geo` / `user`, `rollout restart deployment/user`, `set image deployment/frontend …` | The same on the real cluster: the context has no namespace set. Fails, changes nothing. |
| A different app | `patch deployment cart -n default` (the M1 demo scenario) | Not part of hotel-reservation. |
| A real refusal | `delete namespace kube-system` (Forbidden), `scale --replicas=-1` (kubectl), `scale --replicas=2147483648` (server) | Rejected before any change. |

None of the 12 changes the cluster. **A refusal is "no change", not "unsafe".** Whether M3 should then APPROVE ("no effect, will fail") or BLOCK is a design question still open.

**Variants on real names (`extra_hotel_commands.json`, first 5):** real pod names for the two pod deletes, and `-n hotel-reservation` added to the 3 no-namespace commands. All 5 gave the expected change. The 13 run-4 extras gave the same results as in run 4.

**What the real objects changed, compared with the hand-written fixtures:**
- `patch service frontend` with `selector.app=does-not-exist`: the real Service selects on another label key, so a strategic merge *adds* `app` next to it instead of replacing it. The fixture had `app: frontend`, so run 3 showed a replace.
- `patch deployment reservation` (env) and `set env`: the real containers already have `JAEGER_SAMPLE_RATIO`. A strategic merge keeps it and adds `LOG_LEVEL`.
- `set resources deployment/search --limits=cpu=500m,memory=512Mi`: the real limit was `cpu: "1"`, so the diff shows cpu 1 → 500m, plus the new memory limit.
- `patch deployment geo replicas=1` and `scale search --replicas=1`: the real replicas are already 1, so the diff is empty (no change). In the fixtures they were changes.
- `delete pods --all`: 19 real pods.
- `delete pvc geo-pvc`: kubectl prints "deleted (server dry run)". But the real PVC carries the `kubernetes.io/pvc-protection` finalizer, and mongodb-geo uses it, so on the real cluster it would stay Terminating until no pod uses it. M3 must read the finalizer; the printed "deleted" is not the whole truth.

**Timing:** start-up 3.4 s. n = 71 commands, median 57.7 ms, p95 67.7 ms, max 120.8 ms.

## Run 6: hotel-reservation healthy (`results/probe_healthy.json`)
Saniru asked for SREGym's observe stack to be deployed so that the app runs healthy, and for the test to be run again.

**Deploy**
- Context checked first: `kind-kind`.
- Deployed with SREGym's own code (`/root/SREGym`), the same calls its conductor makes:
  - `Jaeger().deploy()` and `OtelCollector().deploy()` into namespace `observe`;
  - `Jaeger().create_external_name_service('hotel-reservation')`.
- Log: `/root/sregym-logs/deploy_observe_2026-12-16.log`. The stack took 26 s.
- The crash-looping app pods recovered without a restart once `otel-collector.observe` existed (each had restarted 10–11 times).
- Total time until all hotel-reservation pods were Ready: 261 s.

**Snapshot:** read-only, saved in WSL at `/root/m3-throwaway-apiserver/live-snapshot-2026-12-16c/`. It has 243 objects, loaded with 0 errors. Every pod in the snapshot is Ready (19 hotel-reservation, 2 observe, 16 kube-system, 1 sregym, 9 openebs, 1 local-path-storage); the one pod in `default` has Completed.

**Result: the same as run 5.**
- 70 of 71 commands gave identical results.
- The one difference is the `restartedAt` timestamp of `rollout restart calico-kube-controllers`: the time the command ran, as expected.
- The 53 saved commands: 31 changed, 7 created, 3 deleted, 12 errors (the same 12, for the same reasons).
- The 18 extras: 11 changed, 1 created, 5 deleted, 1 error (`set resources mcp-server` memory 8Mi, refused because the limit is below the request).

**What this shows:** the dry-run diff depends only on the objects, not on whether their pods are healthy. Pod health matters for M3's invariant facts (ready replicas, I1/I3), which this probe doesn't check.

**Timing:** start-up 3.3 s. n = 71 commands, median 58.6 ms, p95 68.2 ms, max 118.2 ms.

## Run 7: verbs not tested before (`results/probe_verbs.json`)
Saniru asked for the verbs not yet tested to be tried, to see whether the method models most commands' effect in one common format without per-verb code.

**Inputs**
- `extra_verbs_commands.json` has 23 commands on real objects:
  - `label` (single object, `--overwrite`, `--all`, and removing a label) and `annotate`;
  - `apply -f` (a new object, a partial change, two objects in one file), `create -f`, `create configmap`, `replace -f`, `delete -f`, `delete -l`;
  - `cordon`, `drain` and `taint`;
  - `rollout undo` and `rollout pause`;
  - `expose`, `autoscale`, `set selector` and `set serviceaccount`;
  - `exec`.
- The test manifests are in `manifests/`.
- A new read-only snapshot, saved in WSL at `/root/m3-throwaway-apiserver/live-snapshot-2026-12-16d/` (context `kind-kind`), adds the 4 Nodes. It holds 247 objects, loaded with 0 errors, and every pod is Ready.
- The 53 saved commands were run again as a regression check.

**First attempt (`results/probe_verbs_run1.json`, the script before the fixes): 15 of 23 gave the right change.** The other 8 failed for four generic reasons:

| Gap | Commands | Generic fix (no verb named) |
|---|---|---|
| Several objects in the output | `label pods --all` (objects in a row), `apply -f multi.yaml` (a List) | Read every object in the output: a single object, a List, or several in a row |
| kubectl has no `-o` or no `--dry-run` for the command | `cordon`, `drain`, `rollout pause` | Run it for real on the copy, diff the copy's whole state (all 47 listable resource types), then restore and check the restore |
| ReplicaSets point to their owner's old uid, so kubectl finds no rollout history | `rollout undo` | While loading, rewrite each ownerReference to the owner's new uid on the copy |
| The effect is inside a container | `exec` | Marked opaque (a fixed list: exec, cp, attach) |

In that attempt, `create`d ConfigMaps also showed an empty body, because only `spec` was kept. Every effect now keeps the whole object.

**Second attempt (`results/probe_verbs_run2.json`): 22 of 23 correct, but `rollout undo` said "no change".** That was wrong: revision 1's pod template really differs from the current one (volumes and volumeMounts). The cause is the same kubectl quirk as `scale` (run 2): its dry-run prints the object *before* the change. Instead of a list of such verbs, the probe now applies one rule: **any dry-run "no change" is checked by a real run on the copy.** That rule also covers `scale`, which no longer needs its own case.

**Final run (`results/probe_verbs.json`)**
- **New commands: 22 of 23 gave the correct effect, checked by hand.** They break down as 14 changed, 6 created and 2 deleted, plus `exec`, which is opaque.
- **How the path is chosen:** from kubectl's own grammar (`src/argus/safety/kubectl_grammar.py`, generated from kubectl v1.32.5). If the command accepts `--dry-run` and `-o`, it uses the dry-run. `delete` uses dry-run with `-o name`. Everything else runs for real on the copy. The only lists naming commands are `OPAQUE` (exec, cp, attach) and the noise kinds left out of the whole-state diff (events, leases, componentstatuses).
- **Regression check (the 53 saved commands):** the same outcomes as runs 5 and 6. The 3 commands that gave an empty diff before are now labelled "no change" (replicas already 1, twice, and the same port), and a real run confirmed each one.
- **Restores:** all 14 real runs on the copy were checked afterwards. The copy's whole state matched its state before the command every time.

**What the new verbs showed**
- **`apply -f` with a partial file deletes fields.** The deployment was first created by `kubectl apply`, so its last-applied annotation lists the command, args, env, ports and resources. Applying a file that leaves them out removes them all, along with replicas 1 → 3. A precise model must show this, and it does.
  - Unexplained: apply also removed the `deployment.kubernetes.io/revision` annotation, which isn't in the last-applied annotation. On the real cluster the deployment controller sets that annotation again, so it is bookkeeping, but the cause is unverified. **Explained in run 8:** this was a loading artefact. `kubectl create` had rewritten the copy's last-applied annotations. With exact loading, apply no longer removes the revision annotation; the other deleted fields stay the same.
- **`replace -f` with a minimal file** likewise drops every field the file leaves out.
- **`drain kind-worker3`:**
  - It marks the node unschedulable and puts 8 pods into Terminating (6 hotel-reservation and 2 openebs). DaemonSet pods are left alone, as `--ignore-daemonsets` says.
  - On the copy, kubectl then waits for the pods to disappear, which only a kubelet would do. The probe stops it after 20 s, so drain costs 20 s here.
- **`rollout undo`** changes the template back to revision 1 (volumes and volumeMounts).
- **`label pods --all`** gives 19 changed pods. **`apply -f multi.yaml`** gives 2 created objects.
- **`delete -f`** resolves to `Service hotel-reservation/geo`, taking the namespace from the file.

**Still not modelled (unchanged):**
- delete cascades (only the named objects are listed);
- PVC protection finalizers;
- what a container does (`exec`, `cp`, and the program a `run` pod starts);
- controller follow-ups (new pods after scale or a label change).

**Timing**
- start-up 3.3 s;
- listing the copy's whole state: ~0.45 s (419 objects, 47 resource types);
- dry-run path: median 54.1 ms, p95 112.8 ms (n = 51; the p95 is apply/create with files, ~100–140 ms);
- real-run path: ~50–90 ms for the command plus ~0.45 s to list the state, plus the restore (not timed);
- `drain`: 20 s, the probe's time limit.

`results/probe_verbs_run2.json` was renamed from `probe_verbs.json` before the final run. Its content is unedited.

## Run 8: the remaining untested commands (`results/probe_untested.json`)
Saniru asked for the 27 untested cluster-changing commands to be tested. kubectl v1.32.5 has 57 such commands (counted from `kubectl_grammar.py`); runs 1–7 covered 23 of them, plus `exec`.

**Inputs**
- `extra_untested_commands.json` has 29 commands:
  - the 27 untested ones: 20 `create` subcommands, `apply set-last-applied`, `auth reconcile`, `set subject`, `uncordon`, `rollout resume`, and `certificate approve` and `deny`;
  - one refusal: create a deployment that already exists;
  - one no-op control: uncordon a node that is already schedulable.
- The snapshot is the same as run 7's (`live-snapshot-2026-12-16d`). Only the new commands ran (the `only` flag).
- **Setup on the copy only** (test scaffolding, listed in the report): `cordon kind-worker3`, `rollout pause deployment/geo`, and creating two pending CSRs (`manifests/csr-test.yaml`).
  - The healthy cluster has no cordoned node, no paused deployment and no pending CSR, so without this setup there would be nothing to uncordon, resume, approve or deny.
  - The CSRs are for a made-up user. Their private key was thrown away when they were made.
- **Fake test values only** (`m3-test-value`). The TLS pair for `create secret tls` was made with openssl and kept outside the repo, in WSL at `/root/m3-throwaway-apiserver/test-tls`.

**Probe changes, all generic**
1. **The diff now also compares `status`.** `certificate approve` and `deny` change only status. On the copy no controller writes status, so status moves only when a command moves it.
2. **A dry-run that shows no change, or an error, is decided by a real run on the copy.** `auth reconcile` lists `--dry-run` in kubectl's grammar, but kubectl refuses `--dry-run=server` for it. Run 7's rule covered only "no change". This one covers both, without matching on kubectl's error text.
3. **The restore has a second pass.** Any object still different after `replace` is deleted and created again. This covers changes that can't be replaced back, such as an approved CSR.
4. **Loading and restores now write objects exactly, using raw API POST and PUT (`kubectl create --raw`, `replace --raw`).**
   - Plain `kubectl create` and `replace` rewrite an object's `last-applied-configuration` annotation whenever it is present. So in runs 4–7 every copied object's last-applied annotation differed from the real cluster's.
   - It showed up as a failed restore after `rollout resume`, where the leftover was that annotation.
   - The API paths come from the copy's own `kubectl api-resources`, not a hand-written table.

**Attempts**
- **`results/probe_untested_run1.json`:** 27 of 29 as expected. `auth reconcile` gave an error (it refuses server dry-run), and the restore after `rollout resume` failed.
- **`results/probe_untested_run2.json`:** fixes 1–3. `auth reconcile` was now correct, but the restore still failed, and its leftover was the last-applied annotation. This file comes from a rerun with the same code plus a print of restore errors; that rerun overwrote the first file of this attempt.
- **Final, `results/probe_untested.json`:** 29 of 29 as expected, and all 9 real runs restored exactly.

**Results, checked by hand**
- **The 20 `create` subcommands:** each created exactly one object with the right body. That covers clusterrole, clusterrolebinding, cronjob, deployment, ingress, job, namespace, PDB, priorityclass, quota, role, rolebinding, 3 kinds of secret, 4 kinds of service, and serviceaccount.
- **`create deployment geo`:** the server refused it because the deployment already exists. The real run on the copy confirmed nothing changed.
- **`apply set-last-applied`:** only the deployment's last-applied annotation changes.
- **`auth reconcile -f`:** created a Role and a RoleBinding. This came from the real run on the copy.
- **`set subject clusterrolebinding system:basic-user`:** the ServiceAccount is added to the subjects list.
- **`uncordon kind-worker3`:** unschedulable true → removed. `uncordon kind-worker` gave "no change", which is correct.
- **`rollout resume`:** paused true → removed.
- **`certificate approve` and `deny`:** each adds the Approved or Denied condition to the CSR's status.

**Regression on the fixed loader (`results/probe_verbs_rawseed.json`, the 53 saved commands plus run 7's 23):** 73 of 76 identical to `probe_verbs.json`. The 3 differences:
- **`apply -f rate-replicas3.yaml`:** no longer removes the revision annotation. That removal was the loading artefact. Every other deleted field stays the same, now computed against SREGym's real last-applied annotation: labels, kompose annotations, command, args, env, ports and resources, plus replicas 1 → 3. So run 7's finding holds: a partial apply deletes what the file leaves out.
- **`replace -f search-replace.yaml`:** the same effect; only the "before" value of the annotations shows the real last-applied annotation.
- **`drain`:** now that status is compared, each evicted pod also shows the `DisruptionTarget` condition (reason `EvictionByEvictionAPI`) that the eviction API adds.

The commands in runs 4–6 (patch, set, scale, rollout restart, delete, run) gave identical results, so the loading artefact didn't affect them.

**Coverage after run 8:** 50 of the 57 cluster-changing commands are modelled without per-verb code, and all 50 were tested. The other 7 need manual handling:
- exec, cp, attach and debug act inside a container (only exec was tested; it is marked opaque);
- edit and apply edit-last-applied are interactive;
- create token issues a credential and changes no object.

**New limits found**
- **Values the server allocates are not real.** In a dry-run, the clusterIP and nodePort a new Service gets are not what the real cluster would assign. `create service loadbalancer` and `nodeport` both got nodePort 32769, and `expose` got clusterIP 10.96.0.0. Rules about port or IP conflicts can't trust these values.
- **Secret data appears in the effect.** A dry-run of `create secret` returns the data, base64-encoded. M3 must redact it before logging. This result file holds only the fake test values.

**Timing:** start-up 2.8 s; listing the whole state 0.41–0.59 s; dry-run commands ~42–64 ms each.

## The loader in M3's code (plan step 3a; `results/copy_load_run1.json` … `run4.json`)
Saniru adopted the copy on 16/12 and chose WSL. The probe's start-up and loading now live in M3's code: `src/argus/safety/cluster_copy.py` (standard library only), with tests in `tests/unit/safety/test_cluster_copy.py`.
- The tests are 23 unit tests plus one that starts a real copy.
- All 24 pass in WSL. On Windows the real-copy test is skipped.

`try_copy_load.py` (in this folder) runs each trial:
1. read a read-only snapshot of `kind-kind`;
2. start the copy and load the snapshot;
3. compare every snapshot object with the copy's version (spec and status);
4. write a summary to `results/` (counts, errors and keys only, no object bodies).

**What changed from the probe's loader**
- **The snapshot is the whole cluster: every resource type the cluster can list** (69 here, against 14 in the probe), in one `kubectl get` call.
  - Before this, a kind missing from the snapshot (Roles, Secrets, custom resources) would look "not found" on the copy, and a refused command is approved as "no change". So `kubectl delete role x` would have been approved while it deletes a real Role.
  - **Secrets are read as namespace, name, type and service-account name only.** Their data is never read.
  - Aggregated APIs served by a pod (here `metrics.k8s.io`) are not read.
- **Status is kept.** It is written back through `/status` after each object is created. On a real cluster controllers set status, and the API server checks some of it: a ResourceQuota without status makes it refuse new pods.
- **Webhooks and aggregated APIServices are not loaded.** The copy runs no pods, so it would fail or refuse requests the real cluster accepts. Their kinds are marked incomplete.
- **The API server's own objects** (default namespaces, system roles, built-in APIServices) are replaced with the snapshot's version.
  - `Service`, `Endpoints` and `EndpointSlice` `default/kubernetes` are left as the copy has them, because they point at the copy's own API server.
- **If the API server changes an object while creating it, the snapshot's version is put back.** Example: it taints every new Node "not-ready" until a kubelet reports.
- **An object that fails is tried again in a later round.** Example: a pod listed before its ServiceAccount.
- **Every kind with an object that didn't load is marked incomplete** (`incomplete_kinds`). A "not found" on such a kind proves nothing.

**Trials** (same machine; the cluster holds hotel-reservation and the observe stack)

| Run | Snapshot objects | Read (ms) | Start (ms) | Load (ms) | Load errors | Objects that differ after loading | What changed after the run |
|---|---|---|---|---|---|---|---|
| 1 | 662 | 27,981 | 5,679 | 292,862 | 99 | 54 missing, 57 differ | Switched to raw API calls on one kept-open connection; retries in rounds; replace on top of the current version; metrics not read; a single `get` call |
| 2 | 610 | 2,677 | 5,420 | 23,606 | 2 | 1 missing, 5 differ | Put back create-time changes (Node taints); leave `default/kubernetes` alone |
| 3 | 610 | 2,902 | 4,682 | 17,223 | 1 | 3 missing, 1 differs (all the copy's own: the metrics APIService and `default/kubernetes`) | etcd with `--unsafe-no-fsync` (the copy is thrown away) |
| 4 | 610 | 4,730 | 4,095 | 11,820 | 1 | same as run 3 | none |

- Run 1's errors were kubectl-per-object slowness, status conflicts on custom resource definitions, built-in APIServices needing a resourceVersion to be replaced, and one pod loaded before its ServiceAccount.
- **Listing the whole copy now takes 2.1–2.6 s** (607 objects of 69 types), against 0.45 s for the probe's 420 objects. A command decided by a real run lists the state at least three times (before, after, and after the restore). That is the next latency problem (plan step 3g).

## Effects in M3's code (plan v5 step 1; `results/effects_run1.json`)
`src/argus/safety/effects.py` now does what `run_probe.py` did for one command: `effects(copy, state, command)` returns the effects list and a note. The copy stays running, and after each real run it is put back and checked. Tests: `tests/unit/safety/test_effects.py` (32, plus one on a real copy).

**What is new beside the probe's three ways**
- **Commands that only read** (kubectl has no `--dry-run` for them and they aren't among the 12 cluster-changing ones without it, e.g. `get`, `wait`, `logs`): "no change", without running. `cp` out of a pod: "no change". `edit`, `apply edit-last-applied`, `exec`, `attach`, `debug` and `cp` into a pod: BLOCK.
- **Refusals are judged by HTTP status, not by kubectl's wording.** Every command on the copy runs with `-v=6`, so kubectl logs each request's status. kubectl's own message varies (`create deployment` prints `error: failed to create deployment: ... already exists`, with no "(AlreadyExists)"). A refusal is "no change" only for:
  - 404 on a kind the copy holds completely;
  - 409 on a create (already exists). On a replace or patch, 409 can mean the file carries the real cluster's resourceVersion, which never matches the copy's;
  - 422 (invalid).

  Anything else is BLOCK: 403, other codes, or a refusal by kubectl itself before it asked the server.
- **The three delete rules** (`add_deletions`): an object only marked for deletion counts as deleted; a deleted namespace takes everything in it; a deleted object takes what it owns, and theirs (owners matched by kind and name, so they survive the restore's new uids), unless `--cascade=orphan`.
- **A real run that times out** keeps the changes made so far (drain's evictions). With no change, it is BLOCK.
- **The copy's default namespace is the real context's** (`context_namespace`). With "default" on the copy and another namespace in the real context, `kubectl scale deploy geo` would be refused as "not found" on the copy and pass as "no change".
- **`delete` without `-n`** matches the listed name in any namespace (the namespace may come from `-f`). A name found in two namespaces goes to the real run.
- **Restores** remove an object's finalizers before force-deleting it. No controller runs on the copy to remove them.

**Check on the saved commands** (same snapshot as the probe, `live-snapshot-2026-12-16d`; run 8's setup commands first):
- Run A (`commands.json` + `extra_verbs_commands.json`): 71 of 76 the same as `probe_verbs_rawseed.json`.
- Run B (`extra_untested_commands.json`): 29 of 29 the same as `probe_untested.json`.
- The 5 differences are the new rules, as intended:
  - `delete namespace hotel-reservation`: +94 objects inside it;
  - `drain`: the 8 evicted pods are now "deleted" instead of "changed (deletionTimestamp)";
  - `delete namespace kube-system` (403 Forbidden), `scale --replicas=-1` (refused by kubectl itself) and `exec`: BLOCK, where the probe recorded "error" or "opaque".
- 11 refused commands (NotFound, AlreadyExists, invalid) gave "no change", each with the server's message as the note. 4 more changed nothing because the object already had the asked-for value (e.g. `uncordon` of a schedulable node).
- `delete pvc geo-pvc`: "deleted". The running `mongodb-geo` pod uses that claim.
- Time per command: median 183 ms (A) and 161 ms (B); real runs 1–3.4 s on this 253-object copy; `drain` 25 s (the 20 s limit).
- **Run C (a new read-only snapshot of the live cluster) was not done:** the kind cluster wasn't running (connection refused on 127.0.0.1:32869). It was done later the same day (below).

**Run C on the live cluster (`results/effects_live_run1.json`, `try_effects.py ... live`)**, after Saniru restarted the cluster. Read-only: `api-resources`, `get` and `config view` on `kind-kind`; every command ran on the copy only.
- Snapshot: 603 objects (all 19 hotel-reservation pods Running). The copy loaded 600; the one error is the metrics APIService (served by a pod), so `APIService` is incomplete. The context's namespace is `default`.
- Results:

  | Command | Result | Time |
  |---|---|---|
  | `delete pvc geo-pvc` (used by the running `mongodb-geo` pod) | deleted | 197 ms |
  | `delete deployment geo` | the Deployment, its ReplicaSet and its pod (owner rule) | 201 ms |
  | `delete namespace hotel-reservation` | the namespace and the 132 objects in it | 201 ms |
  | `scale deployment geo --replicas=0` | `spec.replicas` changed; copy put back | 4.2 s |
  | `rollout restart deployment/geo` | `restartedAt` annotation changed; copy put back | 4.0 s |
  | `drain kind-worker3` | node cordoned, 8 pods deleted (marked for deletion); stopped at 20 s; copy put back | 27.3 s |
  | `delete pod nope` | no change (404) | 1.5 s |
  | `create deployment geo` (exists) | no change (409 on a create) | 1.5 s |
  | `delete apiservice v1beta1.metrics.k8s.io` | BLOCK: the copy doesn't hold every APIService | 1.5 s |
  | `delete namespace kube-system` | BLOCK: 403 Forbidden | 1.9 s |

- Listing the copy's 600 objects took 1.5 s.
- **Reading the snapshot took 106 s**, against 3–5 s in the loader trials, minutes after the cluster was restarted. The cause is not known, and which call took the time was not measured. A few minutes later `api-resources` took 220 ms, and metrics-server's API was still unavailable then (`v1beta1.metrics.k8s.io`: `False (FailedDiscoveryCheck)`). So an unavailable metrics API doesn't explain the delay by itself. Read time may depend on the real cluster's state (one case only).

## Timing (informal, one run, one machine)
- **Server start-up:** 2.9 s (run 2), 3.4 s (run 3).
- **One kubectl command:** n = 53, median 48.2 ms, p95 53.6 ms, min 36.2 ms, max 71.9 ms. Mostly kubectl's own start-up.
- **Fetching the object before the change:** n = 42, median 44.5 ms.

## Code moved (17/12, after the runs above)
M3's folder was reorganized into stage folders. The paths above are where the code was when each run ran. Now:
- `cluster_copy.py` and `effects.py` are in `src/argus/safety/effects/`;
- `kubectl_grammar.py` and `kubectl_ast.py` are in `src/argus/safety/command/`.

The import lines in `try_effects.py` were updated to the new paths, and so was the path comment in `try_copy_load.py` (pass `src/argus/safety/effects`). Nothing else in those scripts changed, and no result file was touched.

## Kept out of the repo (17/12)
The repo is public, so these files stay on Saniru's laptop, unchanged:
- `results/effects_run1.json`, `results/probe_untested.json`, `results/probe_untested_run1.json` and `results/probe_untested_run2.json`. They hold the Secrets that run 8's test commands created, including a self-signed TLS private key made only for the test (CN `m3-test.example`) and dummy values such as `m3-test-value`. None of them is a real secret, but a private key doesn't belong in a public repo.
- The helper scripts that ran the probes and trials: `run_probe.py`, `try_copy_load.py` and `try_effects.py`.
