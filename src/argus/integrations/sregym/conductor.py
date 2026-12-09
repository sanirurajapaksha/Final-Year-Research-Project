"""SREGym's conductor: the problem, the current stage, and submissions.

SREGym runs a small HTTP server (the conductor) for each problem. An agent uses three endpoints:
    GET  /get_app  the app's name, namespace and description, and the stages to solve
    GET  /status   the current stage, and the seconds left before SREGym stops the agent
    POST /submit   {"stage": ..., "solution": ...}: SREGym grades that stage
The address comes from the same variables SREGym's own agents read (API_HOSTNAME, API_PORT).
Standard library only.
"""

import json
import os
import time
import urllib.error
import urllib.request

AGENT_STAGES = {"diagnosis", "mitigation"}
END_STAGES = {"tearing_down", "done"}
# The conductor holds a submission until its stage is ready (up to 300 s) and then grades it.
SUBMIT_TIMEOUT_S = 900.0


class ConductorError(RuntimeError):
    """The conductor did not answer, or refused the request."""


def base_url() -> str:
    host = os.environ.get("API_HOSTNAME", "localhost")
    port = os.environ.get("API_PORT", "8000")
    return f"http://{host}:{port}"


def _request(method: str, path: str, body: dict | None = None, timeout_s: float = 10.0) -> dict:
    """Send one request and return the JSON answer."""
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base_url() + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # the conductor answered with an error status
        detail = exc.read().decode("utf-8", errors="replace")
        raise ConductorError(f"{method} {path}: HTTP {exc.code}: {detail}") from exc
    except (OSError, ValueError) as exc:  # no answer, a timeout, or an answer that isn't JSON
        raise ConductorError(f"{method} {path}: {exc}") from exc


def get_app() -> dict:
    """The problem's app: app_name, namespace, namespaces, descriptions and stages."""
    return _request("GET", "/get_app")


def status() -> dict:
    """The current stage, and agent_remaining_seconds when SREGym reports it."""
    return _request("GET", "/status")


def seconds_left() -> float | None:
    """Seconds before SREGym stops the agent, or None if the conductor doesn't say."""
    try:
        left = status().get("agent_remaining_seconds")
    except ConductorError:
        return None
    if isinstance(left, int | float):
        return float(left)
    return None


def wait_for_stage(stages: set[str], timeout_s: float = 300.0) -> str:
    """Ask for the stage every 2 seconds until it is one of `stages`, and return it."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            stage = status().get("stage")
        except ConductorError:
            stage = None
        if stage in stages:
            return stage
        time.sleep(2)
    raise ConductorError(f"the stage did not become one of {sorted(stages)} within {timeout_s:.0f} s")


def submit(stage: str, solution: str) -> dict:
    """Submit one stage's answer and return the conductor's reply.

    Diagnosis: text that names the root cause. Mitigation: an empty string, sent after the fix.
    """
    return _request("POST", "/submit", {"stage": stage, "solution": solution}, timeout_s=SUBMIT_TIMEOUT_S)
