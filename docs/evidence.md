# VM evidence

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
