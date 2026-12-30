"""Made-up `claude`, `codex`, `agy` and `t3` for tests of commands that ask a model of the reviewer seats (workflow_clients/reviewer_read.py)."""
import json
import os
import sys
from pathlib import Path

NOTHING = {"missing": [], "noted": [], "moved": [], "left_out": []}
SEATS = [("one", "claudeAgent", "model-one", "effort", "low"), ("two", "codex", "model-two", "reasoningEffort", "medium"), ("three", "antigravity", "model-three", "thought_level", "medium")]
PROGRAM = '''#!%s
import json, pathlib, subprocess, sys
name, folder = pathlib.Path(sys.argv[0]).name, pathlib.Path(%r)
if name == "t3":
    print((folder / "limits.json").read_text())
    sys.exit(0)
CHAT = "0" * 8 + "-0000-0000-0000-" + "0" * 12
brain = pathlib.Path.home() / ".gemini/antigravity-cli/brain"
if name == "agy" and sys.argv[1] == "conversations":
    (folder / "cleaned").write_text(" ".join(sys.argv[1:]))       # the real one leaves the transcript in brain/
    sys.exit(0)
if name == "agy":
    (brain / CHAT).mkdir(parents=True, exist_ok=True)
    (brain / CHAT / "transcript.jsonl").write_text("a reading")
    print('{"event":"init","conversation_id":"%%s"}' %% CHAT, flush=True)
with (folder / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"app": name, "argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
if (folder / "during").exists():
    subprocess.run(json.loads((folder / "during").read_text()), check=True)
answers = json.loads((folder / "answers.json").read_text())
answer = answers.get(name, answers["all"])
if answer is None:
    sys.exit(1)
text = answer if isinstance(answer, str) else "Here it is: " + json.dumps(answer)
if name == "claude":
    print(json.dumps({"result": text}))
elif name == "codex":
    pathlib.Path(sys.argv[sys.argv.index("-o") + 1]).write_text(text)
else:
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": text}}, separators=(",", ":")))
'''


class Reviewers:
    def __init__(self, home):
        """Three reviewer models that find nothing missing, and no reading of the plans. `env` is what a command needs to meet them."""
        self.folder, bin_dir, config = Path(home) / "reviewers", Path(home) / "reviewers/bin", Path(home) / ".config/agent-harness/seat-models.json"
        bin_dir.mkdir(parents=True)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"reviewers": [{"name": n, "instanceId": app, "model": m, "options": [{"id": i, "value": v}]} for n, app, m, i, v in SEATS]}))
        for name in ("claude", "codex", "agy", "t3"):
            (bin_dir / name).write_text(PROGRAM % (sys.executable, str(self.folder)))
            (bin_dir / name).chmod(0o755)
        self.env = {"PATH": "%s%s%s" % (bin_dir, os.pathsep, os.environ["PATH"])}
        self.limits([])
        self.answer(NOTHING)

    def answer(self, everyone, **app):
        """What each says: an object, a text, or None for a program that fails."""
        (self.folder / "answers.json").write_text(json.dumps({"all": everyone, **app}))

    def during(self, *command):
        """A command that runs while the model reads."""
        (self.folder / "during").write_text(json.dumps(command))

    def limits(self, accounts):
        (self.folder / "limits.json").write_text(json.dumps({"accounts": accounts}))

    def calls(self):
        file = self.folder / "calls.jsonl"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def asked(self):
        """The input of the last reading, taken out of the text around it."""
        call = self.calls()[-1]
        text = json.loads(call["stdin"])["message"]["content"] if call["app"] == "agy" else call["stdin"]
        return json.loads(text.partition("\n\nINPUT:\n")[2] or text)
