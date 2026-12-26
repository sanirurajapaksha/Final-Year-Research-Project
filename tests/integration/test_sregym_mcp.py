"""The MCP client: one tool call over HTTP+SSE, against a small stand-in server on this computer.

The stand-in speaks the transport as SREGym's server does: the answer to a POST arrives on the open
stream, with pings and notifications in between.
"""

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from argus.integrations.sregym import mcp


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"event: endpoint\r\ndata: {server.endpoint}\r\n\r\n".encode())
        self.wfile.flush()
        while (event := server.events.get()) is not None:
            self.wfile.write(event.encode())
            self.wfile.flush()

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posted.append((self.path, message))
        self.send_response(202)
        self.end_headers()
        self.wfile.write(b"Accepted")
        if message["method"] == "initialize":
            self.server.send({"id": message["id"], "result": {}})
        elif message["method"] == "tools/call":
            self.server.answer(message)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.events, self.paths, self.posted = queue.Queue(), [], []
        self.endpoint = "/loki/messages/?session_id=abc"
        self.reply = {"result": {"content": [{"type": "text", "text": "line é\nline 2"}]}}

    def send(self, message):
        self.events.put(f"event: message\r\ndata: {json.dumps({'jsonrpc': '2.0', **message})}\r\n\r\n")

    def answer(self, message):
        self.events.put(": ping\r\n\r\n")
        self.send({"method": "notifications/message", "params": {}})
        if self.reply is None:
            self.events.put(None)  # close the stream instead of answering
        else:
            self.send({"id": message["id"], **self.reply})


@pytest.fixture
def server(monkeypatch):
    running = Server()
    threading.Thread(target=running.serve_forever, daemon=True).start()
    monkeypatch.setenv("MCP_SERVER_URL", f"http://127.0.0.1:{running.server_port}")
    yield running
    running.events.put(None)
    running.shutdown()
    running.server_close()


def test_a_call_returns_the_tools_text(server):
    assert mcp.call_tool("loki", "get_logs", {"query": "q"}) == "line é\nline 2"
    assert server.paths == ["/loki/sse"]
    assert [path for path, _ in server.posted] == ["/loki/messages/?session_id=abc"] * 3
    methods = [message["method"] for _, message in server.posted]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    assert server.posted[-1][1]["params"] == {"name": "get_logs", "arguments": {"query": "q"}}


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"error": {"code": -32602, "message": "unknown tool"}}, "unknown tool"),
        ({"result": {"isError": True, "content": [{"type": "text", "text": "boom"}]}}, "boom"),
        (None, "closed the stream"),
        ({"error": "oops"}, "oops"),
        ({"result": "oops"}, "unreadable"),
        ({"result": {"content": 5}}, "unreadable"),
    ],
)
def test_a_failed_call_says_why(server, reply, error):
    server.reply = reply
    with pytest.raises(mcp.McpError, match=error):
        mcp.call_tool("loki", "get_logs", {})


def test_parts_and_messages_it_does_not_know_are_skipped(server, monkeypatch):
    parts = ["oops", {"type": "text", "text": 5}, {"type": "text", "text": "ok"}]
    server.reply = {"result": {"content": parts}}
    answer = server.answer

    def odd_message_first(message):
        server.events.put("event: message\r\ndata: [1, 2]\r\n\r\n")
        answer(message)

    monkeypatch.setattr(server, "answer", odd_message_first)
    assert mcp.call_tool("loki", "get_logs", {}) == "ok"


def test_an_answer_nested_too_deep_is_a_failed_call(server, monkeypatch):
    deep = "event: message\r\ndata: " + "[" * 200_000 + "\r\n\r\n"
    monkeypatch.setattr(server, "answer", lambda message: server.events.put(deep))
    with pytest.raises(mcp.McpError, match="recursion"):
        mcp.call_tool("loki", "get_logs", {})


def test_a_server_that_never_ends_its_line_times_out(server, monkeypatch):
    def drip():
        for _ in range(30):
            server.events.put("x")
            time.sleep(0.1)

    monkeypatch.setattr(server, "answer", lambda message: threading.Thread(target=drip, daemon=True).start())
    started = time.monotonic()
    with pytest.raises(mcp.McpError, match="no answer in time"):
        mcp.call_tool("loki", "get_logs", {}, timeout_s=0.5)
    assert time.monotonic() - started < 1.5


def test_a_silent_server_times_out(server, monkeypatch):
    monkeypatch.setattr(server, "answer", lambda message: None)
    with pytest.raises(mcp.McpError, match="no answer in time"):
        mcp.call_tool("loki", "get_logs", {}, timeout_s=0.5)


def test_a_server_that_only_pings_times_out(server, monkeypatch):
    def ping():
        for _ in range(20):
            server.events.put(": ping\r\n\r\n")
            time.sleep(0.1)

    monkeypatch.setattr(server, "answer", lambda message: threading.Thread(target=ping, daemon=True).start())
    with pytest.raises(mcp.McpError, match="no answer in time"):
        mcp.call_tool("loki", "get_logs", {}, timeout_s=0.5)


def test_it_never_posts_to_another_host(server):
    server.endpoint = "http://example.invalid/messages/"
    with pytest.raises(mcp.McpError, match="another host"):
        mcp.call_tool("loki", "get_logs", {})
    assert server.posted == []


def test_no_server_is_an_mcp_error(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:9")
    with pytest.raises(mcp.McpError, match="jaeger get_services"):
        mcp.call_tool("jaeger", "get_services", {}, timeout_s=5)


def test_the_address_comes_from_sregyms_variables(monkeypatch):
    monkeypatch.delenv("MCP_SERVER_URL", raising=False)
    monkeypatch.setenv("API_HOSTNAME", "host")
    monkeypatch.setenv("MCP_SERVER_PORT", "9999")
    assert mcp.base_url() == "http://host:9999"
