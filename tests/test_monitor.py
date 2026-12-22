"""Tests for monitor.py. Run from the repo root: python -m unittest -v"""

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import monitor
import test_server

SERVER = None
BASE_URL = None


def setUpModule():
    """Start one test server on a free port for every test in this file."""
    global SERVER, BASE_URL
    SERVER = test_server.make_server(0)
    BASE_URL = f"http://127.0.0.1:{SERVER.server_address[1]}"
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    SERVER.shutdown()
    SERVER.server_close()


def free_port():
    """A port with nothing listening on it, for connection-refused tests."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def count_workers():
    """Number of monitor worker threads still alive (they are named check-worker)."""
    return sum(1 for t in threading.enumerate() if t.name == "check-worker")


class AlertStateTests(unittest.TestCase):
    """Sequence tests: no network, no waiting. "F" = failure, "S" = success."""

    def run_sequence(self, sequence):
        """Feed the results to a fresh state and return the event from each step."""
        state = monitor.EndpointState()
        return [monitor.update_state(state, step == "S", threshold=3) for step in sequence]

    def test_fail_fail_success_fail_fail_gives_no_alert(self):
        self.assertEqual(self.run_sequence("FFSFF"), [None] * 5)

    def test_one_alert_no_repeat_then_one_recovery(self):
        events = self.run_sequence("FFFFSS")
        self.assertEqual(events, [None, None, "ALERT", None, "RECOVERY", None])

    def test_second_outage_alerts_again(self):
        events = self.run_sequence("FFFSFFF")
        self.assertEqual(events, [None, None, "ALERT", "RECOVERY", None, None, "ALERT"])


class HttpCheckTests(unittest.TestCase):
    """Real HTTP against the local test server."""

    def setUp(self):
        SERVER.modes.update(a="ok", b="ok", c="ok")  # tests share one server, so reset its modes

    def test_200_is_success(self):
        result = monitor.check_endpoint(BASE_URL + "/a", timeout=1)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, 200)

    def test_500_is_failure(self):
        SERVER.modes["a"] = "fail"
        result = monitor.check_endpoint(BASE_URL + "/a", timeout=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, 500)

    def test_redirect_is_failure_and_not_followed(self):
        SERVER.modes["a"] = "redirect"
        result = monitor.check_endpoint(BASE_URL + "/a", timeout=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, 302)

    def test_stalled_body_is_timeout(self):
        """200 headers arrive at once but the body trickles: still a timeout."""
        SERVER.modes["a"] = "slow"
        result = monitor.check_endpoint(BASE_URL + "/a", timeout=0.5)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "timeout")
        # Ended by our 0.5 s deadline, not by the server's ~10 s body.
        self.assertGreaterEqual(result.elapsed_ms, 450)
        self.assertLess(result.elapsed_ms, 1500)

    def test_worker_thread_ends_after_timeout(self):
        """Closing the saved socket at the deadline ends the worker thread."""
        SERVER.modes["a"] = "slow"
        # Compare with the count before, not zero: the slow-DNS test's worker
        # can still be sleeping, and nothing can interrupt it.
        before = count_workers()
        monitor.check_endpoint(BASE_URL + "/a", timeout=0.5)
        deadline = time.monotonic() + 1
        while count_workers() > before and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertLessEqual(count_workers(), before)

    def test_slow_dns_is_capped(self):
        """getaddrinfo has no timeout of its own; the thread deadline caps it."""
        def slow_lookup(*args, **kwargs):
            time.sleep(2)
            raise socket.gaierror("simulated slow DNS")

        # The patch is process-wide, so it also applies inside the worker thread;
        # no real DNS lookup happens.
        with mock.patch("socket.getaddrinfo", side_effect=slow_lookup):
            result = monitor.check_endpoint("http://slow-dns.example/", timeout=0.5)
        self.assertEqual(result.error, "timeout")
        self.assertLess(result.elapsed_ms, 1500)

    def test_connection_refused(self):
        # Timeout 5 s: Windows retries a refused localhost connect for about 2 s.
        result = monitor.check_endpoint(f"http://127.0.0.1:{free_port()}/", timeout=5)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "connection_refused")


class CycleTests(unittest.TestCase):

    def test_one_failing_endpoint_does_not_stop_the_others(self):
        SERVER.modes.update(a="ok", c="ok")
        # The dead endpoint is checked first, so the healthy ones run after a failure.
        # Timeout 5 s so Windows reports connection_refused rather than timeout.
        endpoints = [
            {"name": "down", "url": f"http://127.0.0.1:{free_port()}/"},
            {"name": "a", "url": BASE_URL + "/a"},
            {"name": "c", "url": BASE_URL + "/c"},
        ]
        states = {e["name"]: monitor.EndpointState() for e in endpoints}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            for _ in range(3):
                monitor.run_cycle(endpoints, states, timeout=5, threshold=3)
        lines = output.getvalue().splitlines()

        self.assertEqual(len([l for l in lines if " CHECK " in l]), 9)  # 3 cycles x 3 endpoints
        self.assertEqual(len([l for l in lines if "ALERT endpoint=down" in l]), 1)
        self.assertEqual(len([l for l in lines if "CHECK endpoint=a status=200" in l]), 3)
        self.assertEqual(len([l for l in lines if "CHECK endpoint=c status=200" in l]), 3)
        self.assertEqual(states["a"].failures, 0)
        self.assertEqual(states["down"].failures, 3)


class SchedulerTests(unittest.TestCase):

    def test_cycle_within_interval_skips_nothing(self):
        self.assertEqual(monitor.next_tick(0, 1.5, 2), (2, 0))

    def test_overrun_skips_missed_ticks(self):
        # Cycle started at 0 and ended at 7.5 with a 2 s interval:
        # ticks 2, 4 and 6 were missed, next start is 8.
        self.assertEqual(monitor.next_tick(0, 7.5, 2), (8, 3))


class ConfigTests(unittest.TestCase):

    def test_shipped_configs_load(self):
        for path in ("config.json", "config.demo.json"):
            config = monitor.load_config(path)
            self.assertEqual(config["alert_threshold"], 3)
            self.assertEqual(len(config["endpoints"]), 3)

    def test_rejects_cycle_that_cannot_fit(self):
        # 3 endpoints x 1 s timeout = 3 s, which can't fit in a 2 s interval.
        config = {"interval_seconds": 2, "timeout_seconds": 1,
                  "endpoints": [{"name": n, "url": "http://127.0.0.1/"} for n in "abc"]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(config, f)
        try:
            with self.assertRaises(ValueError):
                monitor.load_config(f.name)
        finally:
            os.remove(f.name)


if __name__ == "__main__":
    unittest.main()
