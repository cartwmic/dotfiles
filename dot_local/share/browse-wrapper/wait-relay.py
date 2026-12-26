#!/usr/bin/env python3
"""Wait until browse-relay.service's own `browse serve` answers /version.

Checks MAINPID liveness on every poll, reads the actual listening port from
relay.json (falling back to OPENCODE_BROWSER_PORT / 19988) so a relay bound to
the next free port is accepted, and verifies the /version pid belongs to this
service (same systemd .service cgroup or descendant of MAINPID) so an older
chat-owned relay on the default port is never mistaken for ready.
"""
import json
import os
import sys
import time
import urllib.request


def read_cgroup(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def read_ppid(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def owned_by_service(pid: int, main_pid: int, main_cg: str) -> bool:
    if pid == main_pid:
        return True
    if main_cg.endswith(".service") and read_cgroup(pid) == main_cg:
        return True
    cur = pid
    for _ in range(8):
        if cur <= 1:
            break
        cur = read_ppid(cur)
        if cur == main_pid:
            return True
    return False


def candidate_ports(state_dir: str, cfg_port: int) -> list[int]:
    ports: list[int] = []
    relay_file = os.path.join(state_dir, "browse", "relays", str(cfg_port), "relay.json")
    try:
        with open(relay_file, encoding="utf-8") as fh:
            reported = json.load(fh).get("port")
        if isinstance(reported, int) and reported > 0:
            ports.append(reported)
    except Exception:
        pass
    if cfg_port not in ports:
        ports.append(cfg_port)
    return ports


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    main_pid = int(sys.argv[1])
    state_dir = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    cfg_port = int(os.environ.get("OPENCODE_BROWSER_PORT") or 19988)
    attempts = int(os.environ.get("BROWSE_RELAY_WAIT_ATTEMPTS") or 50)
    main_cg = read_cgroup(main_pid)

    for _ in range(attempts):
        try:
            os.kill(main_pid, 0)
        except OSError:
            return 1
        for port in candidate_ports(state_dir, cfg_port):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/version", timeout=0.2) as resp:
                    data = json.loads(resp.read())
                pid = data.get("pid")
                if isinstance(pid, int) and pid > 0 and owned_by_service(pid, main_pid, main_cg):
                    return 0
            except Exception:
                pass
        time.sleep(0.1)
    return 1


if __name__ == "__main__":
    sys.exit(main())
