# availability-monitor

A small HTTP availability monitor (Scenario 2, Cloud Architecture and SRE demo). It checks three endpoints on a fixed interval, logs every check, and raises one ALERT per outage and one RECOVERY after it. It runs unattended under systemd on an OCI Always Free VM. Python 3.12, standard library only.

## Architecture

```
 Evaluator / candidate laptop
        |  SSH (TCP 22) only, from <YOUR_IP>/32
        v
+--------------------------- OCI VM (Ubuntu 24.04, E2.1.Micro) ---------------------------+
|  OCI security list: ingress TCP 22 from <YOUR_IP>/32 only                                 |
|  Host firewall (iptables): allow 22 + loopback, reject everything else                    |
|                                                                                           |
|   systemd                                                                                 |
|    |-- availability-monitor.service (user availmon)                                       |
|    |      monitor.py --config config.json                                                 |
|    |        every interval: GET /a, /b, /c in order  ------------+                        |
|    |                                                             |  127.0.0.1:8080        |
|    |-- test-server.service (user availmon)                       v                        |
|           test_server.py: /a /b /c, modes ok|fail|redirect|slow                          |
|                                                                                           |
|   stdout of both services --> journald  (journalctl -u availability-monitor)              |
+-------------------------------------------------------------------------------------------+
```

Nothing listens on a public interface except SSH. The test server binds to 127.0.0.1 only.

## Files

| File | Purpose |
|---|---|
| `monitor.py` | Monitor: HTTP check (`check_endpoint`), alert state (`update_state`), scheduler (`run_forever`) |
| `test_server.py` | Local test endpoints that can be switched while running |
| `config.json` | Default config: 30 s interval, 5 s timeout, alert threshold 3 |
| `config.demo.json` | Demo config: 2 s interval, 0.5 s timeout, alert threshold 3 |
| `tests/test_monitor.py` | Unit tests (`unittest`) |
| `deploy/*.service` | systemd units for both services |

## Prerequisites

- Python 3.12 (Ubuntu 24.04 default `python3`). No third-party packages.
- An OCI VM with SSH access, and `sudo` on it.
- Locally: Python 3.12+ and an SSH client (Windows OpenSSH includes `ssh` and `scp`).

## Run and test locally

```
python -m unittest -v                          # 15 tests, about 10 s
python test_server.py                          # terminal 1
python monitor.py --config config.demo.json    # terminal 2
curl -X POST http://127.0.0.1:8080/mode/b/fail # terminal 3: switch an endpoint
curl -X POST http://127.0.0.1:8080/mode/b/ok
```

Modes are `ok` (200), `fail` (500), `redirect` (302) and `slow` (200 headers, then a body that trickles for about 10 s).

**Windows note:** Windows retries a refused localhost connection for about 2 s before it reports an error. With the demo config's 0.5 s timeout, a refused port therefore shows as `error=timeout` on Windows. On Linux it shows as `error=connection_refused`.

## Deploy on the VM

Copy `monitor.py`, `test_server.py`, both configs, `deploy/` and `tests/` to `~/availability-monitor` on the VM, then:

```
cd ~/availability-monitor
python3 -m unittest -v
sudo useradd --system --no-create-home --shell /usr/sbin/nologin availmon
sudo install -d -m 755 /opt/availability-monitor
sudo install -m 644 monitor.py test_server.py config.json config.demo.json /opt/availability-monitor/
sudo install -m 644 deploy/availability-monitor.service deploy/test-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now test-server availability-monitor
```

The code is owned by root and only readable by `availmon`, so the service user cannot change its own code.

Switch to the 2 s demo config with a drop-in, and back again:

```
sudo mkdir -p /etc/systemd/system/availability-monitor.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/bin/python3 /opt/availability-monitor/monitor.py --config /opt/availability-monitor/config.demo.json\n' \
  | sudo tee /etc/systemd/system/availability-monitor.service.d/demo.conf
sudo systemctl daemon-reload && sudo systemctl restart availability-monitor

# back to the 30 s default
sudo rm -r /etc/systemd/system/availability-monitor.service.d
sudo systemctl daemon-reload && sudo systemctl restart availability-monitor
```

## Start, stop, logs

```
sudo systemctl start availability-monitor
sudo systemctl stop availability-monitor          # intentional stop: not restarted
systemctl status availability-monitor test-server
journalctl -u availability-monitor -f             # follow monitor logs
journalctl -u availability-monitor -b             # logs since this boot
```

Log format, one line per check:

```
<UTC timestamp> CHECK endpoint=b status=500 elapsed_ms=2 consecutive_failures=3
<UTC timestamp> ALERT endpoint=b consecutive_failures=3
<UTC timestamp> RECOVERY endpoint=b consecutive_failures=0
<UTC timestamp> OVERRUN cycle_ms=7500 skipped_ticks=3
```

Endpoints are logged by name only, never by URL, so credentials or tokens in a URL cannot reach the logs.

## Verify (demo script)

With the demo config active and `journalctl -u availability-monitor -f` open in one SSH session, run the following in a second session:

| Step | Command | Expected |
|---|---|---|
| Healthy | (none) | `status=200` for a, b and c every 2 s |
| Outage | `curl -X POST http://127.0.0.1:8080/mode/b/fail` | b: failures 1, 2, 3, then exactly one `ALERT`. The 4th failure has no new ALERT. a and c stay 200. |
| Recovery | `curl -X POST http://127.0.0.1:8080/mode/b/ok` | exactly one `RECOVERY endpoint=b` |
| Timeout | `curl -X POST http://127.0.0.1:8080/mode/c/slow` | c: `error=timeout elapsed_ms≈500` |
| Redirect | `curl -X POST http://127.0.0.1:8080/mode/a/redirect` | a: `status=302`, counted as a failure |
| Refused | `sudo systemctl stop test-server` | all three: `error=connection_refused`. The monitor keeps running. |
| Crash | `sudo systemctl kill -s SIGKILL availability-monitor` | systemd restarts it after about 2 s and a new `START` line appears |
| Reboot | `sudo reboot`, reconnect, `systemctl is-active test-server availability-monitor` | both `active`. `journalctl -u availability-monitor -b` shows checks since boot. |

Reset the modes afterwards with `.../mode/<name>/ok`, and start the test server again with `sudo systemctl start test-server`.

The unit tests also cover these sequences without waiting in real time:
- fail, fail, success, fail, fail gives no alert
- an alert, no repeat, then one recovery
- a second outage alerts again
- timeout, connection refused and redirect
- one failing endpoint does not stop the others

## Cloud network rules and host firewall

- **OCI security list (cloud firewall):**
  - Ingress: TCP 22 from `<YOUR_IP>/32` only, with key-only SSH login.
  - No application port is opened, because the endpoints are local and the monitor accepts no connections.
- **Host firewall:**
  - The Ubuntu OCI image ships iptables rules (`/etc/iptables/rules.v4`, loaded by `netfilter-persistent`). They accept loopback, established traffic, ICMP and TCP 22, and reject the rest.
  - No change is needed: the monitor talks to the test server over loopback.
  - Check with `sudo iptables -S INPUT` and `sudo ss -tln`. The test server should show on `127.0.0.1:8080` only.
  - `rpcbind` (part of the stock image) listens on port 111 on all interfaces. It is not reachable from outside: the host firewall rejects it and the security list does not allow it.
  - Don't enable `ufw` on OCI Ubuntu images: it conflicts with these preinstalled rules.

## Key decisions

- **Timeout covers the whole request:**
  - Each check runs in a worker thread, and the monitor waits at most `timeout_seconds` for it. A socket timeout alone limits each read, so a server that trickles bytes, or a slow DNS lookup, could hold a check far longer.
  - The worker reads the full body, so a fast 200 followed by a stalled body still counts as a timeout.
  - At the deadline the monitor shuts down the worker's socket, saved right after `connect()`, so stuck threads don't pile up.
- **No redirects, TLS verified:**
  - `http.client` never follows redirects, so a 3xx is a failure.
  - HTTPS uses `ssl.create_default_context()`, which verifies the certificate and hostname.
- **Scheduling:**
  - A single thread checks the endpoints one after another, so cycles cannot overlap.
  - Cycles start on fixed ticks of the monotonic clock, so the schedule doesn't drift.
  - **Overrun behavior:** if a cycle ends after the next tick, the missed ticks are skipped, an `OVERRUN` line is logged, and the next cycle starts at the next future tick.
  - The config is rejected at startup if number of endpoints × timeout ≥ interval.
- **Alert logic:**
  - `update_state` is a pure function, so it can be tested with sequences.
  - An `alerting` flag suppresses repeat alerts, and is cleared on recovery so a later outage alerts again.
- **systemd:**
  - `Restart=on-failure` restarts the monitor after a crash, but not after `systemctl stop`.
  - Both services run as a non-root system user with light sandboxing.
  - The monitor uses `Wants=` (not `Requires=`) on the test server, so stopping the test server never stops the monitor.

## Known limitations

- **State is in memory.**
  - A monitor restart resets all failure counts and open alerts.
  - An outage that continues across a restart alerts again after 3 more failures.
  - An outage that ends while the monitor is down gets no RECOVERY.
- **Some worker threads can't be interrupted.** A worker still in DNS lookup or connect (including the TLS handshake) has no socket to close yet.
  - The check still reports `timeout` on time.
  - That thread ends only when the resolver or the socket timeout gives up.
- **Alerts are only log lines.** There is no email or paging.
- **No high availability.**
  - The monitor runs on one VM; if the VM or systemd fails, nothing alerts. A process restart is not health checking, and neither is HA.
  - Monitoring the monitor would need an external check, such as a heartbeat to another system or an OCI Monitoring alarm on the instance.
- **Only the HTTP status is checked.** Success means 2xx; the body content is not inspected.
- **No authentication on the test server's mode switch.** It is reachable only from the VM itself (loopback).
- **A bad config crash-loops.** systemd stops retrying after 5 failed starts in 10 s (its default start limit); check `systemctl status`.
- **Timestamp format.** Timestamps are ISO 8601 UTC with a `+00:00` suffix.

## Cleanup

```
sudo systemctl disable --now availability-monitor test-server
sudo rm -f /etc/systemd/system/availability-monitor.service /etc/systemd/system/test-server.service
sudo rm -rf /etc/systemd/system/availability-monitor.service.d
sudo systemctl daemon-reload
sudo rm -rf /opt/availability-monitor
sudo userdel availmon
rm -rf ~/availability-monitor
```

The VM itself is Always Free. Terminate it in the OCI console if it is no longer needed.

## AI assistance disclosure

Built with Claude Code and planned with Claude. I directed the design, ran the tests and deployment, and reviewed the code.

## VM evidence

Captured on the OCI VM on 2026-12-21: Ubuntu 24.04.5 LTS, Python 3.12.3, VM.Standard.E2.1.Micro. The excerpts are trimmed; IP addresses and login banners have been removed.

**Unit tests on the VM**
```
$ python3 --version
Python 3.12.3
$ python3 -m unittest -v
...
Ran 15 tests in 2.069s

OK
```

**Both services running** (`systemd-analyze verify` on both units printed no warnings)
```
$ systemctl status test-server availability-monitor --no-pager
● test-server.service - Local test endpoints for the availability monitor (127.0.0.1:8080)
     Loaded: loaded (/etc/systemd/system/test-server.service; enabled; preset: enabled)
     Active: active (running) since Mon 2026-12-21 22:58:23 UTC; 7s ago
     Memory: 9.6M (peak: 9.7M)
● availability-monitor.service - Availability monitor for three HTTP endpoints
     Loaded: loaded (/etc/systemd/system/availability-monitor.service; enabled; preset: enabled)
     Active: active (running) since Mon 2026-12-21 22:58:23 UTC; 7s ago
     Memory: 10.7M (peak: 11.0M)
```

**ALERT and RECOVERY** (demo config, `b` set to `fail`, then back to `ok`; `a` and `c` lines are trimmed except where shown)
```
2026-12-21T23:02:12.635+00:00 CHECK endpoint=b status=200 elapsed_ms=1 consecutive_failures=0
2026-12-21T23:02:14.635+00:00 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=1
2026-12-21T23:02:16.635+00:00 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=2
2026-12-21T23:02:18.634+00:00 CHECK endpoint=a status=200 elapsed_ms=1 consecutive_failures=0
2026-12-21T23:02:18.635+00:00 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=3
2026-12-21T23:02:18.635+00:00 ALERT endpoint=b consecutive_failures=3
2026-12-21T23:02:18.636+00:00 CHECK endpoint=c status=200 elapsed_ms=1 consecutive_failures=0
2026-12-21T23:02:20.635+00:00 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=4
2026-12-21T23:02:22.634+00:00 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=5
2026-12-21T23:02:24.635+00:00 CHECK endpoint=b status=200 elapsed_ms=1 consecutive_failures=0
2026-12-21T23:02:24.635+00:00 RECOVERY endpoint=b consecutive_failures=0
2026-12-21T23:02:26.635+00:00 CHECK endpoint=b status=200 elapsed_ms=1 consecutive_failures=0
```
Over the whole run there was exactly one ALERT and one RECOVERY. Failures 4 and 5 did not alert again, and `a` and `c` stayed at 200 on every cycle.

**Restart after SIGKILL: about 2 s** (matches `RestartSec=2`)
```
$ sudo systemctl kill -s SIGKILL availability-monitor
$ systemctl show availability-monitor -p ActiveState -p NRestarts
NRestarts=1
ActiveState=active
23:04:06 systemd[1]: availability-monitor.service: Main process exited, code=killed, status=9/KILL
23:04:06 systemd[1]: availability-monitor.service: Failed with result 'signal'.
23:04:08 systemd[1]: availability-monitor.service: Scheduled restart job, restart counter is at 1.
23:04:08 systemd[1]: Started availability-monitor.service - Availability monitor for three HTTP endpoints.
2026-12-21T23:04:08.816+00:00 START endpoints=3 interval_s=2 timeout_s=0.5 alert_threshold=3
2026-12-21T23:04:08.820+00:00 CHECK endpoint=a status=200 elapsed_ms=4 consecutive_failures=0
```

**After reboot: both services active, first check about 30 s after boot**
```
$ uptime -s
2026-12-21 23:05:16
$ systemctl is-active test-server availability-monitor
active
active
$ systemctl is-enabled test-server availability-monitor
enabled
enabled
$ journalctl -b -u availability-monitor --no-pager -o cat | head -3
Started availability-monitor.service - Availability monitor for three HTTP endpoints.
2026-12-21T23:05:46.631+00:00 START endpoints=3 interval_s=2 timeout_s=0.5 alert_threshold=3
2026-12-21T23:05:46.715+00:00 CHECK endpoint=a status=200 elapsed_ms=84 consecutive_failures=0
```
The time is measured from the kernel boot time (`uptime -s`) to the first CHECK. The cause of the 30 s was not investigated. It is probably the wait for `network-online.target` at boot.

**Host firewall and listening ports**
```
$ sudo iptables -S INPUT
-P INPUT ACCEPT
-A INPUT -m state --state RELATED,ESTABLISHED -j ACCEPT
-A INPUT -p icmp -j ACCEPT
-A INPUT -i lo -j ACCEPT
-A INPUT -p tcp -m state --state NEW -m tcp --dport 22 -j ACCEPT
-A INPUT -j REJECT --reject-with icmp-host-prohibited
$ sudo ss -tln
State   Recv-Q  Send-Q  Local Address:Port   Peer Address:Port
LISTEN  0       4096          0.0.0.0:22          0.0.0.0:*
LISTEN  0       4096          0.0.0.0:111         0.0.0.0:*
LISTEN  0       5           127.0.0.1:8080        0.0.0.0:*
LISTEN  0       4096    127.0.0.53%lo:53          0.0.0.0:*
LISTEN  0       4096       127.0.0.54:53          0.0.0.0:*
LISTEN  0       4096             [::]:22             [::]:*
LISTEN  0       4096             [::]:111            [::]:*
```
- The test server listens on loopback only, and the monitor opens no listening port.
- `rpcbind` listens on 111, but the final REJECT rule blocks it and the security list does not allow it.
- The IPv6 firewall (`ip6tables`) was not captured.

**Not yet captured on the VM**
- [ ] Timeout (`slow`), redirect and connection-refused log lines. These are covered by the unit tests, which passed on the VM.
- [ ] OCI security list ingress rules (screenshot with the IP redacted)
