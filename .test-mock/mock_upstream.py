"""Mock Anthropic-compatible upstream that records what the gateway forwarded.

Serves POST /v1/messages, dumps incoming headers + JSON body to a file, and
returns a canned streaming + non-streaming response. Used only for local
passthrough testing of flexgate; lives outside the package.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

CAPTURE_FILE = sys.argv[2] if len(sys.argv) > 2 else "/tmp/flexgate_mock_capture.json"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18765

_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        body = self.rfile.read(length)
        record = {
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": json.loads(body) if body else None,
        }
        with _lock, open(CAPTURE_FILE, "a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        req_body = record["body"] or {}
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
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
