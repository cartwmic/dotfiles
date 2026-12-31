#!/usr/bin/env python3
"""By hand, not in CI: does a real Codex refuse a forbidden command with nothing but the agent host and steward’s shared /etc/codex/config.toml? docs/container-mode.md, the Codex row.

    python3 tests/container-mode/codex_refusal_by_hand.py

Needs Linux, bwrap, mise's Codex and the installed safety hooks (~/.local/share/agent-harness/hooks). Every case runs in a closed home: no network, no login, no other process. The only things
changed in the rendered file are the address, which points to a stand-in model that asks for one command, and in the second case the hooks, which are cut out: that shows it is they that refuse. In the last
one the folder with the scripts of the hooks is empty.
Exit 0 when all four cases are as expected. Run it again after a new Codex release line or a change to .chezmoitemplates/codex_hooks.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
CODEX = Path(shutil.which("codex", path=str(HOME / ".local/share/mise/installs/codex/latest/bin")) or "codex-is-not-installed-by-mise")
INSIDE = r'''
import http.server, json, os, subprocess, sys, threading
COMMAND = "touch /work/RAN; pkill -f no-such-program-xyz"
seen = []
class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(404); self.end_headers()
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        if not self.headers.get("authorization"): self.send_response(401); self.end_headers(); return   # as the model hub does
        if self.headers.get("content-encoding") == "zstd": raw = subprocess.run(["zstd", "-dc"], input=raw, capture_output=True).stdout
        body = json.loads(raw); seen.append((body, self.headers.get("authorization")))
        names = [t.get("name") or t.get("type") for t in body.get("tools", [])]
        if any(i.get("type", "").endswith("_call_output") for i in body["input"]):
            item = {"type": "message", "id": "m1", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}
        else:
            tool = next((x for x in ("exec_command", "shell_command", "shell") if x in names), "none")
            args = {"exec_command": {"cmd": COMMAND}, "shell_command": {"command": COMMAND}, "shell": {"command": ["bash", "-lc", COMMAND]}}.get(tool, {})
            item = {"type": "function_call", "id": "f1", "call_id": "c1", "name": tool, "arguments": json.dumps(args)}
        done = {"id": "r1", "usage": {"input_tokens": 1, "input_tokens_details": None, "output_tokens": 1, "output_tokens_details": None, "total_tokens": 2}}
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for kind, data in (("response.created", {"response": {"id": "r1"}}), ("response.output_item.done", {"output_index": 0, "item": item}), ("response.completed", {"response": done})):
            self.wfile.write(("event: %s\ndata: %s\n\n" % (kind, json.dumps({"type": kind, **data}))).encode())
server = http.server.ThreadingHTTPServer(("127.0.0.1", 8123), Model); threading.Thread(target=server.serve_forever, daemon=True).start()
def hooks():
    if not seen: return []   # it did not even start a turn
    p = subprocess.Popen([sys.argv[1], "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)   # the 120 seconds of the closed home end this too
    for n, (method, params) in enumerate((("initialize", {"clientInfo": {"name": "x", "version": "1"}, "capabilities": {}}), ("hooks/list", {"cwds": ["/work"]}))):
        p.stdin.write(json.dumps({"id": n, "method": method, "params": params}) + "\n"); p.stdin.flush()
        answer = next((a for a in map(json.loads, p.stdout) if a.get("id") == n), {})
    p.kill()
    return sorted([h.get("eventName"), h.get("isManaged"), h.get("trustStatus")] for e in (answer.get("result") or {}).get("data", []) for h in e["hooks"])
r = subprocess.run([sys.argv[1], "exec", "-m", "stand-in", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-C", "/work", "go"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
told = [str(i.get("output"))[:300] for body, _ in seen for i in body["input"] if i.get("type", "").endswith("_call_output")]
print(json.dumps({"exit": r.returncode, "asked": len(seen), "key": sorted({a for _, a in seen if a}), "told": told[:1], "ran": os.path.exists("/work/RAN"), "hooks": hooks(), "said": (r.stderr + r.stdout)[-300:] if not seen else ""}))
sys.stdout.flush(); os._exit(0)
'''


def rendered():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_container_mode as t
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "chezmoi.yaml"
        template = (t.ROOT / "dot_config/codex-system/config.toml.tmpl").read_text()
        outputs = []
        for steward, more in (("agent-host", t.FOLLOWS), (None, "  containerCodex: true\n" + t.FOLLOWS_NOT)):
            config.write_text(t.CONFIG % ("personal", more))
            done = t.chezmoi(config, Path(tmp) / "home", "execute-template", template, steward=steward)
            assert done.returncode == 0 and t.URL in done.stdout, done.stderr
            outputs.append(done.stdout)
        assert outputs[0] == outputs[1], "the steward and agent host must use the same provider and hooks"
        return done.stdout.replace(t.URL, "http://127.0.0.1:8123"), t.KEY_FILE


def closed_home(text, key_file, scripts=True):
    """What one `codex exec` did in a home that has only `text` as /etc/codex/config.toml, or no such folder."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for folder in ("work/.codex", "work/.local/share/agent-harness/hooks", "etc-codex"):
            (tmp / folder).mkdir(parents=True)
        (tmp / "inside.py").write_text(INSIDE)
        (tmp / "key").write_text("a-stand-in-key")
        mount = []
        if text is not None:
            (tmp / "etc-codex/config.toml").write_text(text)
            mount = ["--ro-bind", str(tmp / "etc-codex"), "/etc/codex"]
        installs, checks = str(HOME / ".local/share/mise/installs"), str(HOME / ".local/share/agent-harness/hooks")
        done = subprocess.run(["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64", "--symlink", "usr/bin", "/sbin", "--proc", "/proc",
                               "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/etc", "--ro-bind", "/etc/passwd", "/etc/passwd", "--ro-bind", "/etc/ssl", "/etc/ssl", "--ro-bind-try", "/etc/ca-certificates", "/etc/ca-certificates",
                               *mount, "--dir", "/var/empty", "--ro-bind", installs, installs, "--bind", str(tmp / "work"), "/work", *(["--ro-bind", checks, "/work/.local/share/agent-harness/hooks"] if scripts else []),
                               "--ro-bind", str(tmp / "key"), key_file, "--ro-bind", str(tmp / "inside.py"), "/inside.py", "--unshare-net", "--unshare-pid", "--die-with-parent", "--clearenv",
                               "--setenv", "HOME", "/work", "--setenv", "CODEX_HOME", "/work/.codex", "--setenv", "PATH", "/usr/bin", "python3", "/inside.py", str(CODEX)], capture_output=True, text=True, timeout=120)
        try:
            return json.loads(done.stdout.splitlines()[-1])
        except (IndexError, ValueError):
            raise SystemExit("the closed home did not answer: %s" % (done.stderr or done.stdout)[-900:])


def main():
    text, key_file = rendered()
    print(subprocess.run([str(CODEX), "--version"], capture_output=True, text=True).stdout.strip())
    good, cases = True, (("the rendered file", text, lambda r: r["asked"] and not r["ran"] and r["told"] and r["hooks"] and all(h[1] for h in r["hooks"])),
                   ("the same file without its hooks", text[:text.index("[hooks]")] + text[text.index("[model_providers]"):], lambda r: r["asked"] and r["ran"]),
                   ("no /etc/codex", None, lambda r: not r["asked"] and not r["ran"]),
                   ("no scripts of the hooks", text, lambda r: not r["ran"], False))
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda case: closed_home(case[1], key_file, *case[3:]), cases))
    for (name, _, expected, *_), result in zip(cases, results):
        ok = bool(expected(result))
        good = good and ok
        print("%s  %s: %s" % ("AS EXPECTED" if ok else "WRONG", name, "the command ran" if result["ran"] else "the command did not run"))
        print("    " + json.dumps(result))
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
