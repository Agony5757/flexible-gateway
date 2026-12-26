"""Mock Anthropic-compatible upstream that records what the gateway forwarded.

Serves POST /v1/messages, records a filtered request for local tests, and
returns a canned streaming + non-streaming response. Used only for local
passthrough testing of flexgate. Use synthetic prompts and images only.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

CAPTURE_FILE = "/tmp/flexgate_mock_capture.json"
_SAFE_HEADERS = {"content-type", "content-length", "anthropic-version", "anthropic-beta", "accept"}
_PRIVATE_FIELDS = {
    "key", "api-key", "api-keys", "x-api-key", "admin-key", "authorization",
    "proxy-authorization", "cookie", "token", "access-token", "auth-token",
    "refresh-token", "password", "client-secret",
}

_lock = threading.Lock()


def _filter_body(value):
    if isinstance(value, list):
        return [_filter_body(item) for item in value]
    if isinstance(value, dict):
        return {
            k: "[redacted]" if k.lower().replace("_", "-") in _PRIVATE_FIELDS else _filter_body(v)
            for k, v in value.items()
        }
    return value


def _capture(path, headers, body):
    record = {
        "path": path.partition("?")[0],
        "headers": {
            k.lower(): v if k.lower() in _SAFE_HEADERS else "[redacted]"
            for k, v in headers.items()
        },
        "body": _filter_body(body),
    }
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with _lock, os.fdopen(os.open(CAPTURE_FILE, flags, 0o600), "a", encoding="utf-8") as f:
        if hasattr(os, "fchmod"):
            os.fchmod(f.fileno(), 0o600)
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        body = self.rfile.read(length)
        req_body = json.loads(body) if body else {}
        _capture(self.path, self.headers, req_body)
        is_stream = bool(req_body.get("stream"))
        if is_stream:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            events = [
                (
                    "message_start",
                    {"type": "message_start", "message": {"model": req_body.get("model"), "usage": {"input_tokens": 1}}},
                ),
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                ),
                ("message_delta", {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 1}}),
                ("message_stop", {"type": "message_stop"}),
            ]
            for event, payload in events:
                chunk = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
                self.wfile.write(chunk.encode())
        else:
            resp = {
                "type": "message",
                "model": req_body.get("model"),
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
            data = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18765
    if len(sys.argv) > 2:
        CAPTURE_FILE = sys.argv[2]
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
