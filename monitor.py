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

DEFAULT_INTERVAL_SECONDS = 30   # between cycle starts, not between cycle end and next start
DEFAULT_TIMEOUT_SECONDS = 5     # total per check, not per socket read
DEFAULT_ALERT_THRESHOLD = 3
READ_CHUNK_BYTES = 65536        # read the body in chunks so a large response is never held in memory


def log(message):
    """Print one line with a UTC timestamp. Under systemd, stdout goes to journald."""
    # Wall-clock time is right for log timestamps; durations use time.monotonic().
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    print(f"{stamp} {message}", flush=True)  # flush: don't let lines sit in a buffer before journald sees them


# ---------------------------------------------------------------------------
# 1. HTTP check
# ---------------------------------------------------------------------------

@dataclass
class CheckResult:
    """Outcome of one check. Exactly one of status and error is set."""
    ok: bool                # True only for HTTP 2xx
    status: int | None      # HTTP status, if a full response arrived
    error: str | None       # short error type, if there was no usable response
    elapsed_ms: int


def classify_error(exc):
    """Return a short error type for the log, such as "dns_error" or "timeout".

    Order matters: gaierror, ConnectionRefusedError and SSLError are all
    subclasses of OSError, so they must be checked before OSError.
    """
    if isinstance(exc, socket.gaierror):
        return "dns_error"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, ssl.SSLError):          # includes certificate verification failure
        return "tls_error"
    if isinstance(exc, TimeoutError):          # socket.timeout is an alias of TimeoutError
        return "timeout"
    if isinstance(exc, OSError):               # e.g. connection reset, network unreachable
        return "connection_error"
    if isinstance(exc, http.client.HTTPException):  # malformed or truncated HTTP response
        return "protocol_error"
    return "unexpected_error"


def http_get_status(url, timeout, shared):
    """GET the URL, read the whole body and return the HTTP status code.

    Runs in the worker thread started by check_endpoint. http.client never
    follows redirects, so a 3xx comes back as a plain status. The socket
    timeout bounds each socket operation (not the DNS lookup); the caller
    enforces the total deadline. Exceptions propagate to the caller.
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
        conn.connect()  # DNS lookup, TCP connect and, for HTTPS, the TLS handshake
        # Save the socket now: getresponse() sets conn.sock to None when the
        # server will close the connection, and the caller needs it at the deadline.
        shared["sock"] = conn.sock
        conn.request("GET", path)
        response = conn.getresponse()
        # Read the body inside the deadline, so a fast 200 followed by a
        # stalled body still counts as a timeout.
        while response.read(READ_CHUNK_BYTES):
            pass
        return response.status
    finally:
        conn.close()


def abort_socket(sock):
    """Shut down a timed-out worker's socket so its blocked read returns at once.

    Without this, a server that trickles bytes could keep the worker thread
    alive long after the deadline, and threads would pile up during an outage.
    """
    if sock is None:
        # connect() hasn't returned yet, so there is nothing to close. A slow
        # TCP connect or TLS handshake ends at the socket timeout; a slow DNS
        # lookup cannot be interrupted and lasts until the resolver gives up.
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)  # close() alone may not wake a read blocked in another thread
    except OSError:
        pass  # the worker already closed it
    sock.close()


def check_endpoint(url, timeout):
    """Check one URL and return a CheckResult. Never raises.

    `timeout` caps the whole request: DNS, connect, TLS, sending, response
    headers and body. A socket timeout alone can't do that, because it applies
    to each read separately and not at all to DNS, so the request runs in a
    worker thread and we wait for it at most `timeout` seconds.
    """
    outcome = {}  # the worker writes "status" or "error" here
    shared = {}   # the worker saves its socket here once connected

    def worker():
        try:
            outcome["status"] = http_get_status(url, timeout, shared)
        except Exception as exc:  # any failure is a failed check, never a crashed monitor
            outcome["error"] = classify_error(exc)

    start = time.monotonic()  # monotonic: elapsed time is unaffected by system clock changes
    # daemon=True: a worker stuck in DNS can't stop the process from exiting.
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
    """Alert state for one endpoint. Kept in memory only, so it resets when the monitor restarts."""
    failures: int = 0       # consecutive failures
    alerting: bool = False  # True while an ALERT is open for the current outage


def update_state(state, ok, threshold):
    """Apply one check result to `state`. Returns "ALERT", "RECOVERY" or None."""
    if ok:
        state.failures = 0
        if state.alerting:
            state.alerting = False  # clearing it lets a later outage alert again
            return "RECOVERY"
        return None  # no RECOVERY unless an alert was actually sent
    state.failures += 1
    if state.failures >= threshold and not state.alerting:
        state.alerting = True  # suppresses further alerts for the rest of this outage
        return "ALERT"
    return None  # below threshold, or alert already open for this outage


# ---------------------------------------------------------------------------
# 3. Scheduler
# ---------------------------------------------------------------------------

def run_cycle(endpoints, states, timeout, threshold):
    """Check each endpoint once, in order, and log the results.

    check_endpoint never raises, so one failing endpoint never stops the others.
    """
    for endpoint in endpoints:
        name = endpoint["name"]  # log by name only: a URL may contain credentials or tokens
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
    """Return (next start time not in the past, number of ticks skipped).

    If the cycle overran, the missed ticks are skipped rather than run back to
    back, so the monitor never tries to catch up with a burst of cycles.
    """
    scheduled += interval
    skipped = 0
    while scheduled < now:
        scheduled += interval
        skipped += 1
    return scheduled, skipped


def run_forever(config):
    """Run one cycle per interval until the process is stopped.

    Cycles never overlap because they run in this single thread. Start times
    are fixed ticks on the monotonic clock rather than "sleep `interval` after
    each cycle", so the schedule doesn't drift by the length of each cycle.
    """
    endpoints = config["endpoints"]
    interval = config["interval_seconds"]
    timeout = config["timeout_seconds"]
    threshold = config["alert_threshold"]

    # In memory only: failure counts and open alerts are lost on restart.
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
    """Read the JSON config, fill in defaults and return it as a dict.

    Raises ValueError for a config that cannot work, so a bad config fails at
    startup instead of misbehaving later.
    """
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    config.setdefault("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    config.setdefault("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    config.setdefault("alert_threshold", DEFAULT_ALERT_THRESHOLD)

    endpoints = config["endpoints"]
    names = [endpoint["name"] for endpoint in endpoints]
    if len(set(names)) != len(names):  # names key the alert state, so they must be unique
        raise ValueError("endpoint names must be unique")
    for endpoint in endpoints:
        if urlsplit(endpoint["url"]).scheme not in ("http", "https"):
            raise ValueError(f"endpoint {endpoint['name']}: URL must start with http:// or https://")
    # Worst case, every check uses its full timeout; that must still fit in one interval.
    if len(endpoints) * config["timeout_seconds"] >= config["interval_seconds"]:
        raise ValueError("number of endpoints x timeout_seconds must be less than "
                         "interval_seconds, so a cycle always fits")
    return config


def main():
    """Parse --config, load the config and run the monitor until stopped."""
    parser = argparse.ArgumentParser(description="Simple HTTP availability monitor")
    parser.add_argument("--config", default="config.json", help="path to the JSON config")
    args = parser.parse_args()
    config = load_config(args.config)
    try:
        run_forever(config)
    except KeyboardInterrupt:  # Ctrl-C when run by hand; systemd stops it with SIGTERM instead
        log("STOP")


if __name__ == "__main__":
    main()
