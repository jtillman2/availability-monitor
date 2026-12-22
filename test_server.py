#!/usr/bin/env python3
"""Local test endpoints for the monitor, so failure tests never depend on public sites.

GET  /a, /b, /c            respond according to that endpoint's current mode
POST /mode/<name>/<mode>   switch an endpoint while the server runs

Modes and what they simulate:
  ok        200: a healthy service
  fail      500: a service that is up but returning errors
  redirect  302 to /a: the monitor must not follow it, so this must count as a failure
  slow      200 headers at once, then the body one byte every 0.2 s (about 10 s):
            a hung or overloaded backend that only a total request deadline catches

It listens on 127.0.0.1 only. Nothing has to be opened in the security list or
host firewall, and the unauthenticated mode switch can't be reached from outside the VM.
"""

import argparse
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENDPOINTS = ("a", "b", "c")
MODES = ("ok", "fail", "redirect", "slow")
SLOW_BODY_BYTES = 50
SLOW_BYTE_DELAY_SECONDS = 0.2


class Handler(BaseHTTPRequestHandler):
    """Serves /a, /b and /c according to server.modes, and switches modes on POST."""

    def do_GET(self):
        name = self.path.strip("/")
        if name not in ENDPOINTS:
            self.reply(404, b"unknown endpoint\n")
            return
        mode = self.server.modes[name]
        if mode == "ok":
            self.reply(200, b"ok\n")
        elif mode == "fail":
            self.reply(500, b"simulated failure\n")
        elif mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/a")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif mode == "slow":
            self.send_slow_body()

    def do_POST(self):
        parts = self.path.strip("/").split("/")  # expect ["mode", name, mode]
        if len(parts) != 3 or parts[0] != "mode" or parts[1] not in ENDPOINTS or parts[2] not in MODES:
            self.reply(400, b"use POST /mode/<a|b|c>/<ok|fail|redirect|slow>\n")
            return
        self.server.modes[parts[1]] = parts[2]
        self.reply(200, f"{parts[1]} -> {parts[2]}\n".encode())

    def reply(self, status, body):
        """Send a complete response with the given status and body."""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_slow_body(self):
        """Send 200 headers at once, then trickle the body one byte at a time.

        Each byte arrives within SLOW_BYTE_DELAY_SECONDS, well under any per-read
        socket timeout, so no single read ever times out. Only a deadline on the
        whole request catches this.
        """
        self.send_response(200)
        self.send_header("Content-Length", str(SLOW_BODY_BYTES))
        self.end_headers()
        self.wfile.flush()
        try:
            for _ in range(SLOW_BODY_BYTES):
                time.sleep(SLOW_BYTE_DELAY_SECONDS)
                self.wfile.write(b"x")
                self.wfile.flush()
        except OSError:
            pass  # the client gave up and closed the connection

    def log_message(self, format, *args):
        pass  # suppress per-request access lines so the journal shows the monitor's logs


def make_server(port):
    """Create and return the server; port 0 picks a free port (used by the tests)."""
    # Threading: a slow request on one endpoint must not hold up the others.
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.modes = {name: "ok" for name in ENDPOINTS}
    return server


def main():
    """Parse --port and serve until stopped."""
    parser = argparse.ArgumentParser(description="Local test endpoints for the monitor")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = make_server(args.port)
    print(f"test server listening on 127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
