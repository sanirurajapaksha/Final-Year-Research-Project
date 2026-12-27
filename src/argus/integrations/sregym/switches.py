"""The run's switches: one per module, plus a safety catch. Read once at start and written to the run log.

When a module's switch is off, Argus uses that module's stand-in (standins.py) at its seam.
    ARGUS_M1 = on | off           on (default): M1 builds the context from M4's compressed telemetry.
                                  off: an empty context.
    ARGUS_M2_USE_LLM = 1 | unset  M2's own switch (Doc D-11). 1: M2 may ask the model and falls back
                                  to its rules. Unset (default): M2's rules only.
    ARGUS_M3 = on | off           on (default): M3 checks every write against the live cluster.
                                  off: every write is approved without a check.
    ARGUS_M4 = on | off           off (default): no run cap. on: the run cap ARGUS_M4_RUN_CAP
                                  (OpenRouter credits; unset records without capping). Either way M2
                                  calls the one model from SREGym's --model through M4's client, which
                                  records each call's cost. With ARGUS_M4_STRONG_MODEL also set (needs
                                  the cap), `fix` moves to that model after M3 blocks with a broken
                                  rule and a counterexample.
The safety catch:
    ARGUS_APPLY_FIXES = on | off  on: writes that M3 approved run on the cluster.
                                  off (default): they are logged, not run.
"""

import os
from dataclasses import dataclass

from argus.config import load_settings

ON = ("on", "1", "true", "yes")
OFF = ("off", "0", "false", "no")


@dataclass(frozen=True)
class Switches:
    m1: bool
    m2: bool
    m3: bool
    m4: bool
    apply_fixes: bool


def _on(name: str, default: str) -> bool:
    """True for on, False for off. Any other value stops the run, so a typo can't flip a switch."""
    value = os.environ.get(name, default).strip().lower()
    if value in ON:
        return True
    if value in OFF:
        return False
    raise ValueError(f"{name} must be on or off, not {value!r}")


def read_switches() -> Switches:
    return Switches(
        m1=_on("ARGUS_M1", "on"),
        m2=load_settings().m2_use_llm,  # ARGUS_M2_USE_LLM, read the same way M2 reads it
        m3=_on("ARGUS_M3", "on"),
        m4=_on("ARGUS_M4", "off"),
        apply_fixes=_on("ARGUS_APPLY_FIXES", "off"),
    )


def read_strong_model() -> str:
    """ARGUS_M4_STRONG_MODEL, an OpenRouter model id; empty means M4 never moves up."""
    return os.environ.get("ARGUS_M4_STRONG_MODEL", "").strip()


def read_run_cap() -> float | None:
    """ARGUS_M4_RUN_CAP in OpenRouter credits, or None when unset. A bad value stops the run."""
    value = os.environ.get("ARGUS_M4_RUN_CAP", "").strip()
    if not value:
        return None
    try:
        cap = float(value)
    except ValueError:
        cap = 0.0
    if not 0 < cap < float("inf"):
        raise ValueError(f"ARGUS_M4_RUN_CAP must be a positive number, not {value!r}")
    return cap
