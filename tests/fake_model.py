"""A model API on 127.0.0.1 for tests of the real CLI: it asks for the given tool calls, one per reply, then ends. A call
is a Bash command, or (tool name, input). No login and no network."""

import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _reply(body: dict, commands: list) -> tuple[dict, str]:
    done = sum(1 for m in body.get("messages", []) if isinstance(m.get("content"), list)
               for b in m["content"] if b.get("type") == "tool_result")
    if done < len(commands) and any(t.get("name") == "Bash" for t in body.get("tools", [])):
        call = commands[done]
        name, tool_input = ("Bash", {"command": call, "description": "test"}) if isinstance(call, str) else call
        return {"type": "tool_use", "id": f"toolu_{done}", "name": name, "input": tool_input}, "tool_use"
    return {"type": "text", "text": "done"}, "end_turn"


def _events(model: str, block: dict, stop: str):
    usage = {"input_tokens": 1, "output_tokens": 1}
    yield {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                                                "content": [], "stop_reason": None, "usage": usage}}
    if block["type"] == "tool_use":
        yield {"type": "content_block_start", "index": 0, "content_block": {**block, "input": {}}}
        yield {"type": "content_block_delta", "index": 0,
               "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}
    else:
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
        yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": block["text"]}}
    yield {"type": "content_block_stop", "index": 0}
    yield {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": usage}
    yield {"type": "message_stop"}


@contextlib.contextmanager
def serve(commands: list, results: list | None = None, requests: list | None = None, keys: list | None = None):
    """The base URL of a server that lives as long as the block. `results` gets each tool result as the CLI sent it,
    whole: the events a run gives are shortened. `requests` gets the text of every request, `keys` what it was signed with."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            block, stop = _reply(body, commands)
            if keys is not None:
                keys.append(self.headers["x-api-key"])
                if "authorization" in self.headers:
                    keys.append(self.headers["authorization"])
            if requests is not None:
                requests.append(json.dumps(body))
            if results is not None:
                for m in body.get("messages", []):
                    for b in m["content"] if isinstance(m.get("content"), list) else []:
                        if b.get("type") == "tool_result" and b.get("content") not in results:
                            results.append(b.get("content"))
            if "count_tokens" in self.path:
                kind, out = "application/json", json.dumps({"input_tokens": 1})
            elif body.get("stream"):
                kind = "text/event-stream"
                out = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                              for e in _events(body["model"], block, stop))
            else:
                kind = "application/json"
                out = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                                  "content": [block], "stop_reason": stop,
                                  "usage": {"input_tokens": 1, "output_tokens": 1}})
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(out.encode())))
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
