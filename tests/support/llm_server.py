"""A local HTTP server that speaks just enough of the OpenAI and Anthropic APIs.

It enforces the documented request rules, so tests drive the real SDKs and fail on a
request the real services would reject.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LLMServer:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.headers: list[dict[str, str]] = []
        self.answer: Callable[[str], object] = lambda prompt: {"error": "no answer set"}
        self.url = ""

    @property
    def prompts(self) -> list[str]:
        return [r["messages"][-1]["content"] for r in self.requests]


def _violation(path: str, body: dict) -> str | None:
    if path.endswith("/messages"):
        if "system" in body and not isinstance(body["system"], (str, list)):
            return "system: Input should be a valid string"
        if {"temperature", "top_p", "top_k"} & set(body):
            return "sampling parameters are not supported"
    elif path.endswith("/chat/completions"):
        if "max_tokens" in body and "X-compatible" not in path:
            return "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."
        if "n" in body:
            return "Unsupported parameter: 'n'"
        if "temperature" in body:
            return "Unsupported value: 'temperature'"
    else:
        return f"unknown path {path}"
    return None


@contextmanager
def llm_server():
    state = LLMServer()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(body)
            state.headers.append({k.lower(): v for k, v in self.headers.items()})
            problem = _violation(self.path, body)
            if problem:
                self._reply(400, {"type": "error", "error": {
                    "type": "invalid_request_error", "message": problem}})
                return
            try:
                answer = state.answer(body["messages"][-1]["content"])
            except RuntimeError as e:
                self._reply(401, {"type": "error", "error": {
                    "type": "authentication_error", "message": str(e)}})
                return
            text = answer if isinstance(answer, str) else json.dumps(answer)
            if self.path.endswith("/messages"):
                self._reply(200, {
                    "id": "msg_1", "type": "message", "role": "assistant",
                    "model": body["model"], "stop_reason": "end_turn", "stop_sequence": None,
                    "content": [
                        {"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "text", "text": text},
                    ],
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                })
            else:
                self._reply(200, {
                    "id": "c1", "object": "chat.completion", "created": 0, "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                              "total_tokens": 1100},
                })

        def _reply(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
