#!/usr/bin/env python3
"""Availability monitor: checks configured HTTP endpoints on a fixed interval.

Standard library only. Three separate parts:
  1. check_endpoint - one HTTP GET with a hard deadline on the whole request
  2. update_state   - per-endpoint consecutive-failure and alert logic
  3. run_forever    - non-overlapping, fixed-interval scheduler
"""

import argparse
import http.client
import json
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

DEFAULT_INTERVAL_SECONDS = 30
DEFAULT_TIMEOUT_SECONDS = 5
DEFAULT_ALERT_THRESHOLD = 3
READ_CHUNK_BYTES = 65536


def log(message):
    """Print one line with a UTC timestamp. Under systemd, stdout goes to journald."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    print(f"{stamp} {message}", flush=True)


# ---------------------------------------------------------------------------
# 1. HTTP check
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    ok: bool                # True only for HTTP 2xx
    status: int | None      # HTTP status, if a full response arrived
    error: str | None       # short error type, if there was no usable response
    elapsed_ms: int


def classify_error(exc):
    """Map an exception to a short error type for the log. Order matters:
    gaierror, ConnectionRefusedError and SSLError are all subclasses of OSError."""
    if isinstance(exc, socket.gaierror):
        return "dns_error"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, ssl.SSLError):          # includes certificate verification failure
        return "tls_error"
    if isinstance(exc, TimeoutError):          # socket.timeout is an alias of TimeoutError
        return "timeout"
    if isinstance(exc, OSError):
        return "connection_error"
    if isinstance(exc, http.client.HTTPException):
        return "protocol_error"
    return "unexpected_error"


def http_get_status(url, timeout, shared):
    """Runs in the worker thread. GET the URL, read the whole body, return the status.

    http.client never follows redirects, so a 3xx comes back as a plain status.
    The socket timeout limits each blocking operation; the caller enforces the total.
    """
    parts = urlsplit(url)
    if parts.scheme == "https":
        context = ssl.create_default_context()  # verifies certificate and hostname
        conn = http.client.HTTPSConnection(parts.hostname, parts.port,
                                           timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    try:
        conn.connect()
        # Save the socket now: getresponse() sets conn.sock to None when the
        # server will close the connection, and the caller needs it at the deadline.
        shared["sock"] = conn.sock
        conn.request("GET", path)
        response = conn.getresponse()
        while response.read(READ_CHUNK_BYTES):  # read and discard the body
            pass
        return response.status
    finally:
        conn.close()


def abort_socket(sock):
    """Wake a worker that is blocked reading, so its thread ends instead of piling up."""
    if sock is None:
        return  # worker is still in DNS or connect(); only the socket timeout can end it
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already closed by the worker
    sock.close()


def check_endpoint(url, timeout):
    """Check one URL. Never raises. `timeout` caps the whole request:
    DNS, connect, TLS, sending, response headers and body."""
    outcome = {}  # the worker writes "status" or "error" here
    shared = {}   # the worker saves its socket here once connected

    def worker():
        try:
            outcome["status"] = http_get_status(url, timeout, shared)
        except Exception as exc:
            outcome["error"] = classify_error(exc)

    start = time.monotonic()
    thread = threading.Thread(target=worker, name="check-worker", daemon=True)
    thread.start()
    thread.join(timeout)
    elapsed_ms = round((time.monotonic() - start) * 1000)

    if thread.is_alive():  # deadline passed
        abort_socket(shared.get("sock"))
        return CheckResult(ok=False, status=None, error="timeout", elapsed_ms=elapsed_ms)
    if "error" in outcome:
        return CheckResult(ok=False, status=None, error=outcome["error"], elapsed_ms=elapsed_ms)
    status = outcome["status"]
    return CheckResult(ok=200 <= status <= 299, status=status, error=None, elapsed_ms=elapsed_ms)


# ---------------------------------------------------------------------------
# 2. Alert state
# ---------------------------------------------------------------------------

@dataclass
class EndpointState:
    failures: int = 0       # consecutive failures
    alerting: bool = False  # True while an ALERT is open for the current outage


def update_state(state, ok, threshold):
    """Apply one check result. Returns "ALERT", "RECOVERY" or None."""
    if ok:
        state.failures = 0
        if state.alerting:
            state.alerting = False
            return "RECOVERY"
        return None
    state.failures += 1
    if state.failures >= threshold and not state.alerting:
        state.alerting = True
        return "ALERT"
    return None  # below threshold, or alert already open for this outage


# ---------------------------------------------------------------------------
# 3. Scheduler
# ---------------------------------------------------------------------------

def run_cycle(endpoints, states, timeout, threshold):
    """Check each endpoint once, in order. One failure never stops the others."""
    for endpoint in endpoints:
        name = endpoint["name"]
        result = check_endpoint(endpoint["url"], timeout)
        state = states[name]
        event = update_state(state, result.ok, threshold)
        if result.status is not None:
            outcome = f"status={result.status}"
        else:
            outcome = f"error={result.error}"
        log(f"CHECK endpoint={name} {outcome} elapsed_ms={result.elapsed_ms} "
            f"consecutive_failures={state.failures}")
        if event:
            log(f"{event} endpoint={name} consecutive_failures={state.failures}")


def next_tick(scheduled, now, interval):
    """Return (next start time not in the past, number of ticks skipped)."""
    scheduled += interval
    skipped = 0
    while scheduled < now:
        scheduled += interval
        skipped += 1
    return scheduled, skipped


def run_forever(config):
    """Start one cycle per interval on fixed monotonic ticks. Cycles never overlap
    because they run in this single thread; if one overruns, missed ticks are skipped."""
    endpoints = config["endpoints"]
    interval = config["interval_seconds"]
    timeout = config["timeout_seconds"]
    threshold = config["alert_threshold"]
    states = {endpoint["name"]: EndpointState() for endpoint in endpoints}
    log(f"START endpoints={len(endpoints)} interval_s={interval} "
        f"timeout_s={timeout} alert_threshold={threshold}")

    scheduled = time.monotonic()
    while True:
        cycle_start = time.monotonic()
        run_cycle(endpoints, states, timeout, threshold)
        now = time.monotonic()
        scheduled, skipped = next_tick(scheduled, now, interval)
        if skipped:
            log(f"OVERRUN cycle_ms={round((now - cycle_start) * 1000)} skipped_ticks={skipped}")
        time.sleep(max(0, scheduled - time.monotonic()))


# ---------------------------------------------------------------------------
# Config and entry point
# ---------------------------------------------------------------------------

def load_config(path):
    """Read the JSON config, fill defaults and reject configs that cannot work."""
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    config.setdefault("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    config.setdefault("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    config.setdefault("alert_threshold", DEFAULT_ALERT_THRESHOLD)

    endpoints = config["endpoints"]
    names = [endpoint["name"] for endpoint in endpoints]
    if len(set(names)) != len(names):
        raise ValueError("endpoint names must be unique")
    for endpoint in endpoints:
        if urlsplit(endpoint["url"]).scheme not in ("http", "https"):
            raise ValueError(f"endpoint {endpoint['name']}: URL must start with http:// or https://")
    if len(endpoints) * config["timeout_seconds"] >= config["interval_seconds"]:
        raise ValueError("number of endpoints x timeout_seconds must be less than "
                         "interval_seconds, so a cycle always fits")
    return config


def main():
    parser = argparse.ArgumentParser(description="Simple HTTP availability monitor")
    parser.add_argument("--config", default="config.json", help="path to the JSON config")
    args = parser.parse_args()
    config = load_config(args.config)
    try:
        run_forever(config)
    except KeyboardInterrupt:
        log("STOP")


if __name__ == "__main__":
    main()
