# availability-monitor

A small HTTP availability monitor (Scenario 2). It checks three endpoints on a fixed interval, logs every check, and raises one ALERT per outage and one RECOVERY after it. It runs under systemd on an OCI Always Free VM. Python standard library only.

## Architecture

```mermaid
flowchart TB
    laptop["My laptop"]
    seclist["OCI security list<br/>only TCP 22, only from my IP"]

    subgraph vm["OCI VM: Ubuntu 24.04, E2.1.Micro"]
        fw["Host firewall (iptables)<br/>only port 22 from outside"]
        subgraph sd["systemd: starts at boot, restarts after a crash"]
            monitor["Monitor<br/>3 failures in a row = 1 ALERT<br/>next success = 1 RECOVERY"]
            server["Test server, 127.0.0.1:8080<br/>/a, /b, /c<br/>ok, fail, redirect, slow"]
        end
        logs[("journald logs")]
    end

    laptop -->|SSH| seclist --> fw
    monitor -->|"GET a, b, c in order<br/>every 30 s (demo: 2 s)"| server
    monitor -->|"every check, ALERT, RECOVERY"| logs
```

Only SSH is reachable from outside the VM. The test server binds to 127.0.0.1.

| File | Purpose |
|---|---|
| `monitor.py` | HTTP check, alert state, scheduler |
| `test_server.py` | Local endpoints that can be switched to fail, redirect or slow |
| `config.json` / `config.demo.json` | 30 s interval, 5 s timeout / 2 s interval, 0.5 s timeout. Both alert after 3 failures. |
| `tests/`, `deploy/` | 15 unit tests, two systemd units |

## Prerequisites

- An Ubuntu 24.04 VM with `sudo`, and Python 3.12 (already in the image)
- An SSH client and key. The OCI security list allows TCP 22 from my IP only.

## Demo

**1. Connect.** Open two PowerShell windows and run this in both. Everything after it runs on the VM.

```powershell
ssh -i <KEY_PATH> ubuntu@<VM_IP>
```

**2. Switch to the 2 s demo config** (window 1, before the demo).

```bash
D=/etc/systemd/system/availability-monitor.service.d
sudo mkdir -p $D
sudo tee $D/demo.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/bin/python3 monitor.py --config config.demo.json
EOF
sudo systemctl daemon-reload
sudo systemctl restart test-server availability-monitor
systemctl is-active test-server availability-monitor
```

**3. Follow the live log** (window 1, leave it running).

```bash
journalctl -u availability-monitor -f -o cat
```

**4. Break things and recover** (window 2, one line at a time).

| Show | Command | Expected in window 1 |
|---|---|---|
| Healthy | none | `status=200` for a, b and c every 2 s |
| Outage | `curl -X POST localhost:8080/mode/b/fail` | b fails 3 times, then one `ALERT`; a and c stay 200 |
| Recovery | `curl -X POST localhost:8080/mode/b/ok` | one `RECOVERY` |
| Crash | `sudo systemctl kill -s SIGKILL availability-monitor` | a new `START` line after about 2 s |

Extra failures, if there is time:

| Show | Command | Expected in window 1 |
|---|---|---|
| Timeout | `curl -X POST localhost:8080/mode/c/slow` | c: `error=timeout`, about 500 ms |
| Redirect | `curl -X POST localhost:8080/mode/a/redirect` | a: `status=302`, counted as a failure |
| Refused | `sudo systemctl stop test-server` | all three: `error=connection_refused`; the monitor keeps running |
| Reset | `sudo systemctl start test-server` | all three recover (modes reset to ok) |

**5. Back to the 30 s default** (after the demo).

```bash
sudo rm -r /etc/systemd/system/availability-monitor.service.d
sudo systemctl daemon-reload
sudo systemctl restart availability-monitor
```

## Setup

From PowerShell, in the repo folder:

```powershell
ssh -i <KEY_PATH> ubuntu@<VM_IP> "mkdir -p availability-monitor"
scp -i <KEY_PATH> -r monitor.py test_server.py config.json config.demo.json deploy tests ubuntu@<VM_IP>:availability-monitor/
```

On the VM:

```bash
cd ~/availability-monitor
python3 -m unittest -v
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin availmon
sudo mkdir -p /opt/availability-monitor
sudo cp *.py *.json /opt/availability-monitor/
sudo cp deploy/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now test-server availability-monitor
```

To run it on a PC instead: `python test_server.py` in one terminal and `python monitor.py --config config.demo.json` in another. In PowerShell, use `curl.exe` instead of `curl`.

## Verification evidence

Captured on the VM on 2026-12-21. Full output is in [docs/evidence.md](docs/evidence.md).

- All 15 unit tests pass.
- An outage on `b` gave exactly one ALERT and one RECOVERY:

```
23:02:14.635 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=1
23:02:16.635 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=2
23:02:18.635 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=3
23:02:18.635 ALERT endpoint=b consecutive_failures=3
23:02:20.635 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=4
23:02:22.634 CHECK endpoint=b status=500 elapsed_ms=1 consecutive_failures=5
23:02:24.635 CHECK endpoint=b status=200 elapsed_ms=1 consecutive_failures=0
23:02:24.635 RECOVERY endpoint=b consecutive_failures=0
```

- After a SIGKILL, systemd restarted the monitor in about 2 s.
- After a reboot, both services came back on their own, with the first check about 30 s after boot.

## Key decisions

- **One deadline for the whole request.** Each check runs in a worker thread with a total time limit, so a server that trickles bytes still times out.
- **Redirects are failures, and TLS is verified.** Only a 2xx counts as healthy.
- **Checks never overlap.** One thread runs them in order on fixed ticks. If a cycle runs long, missed ticks are skipped and logged as `OVERRUN`.
- **One alert per outage.** A flag blocks repeat alerts until the endpoint recovers.
- **Least privilege.** Both services run as a non-root user that can't change its own code. Logs show endpoint names, never URLs, so secrets in a URL can't leak.
- **Two firewalls.** The OCI security list and the VM's iptables rules each allow only SSH in.

## Known limitations

- **State is in memory.** A restart resets failure counts and open alerts.
- **Alerts are only log lines.** There is no email or paging.
- **One VM, no high availability.** If the VM goes down, nothing alerts. That needs an external check.
- **Only the HTTP status is checked,** not the page content.
- **A stuck DNS lookup or connect can't be interrupted.** The check still reports `timeout` on time, but its thread ends later.
- **A bad config crash-loops.** systemd is expected to keep retrying about every 2 s (not tested on the VM).

## Cleanup

This removes everything from the VM.

```bash
sudo systemctl disable --now availability-monitor test-server
sudo rm -rf /etc/systemd/system/availability-monitor.service.d
sudo rm -f /etc/systemd/system/availability-monitor.service
sudo rm -f /etc/systemd/system/test-server.service
sudo systemctl daemon-reload
sudo rm -rf /opt/availability-monitor
sudo userdel availmon
rm -rf ~/availability-monitor
```

Terminate the VM in the OCI console if it is no longer needed.

## AI assistance disclosure

Built with Claude Code and planned with Claude. I directed the design, ran the tests and deployment, and reviewed the code.
