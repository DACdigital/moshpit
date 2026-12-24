"""A fake model API on a loopback port, so a test can drive the real bundled CLI with no login and no tokens.

The script is a list of tool calls. The fake model asks for them one by one and keeps what the CLI sent back.
"""

import contextlib
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

Results = dict[int, tuple[str, bool]]
Call = tuple[str, dict[str, Any] | Callable[[Results], dict[str, Any]]]  # a function makes the input from the answers so far


class FakeApi:
    """`results[i]` is the tool result the CLI sent for call i: (text, is_error)."""

    def __init__(self, calls: list[Call]):
        self.calls = calls
        self.results: Results = {}
        self.tools: set[str] = set()
        self.bodies: list[dict[str, Any]] = []  # every request for an answer, in order
        self.port = 0

    @property
    def env(self) -> dict[str, str]:
        return {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.port}", "ANTHROPIC_API_KEY": "FAKE-key",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}

    def reply(self, body: dict[str, Any]) -> dict[str, Any]:
        """The content block that answers one request."""
        self.bodies.append(body)
        names = {t.get("name") for t in body.get("tools") or []}
        if not names:  # a side request of the CLI (a title, a summary)
            return {"type": "text", "text": "ok"}
        self.tools |= names
        for message in body["messages"]:
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block.get("type") == "tool_result":
                    self.results[int(block["tool_use_id"].rsplit("_", 1)[1])] = (
                        _text(block.get("content")), bool(block.get("is_error")))
        n = len(self.results)
        if n >= len(self.calls):
            return {"type": "text", "text": "done"}
        name, tool_input = self.calls[n]
        return {"type": "tool_use", "id": f"toolu_fake_{n}", "name": name,
                "input": tool_input(self.results) if callable(tool_input) else tool_input}


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def _events(block: dict[str, Any]) -> Iterator[dict[str, Any]]:
    tool = block["type"] == "tool_use"
    usage = {"input_tokens": 1, "output_tokens": 1}
    yield {"type": "message_start", "message": {"id": "msg_fake", "type": "message", "role": "assistant", "content": [],
                                                "model": "claude-fake", "stop_reason": None, "stop_sequence": None,
                                                "usage": usage}}
    yield {"type": "content_block_start", "index": 0,
           "content_block": {**block, "input": {}} if tool else {"type": "text", "text": ""}}
    yield {"type": "content_block_delta", "index": 0,
           "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool
           else {"type": "text_delta", "text": block["text"]}}
    yield {"type": "content_block_stop", "index": 0}
    yield {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
           "usage": usage}
    yield {"type": "message_stop"}


@contextlib.contextmanager
def serve(calls: list[Call]) -> Iterator[FakeApi]:
    api = FakeApi(calls)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if "count_tokens" in self.path:
                kind, out = "application/json", json.dumps({"input_tokens": 1})
            else:
                kind = "text/event-stream"
                out = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in _events(api.reply(body)))
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(out.encode())))
            self.end_headers()
            self.wfile.write(out.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    api.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield api
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
