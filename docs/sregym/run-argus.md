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

## Switches
Set them with `export` before the run. Off means Argus uses the module's stand-in.

| Switch | Default | On | Off (stand-in) |
|---|---|---|---|
| `ARGUS_M1` | on | M1 builds the context from the telemetry | an empty context |
| `ARGUS_M2_USE_LLM` | unset | M2 may ask the model (Doc D-11) | M2's rules only |
| `ARGUS_M3` | on | M3 checks each write against the live cluster | every write approved without a check |
| `ARGUS_M4` | off | M4's model router (not connected yet) | one model, from `--model` |
| `ARGUS_APPLY_FIXES` | off | writes M3 approved run on the cluster | logged, not run |

## What happens in a run
1. Argus checks that the kube context is SREGym's own (`sregym-agent`); otherwise it stops.
2. **Diagnosis:** telemetry → M4 compress → M1 → M2. Argus submits M2's top hypothesis and its evidence.
3. **Mitigation:** M2's actions → M4's handler → M3 → M4 runs the writes M3 approved. A BLOCK goes back to M2 for a new fix, for up to M2's `max_revisions` + 1 rounds. Then Argus submits.

## The run log
`argus_runlog.jsonl` in the run's log folder (SREGym's `AGENT_LOGS_DIR`; Argus prints the path at the end). There's one JSON line per event:
- `run_start`: the switches and the model;
- `kube_context`, `problem`: the cluster check, and the app and stage;
- `context`: what M1 produced;
- `diagnosis`: what M2 returned;
- `read`, `command`: every kubectl read and action, and whether it ran;
- `round`: M3's verdicts in each fix round;
- `llm_call`: each model call by M2, with its tokens;
- `submit`, `run_end`: what was submitted, and the token totals.

M3's model answers are in `m3_llm_outputs.jsonl` in the same folder. They are not in the token totals.

## Where each module plugs in
- **M1:** `collect_telemetry` in `standins.py` returns no telemetry yet. Live metrics, logs, traces and cluster state go there; `build_context` then runs as it is.
- **M2:** nothing to wire. `diagnose` gets live reads and the run's model.
- **M3:** nothing to wire. `gate.check` reads the live cluster through SREGym's proxy.
- **M4:** `compress` and the execution handler (`handle_action`, `process_diagnosis`) already run as they are. The model router (`ARGUS_M4`) and the fix rounds (`fix_rounds` in `agent.py`) are stand-ins for now.

Until M1's telemetry is plugged in, M2 has nothing to diagnose, so a run walks through every step but finds no root cause.
