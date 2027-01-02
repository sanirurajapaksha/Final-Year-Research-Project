# Run Argus on SREGym

Argus runs as a SREGym agent, the same way Stratus does. You run one problem at a time, then read the run log to see what each module did. Use it after changing your module, to see your part in the full flow.

You need your own SREGym install (Linux or WSL, with a kind cluster), or ask Saniru to run it on the laptop cluster (Doc D-15).

## One-time set-up
In Linux or WSL, next to SREGym:

```bash
uv venv ~/argus-venv --python 3.12
uv pip install --python ~/argus-venv/bin/python -e <path to this repo>
```

If M2 or M3 will call the model, put your key in this repo's `.env` (git-ignored): `ARGUS_LLM_API_KEY=...`

## Run one problem
From your SREGym folder:

```bash
export SREGYM_AGENT_REGISTRY=<path to this repo>/src/argus/integrations/sregym/agents.yaml
export ARGUS_PYTHON=~/argus-venv/bin/python
uv run main.py --agent argus --problem service_wrong_pod_selection_hotel_reservation \
    --model openrouter/<vendor>/<model> --internet-access open
```

- `--model`: Argus uses this model for every call, like Stratus does. It must be an OpenRouter model (`openrouter/vendor/model`), because the shared LLM client only uses OpenRouter (Doc D-11).
- `--internet-access open`: Argus runs on the host, not in SREGym's agent container.
- The judge: SREGym grades the diagnosis with a model (`--judge-model`, which defaults to `--model`). Set its key the way SREGym's README says.
- `agents.yaml` replaces SREGym's own list, so it also has Stratus. If you use another agent or a CLI judge backend, copy its entry from SREGym's `agents.yaml` into ours.

### Quick check, no key needed
To check only that SREGym starts Argus and accepts its answer, run the mitigation stage alone, with `ARGUS_M2_USE_LLM` unset:

```bash
uv run main.py --agent argus --problem service_wrong_pod_selection_hotel_reservation \
    --stages mitigation --internet-access open
```

- SREGym's judge model grades only the diagnosis. For this problem the mitigation check is a program, so the run needs no key.
- Argus still runs M1 and M2 to find a fix, then submits only the mitigation.
- Our run on 10/12 made no model calls: M2 ran on its rules and proposed no fix, so M3 had nothing to check.
- That run was before M1's live telemetry, so it ended with `'success': False` and `wrong_pods_selected`: Argus found nothing, so it fixed nothing.
- That run took about 17 minutes on the laptop cluster, mostly SREGym deploying its tools and the app.

## Switches
Set them with `export` before the run. Off means Argus uses the module's stand-in.

| Switch | Default | On | Off (stand-in) |
|---|---|---|---|
| `ARGUS_M1` | on | M1 builds the context from live telemetry | an empty context; no telemetry is collected |
| `ARGUS_M2_USE_LLM` | unset | M2 may ask the model (Doc D-11) | M2's rules only |
| `ARGUS_M3` | on | M3 checks each write against the live cluster | every write approved without a check |
| `ARGUS_M4` | off | the model from `--model` through M4's client: cost per call, run cap `ARGUS_M4_RUN_CAP` (credits); with `ARGUS_M4_STRONG_MODEL` set, `fix` moves to that model after an M3 block that names a broken rule and has a counterexample. Needs `ARGUS_M2_USE_LLM` and a key | the same client and cost record, no run cap |
| `ARGUS_APPLY_FIXES` | off | writes M3 approved run on the cluster | logged, not run |

### M2's own switches
`ARGUS_M2_USE_LLM` only lets M2 ask the model. M2's other features each have their own switch, and all of them are off by default. For a run that should show M2's work, set these too:

```bash
export ARGUS_M2_USE_LLM=1
export ARGUS_M2_SWEEP=on          # M2 reads the cluster itself before it guesses
export ARGUS_M2_SWEEP_LOGS=on     # the sweep also reads each workload's error logs
export ARGUS_M2_JUDGE_ANSWER=on   # the answer is worded the way SREGym's judge checks it
export ARGUS_M2_FAULT_RULES=on    # the rules name the fault the cluster shows; merge #71 first
export ARGUS_M2_TRAJECTORY=on     # logs every step M2 takes to m2_trajectory.jsonl
```

- **Where this set comes from:** M2's live check on 30/12 (`experiments/2026-12-30_m2_live-check-llm-2`), on one problem. That run also had `ARGUS_M2_TENTATIVE_FIXES` on, so this exact set has not had a full run yet.
- **`ARGUS_M2_TENTATIVE_FIXES`:** leave it unset when `ARGUS_APPLY_FIXES` is on. With both on, a fix that M2's reads did not confirm can run on the cluster once M3 approves it.
- **The other M2 switches** were off in the live checks: leave them off unless you are measuring them. `src/argus/diagnosis/README.md` lists them all.
- **Use the same set in every run you compare, and keep a record of it.** `run_start` in the run log records only `ARGUS_M2_USE_LLM`, and `m2_trajectory.jsonl` leaves out the fault rules and tentative fixes. M2's batch runner ("Measuring M2" in the same README) writes every `ARGUS_` switch to its `manifest.json`.

## What happens in a run
1. Argus checks that the kube context is SREGym's own (`sregym-agent`); otherwise it stops.
2. **Diagnosis:** traces and error logs from SREGym's MCP tools → M4 compress → M1 → M2. Argus submits M2's top hypothesis and its evidence.
3. **Mitigation:** M2's actions → M4's handler → M3 → M4 runs the writes M3 approved. A BLOCK goes back to M2 for a new fix, for up to M2's `max_revisions` + 1 rounds. Then Argus submits.

## The run log
`argus_runlog.jsonl`. During the run it's in SREGym's `AGENT_LOGS_DIR`, the path Argus prints at the end. When the run ends, SREGym moves it to `results/<MMDD_HHMM>/argus/<problem>/run_1/` in your SREGym folder; `<MMDD_HHMM>` is when the run started. SREGym's own results are in `results/<MMDD_HHMM>/argus_ALL_results.csv`.

There's one JSON line per event:
- `run_start`: the switches and the model;
- `kube_context`, `problem`: the cluster check, and the app and stage;
- `telemetry_call`: each `kubectl get`, Jaeger or Loki call: whether it worked, how long it took and how much it returned;
- `telemetry`: what was collected: spans, traces, services, log records, failed calls, seconds;
- `context`: what M1 produced;
- `diagnosis`: what M2 returned;
- `read`, `command`: every kubectl read and action, and whether it ran;
- `round`: M3's verdicts in each fix round;
- `llm_call`: each model call by M2, with its tokens;
- `submit`, `run_end`: what was submitted, and the token totals.

M3's model answers are in `m3_llm_outputs.jsonl` in the same folder. They are not in the token totals.

## Where each module plugs in
- **M1:** `collect_telemetry` in `telemetry.py` reads traces (Jaeger) and error logs (Loki), and shows the app's own IP addresses by name (`kubectl`); `build_context` then runs as it is. Pod status and Prometheus metrics are not collected yet.
- **M2:** nothing to wire. `diagnose` gets live reads and the run's model.
- **M3:** nothing to wire. `gate.check` reads the live cluster through SREGym's proxy.
- **M4:** `compress` and the execution handler (`handle_action`, `process_diagnosis`) already run as they are. The fix rounds (`fix_rounds` in `agent.py`) are a stand-in for now; no model router runs yet.

## Check that M1 got telemetry
Before you compare runs with `ARGUS_M1` on and off, look at the `telemetry` line in the run log of the M1-on run:
- `spans` and `log_records` should not both be 0. If they are, M1 gave M2 nothing and the two runs are the same; Argus also prints a warning.
- There should be no `m1_failed` line. If there is one, M1 crashed and the run went on without it, so don't count it as an M1-on run.
- `failed_calls` should be 0 and `out_of_time` empty. If not, the `telemetry_call` lines say what failed, and `out_of_time` names the source that ran out of time (`kubernetes` for the app's addresses, `loki` for logs, `jaeger` for traces).
- `newest_span` should be close to the line's own `time`. M1 only uses spans from the 5 minutes before the collection ended.

Limits to know about: Jaeger's tool gives only the newest 20 traces per service, and Loki's only the newest 100 lines per query, so M1 sees a sample, not everything.

## If the app's pods time out
SREGym stops before it starts Argus if the app isn't ready in time: `Not all pods in namespace 'hotel-reservation' reached the Ready state within 600 seconds`. On the laptop cluster (09/12) the images were still downloading. Pulling them into the worker nodes first fixed it (10/12).

Do this only on your own throwaway kind cluster, and check `kubectl config current-context` first.

1. List the images, from your SREGym folder (for another app, use its folder in `SREGym-applications/`):
   ```bash
   grep -rh "image:" SREGym-applications/hotelReservation/kubernetes \
       sregym/generators/workload/wrk-job-template.yaml | sed 's/.*image: *//' | sort -u
   ```
2. Pull each image inside each worker node. `kind get nodes` lists the nodes; the app's pods ran only on the workers.
   ```bash
   for node in kind-worker kind-worker2 kind-worker3; do
     for image in <the images from step 1>; do
       docker exec "$node" crictl pull "$image"
     done
   done
   ```

`crictl pull` stores each image the way Kubernetes looks it up, including the app images pinned by digest (`name:tag@sha256:...`). `kind load docker-image` wasn't tested for this.
