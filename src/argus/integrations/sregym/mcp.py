"""SREGym's MCP tools: call one tool and return its text.

SREGym serves its observability tools (Loki, Jaeger, Prometheus) over MCP's HTTP+SSE transport:
    GET  <base>/<server>/sse   a stream that stays open; its first event names the address to post to
    POST <that address>        one JSON-RPC message; the answer arrives on the stream, not in the reply
The base address comes from the same variables SREGym's own agents read (MCP_SERVER_URL, or
API_HOSTNAME and MCP_SERVER_PORT). Each call opens its own stream, as Stratus's Jaeger tools do, so a
dropped connection costs one call. Standard library only.
"""

import http.client
import json
import os
import time
import urllib.request
from collections.abc import Iterator
from urllib.parse import urljoin, urlsplit

PROTOCOL_VERSION = "2024-11-05"  # the MCP version that defined this transport
SOCKET_TIMEOUT_S = 30.0  # the server sends a ping every 15 s, so a longer silence means it is gone


class McpError(RuntimeError):
    """The tool server did not answer, or the tool failed."""


def base_url() -> str:
    host = os.environ.get("API_HOSTNAME", "localhost")
    port = os.environ.get("MCP_SERVER_PORT", "9954")
    return os.environ.get("MCP_SERVER_URL", f"http://{host}:{port}").rstrip("/")


def call_tool(server: str, tool: str, arguments: dict, timeout_s: float = 60.0) -> str:
    """Call `tool` on `server` ("loki", "jaeger" ...) and return the text it answers with."""
    deadline = time.monotonic() + timeout_s
    stream_url = f"{base_url()}/{server}/sse"
    request = urllib.request.Request(stream_url, headers={"Accept": "text/event-stream"})
    try:
        with urllib.request.urlopen(request, timeout=min(timeout_s, SOCKET_TIMEOUT_S)) as stream:
            events = _events(stream, deadline)
            post_url = _post_url(stream_url, events)
            hello = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "argus", "version": "0.1.0"},
            }
            _post(post_url, {"id": 1, "method": "initialize", "params": hello}, deadline)
            _answer(events, 1)
            _post(post_url, {"method": "notifications/initialized"}, deadline)
            _post(
                post_url,
                {"id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
                deadline,
            )
            result = _answer(events, 2)
    # No answer, a timeout, a cut-off reply, or an answer that isn't JSON.
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise McpError(f"{server} {tool}: {exc}") from exc
    except McpError as exc:
        raise McpError(f"{server} {tool}: {exc}") from exc
    text = "\n".join(part.get("text", "") for part in result.get("content", []) if part.get("type") == "text")
    if result.get("isError"):
        raise McpError(f"{server} {tool}: the tool failed: {text[:300]}")
    return text


def _events(stream, deadline: float) -> Iterator[tuple[str, str]]:
    """The stream's events as (name, data). Pings are comment lines, so they only reach the deadline check."""
    name, data = "message", []
    for raw in stream:
        if time.monotonic() > deadline:
            raise McpError("no answer in time")
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:  # a blank line ends an event
            if data:
                yield name, "\n".join(data)
            name, data = "message", []
        elif line.startswith("event:"):
            name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:") :].removeprefix(" "))
    raise McpError("the server closed the stream before it answered")


def _post_url(stream_url: str, events: Iterator[tuple[str, str]]) -> str:
    """Where to post, from the stream's first event. It must be on the server we connected to."""
    for name, data in events:
        if name == "endpoint":
            url = urljoin(stream_url, data)
            if urlsplit(url)[:2] != urlsplit(stream_url)[:2]:
                raise McpError(f"the server named another host to post to: {url}")
            return url
    raise McpError("the server named no address to post to")


def _post(url: str, message: dict, deadline: float) -> None:
    left = deadline - time.monotonic()
    if left <= 0:
        raise McpError("no answer in time")
    body = json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=min(left, SOCKET_TIMEOUT_S)) as response:
        response.read()


def _answer(events: Iterator[tuple[str, str]], message_id: int) -> dict:
    """The result of the message with this id. Anything else on the stream (notifications) is skipped."""
    for name, data in events:
        if name != "message":
            continue
        message = json.loads(data)
        if message.get("id") != message_id or "method" in message:
            continue
        if "error" in message:
            raise McpError(f"refused: {message['error'].get('message', message['error'])}")
        return message.get("result", {})
    raise McpError("no answer")
