#!/usr/bin/env python3
"""Webhook receiver (stdlib only).

Listens on 127.0.0.1:8787, appends every request to out/webhooks.jsonl and
always answers 204 at once. If out/.client_secret exists, the
Sentry-Hook-Signature header (hex HMAC-SHA256 of the raw body) is checked and
the result is recorded as signature_ok; the answer is 204 either way.
"""
import hashlib
import hmac
import json
import os
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OUT = Path(os.environ.get("REPRO_OUT_DIR") or Path(__file__).resolve().parent.parent / "out")
LOG = OUT / "webhooks.jsonl"
SECRET_FILE = OUT / ".client_secret"
HOST = os.environ.get("RECEIVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("RECEIVER_PORT", "8787"))

_lock = threading.Lock()
_secret = {"mtime": None, "value": ""}


def client_secret():
    """Read out/.client_secret, re-reading only when the file changes."""
    try:
        mtime = SECRET_FILE.stat().st_mtime
    except OSError:
        return ""
    if _secret["mtime"] != mtime:
        _secret["value"] = SECRET_FILE.read_text(encoding="utf-8").strip()
        _secret["mtime"] = mtime
    return _secret["value"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _handle(self):
        received_at = time.time()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""

        # Answer first, record second: the answer never waits on the disk.
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.wfile.flush()

        signature_ok = None
        secret = client_secret()
        got = self.headers.get("Sentry-Hook-Signature")
        if secret and got:
            expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            signature_ok = hmac.compare_digest(expected, got)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            body = raw.decode("utf-8", "replace")
        record = {
            "received_at": received_at,
            "method": self.command,
            "path": self.path,
            "headers": dict(self.headers.items()),
            "signature_ok": signature_ok,
            "body": body,
        }
        with _lock:
            with LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle

    def log_message(self, fmt, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind looks up the host's full name, and that reverse
        # lookup can hang for many seconds. Bind without it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    server = Server((HOST, PORT), Handler)
    print(f"receiver listening on {HOST}:{PORT}, logging to {LOG}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
