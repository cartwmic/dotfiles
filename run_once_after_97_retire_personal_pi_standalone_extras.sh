#!/bin/sh
# Personal desktops only. Compare deployed files with their last managed bytes.
# Keep editable settings and local changes. Package checkouts can contain user
# files, so move verified installs intact out of Pi for rollback.
set -eu
exec python3 - <<'PYTHON'
import configparser
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import uuid

FILES = """
93d92ac1d8ecfc6071108f9830f63afe0e47947841f3001d17fc2f379eccc163 extensions/catalog-overlay-nudge/README.md
dcb60285b90423da26a9c14f6fcd6dde232dec5e228bfeeb7a51016c2d0f1d19 extensions/catalog-overlay-nudge/index.ts
bab6c9d635e46081dbcc6fbcfdba9bfafedb0a5a6489c5f3bfb58cab2b38a165 extensions/learnings-monitor/AGENTS.md
3ab74833f8fa83e6719263f305cdb897def65f2b2da972b3de1fa57311a3181d extensions/learnings-monitor/README.md
8c9b27d97ffb77762c034b7b6bb014aeb96f8a731c78a6172ae0bf7f6c25fea2 extensions/learnings-monitor/capture.d.mts
a72aeb00bd8eb0c0e15bdb2007e0f111e2d979528b51b8bc1ecb4b62ba350c3a extensions/learnings-monitor/capture.mjs
446ad68dbc8a31ad66a02a407c584ff079330ed0f2811bff8be8dcbbe7c55159 extensions/learnings-monitor/capture.test.mjs
ab54f23a46ea814f6ec046aeb1ec792b40b1a3c703f3c1cdd40f18a71b1e1a97 extensions/learnings-monitor/control.d.mts
94a55f41b76f6dd21756236fb552c1e472128c029dcc949ba3936e4235903ba6 extensions/learnings-monitor/control.mjs
055b188e78fad50ab8f1e6214b1c7c6bddc876c480e79ce9373312790aae1e3c extensions/learnings-monitor/core/README.md
c1503cde2f8d7c4d3a34f17e2303ca938b2d2970bf141d2186827e977b02885e extensions/learnings-monitor/core/index.d.mts
7b38cb26b6c416797b7424ffee6db11406b667ac918e42069c20d8a649b2256c extensions/learnings-monitor/core/index.mjs
5a7eb78aed8248111e44e800219b29b35623dde7838ec3d23001ef93bd657ea2 extensions/learnings-monitor/core/index.test.mjs
575e2658d580cc786f1915681a3e0af52dc5d7bfc073c9a105fa1ea33db9cef5 extensions/learnings-monitor/core/portable-fixture.mjs
ee7c0ed2836ac488085fe4de62982e01165ae5fee84bf4af8a21b758ddec83e5 extensions/learnings-monitor/index.ts
e6350a1a967352489a4a6b7c13a8bb8c0bf9b55e0acb86c70e3fedd56427dd77 extensions/learnings-monitor/memory.d.mts
6f0064374357ec929c586db284729499501927fe670d33052fc4d2d9b7957a38 extensions/learnings-monitor/memory.mjs
618f74ebfbb3d19ce5d5a57c3380ab9f0fcfff0bc6557e517b1aa001405e5f70 extensions/learnings-monitor/memory.test.mjs
8d03c866589ef770da116938db1186605db3b1c90edd68cca191c391c8eba675 extensions/learnings-monitor/review-ui.d.mts
5477beaa3ee7374db68e472d3e7189697d93f4e55a4ad06f66fdba7dd996834e extensions/learnings-monitor/review-ui.mjs
eadb0610847863928b2ce4703d09e60a783c3a3968f9d4b45aa2ad18ba1deb21 extensions/learnings-monitor/review-ui.test.mjs
df2860b48f02a9c252225bdf7fc44d2acf87504036988a2884ac020023e78087 extensions/learnings-monitor/review.d.mts
fbe4697dfb86b287a19298da073d03567aee84a59456624c2cdd2966ec24f314 extensions/learnings-monitor/review.mjs
9746312cef1a15f3c7b1fa8eae1fd8c7fac5b90f88a0c2fd997f8ec0099acbc9 extensions/learnings-monitor/review.test.mjs
d73d063b1360165a7004fbbade706f8ae2697f6cf6ccfe5bbc09acccd5364e9a extensions/learnings-monitor/runtime.d.mts
f524418c9023e33e565ab1194c6088021d1c79ffb88733a39ca1cfd19d710674 extensions/learnings-monitor/runtime.mjs
de563537edcdf2f8c82b763e91b0ee26049f8463f56e6e62a33b776146e8c630 extensions/learnings-monitor/runtime.test.mjs
daf812bfca5df9d2db6daec0e7c4e9131814e697ab95916d427e24dfdef2aeb2 extensions/learnings-monitor/store.d.mts
3e43868c0cfe6ccb5cfce7b48a1a5e2eb8802bf2094889e355a2487a4a7c28aa extensions/learnings-monitor/store.mjs
8e8ee0ce5e31977e4e29f256c3d8135feee7d529b1c42ddaf9ddbc8293b4f6b4 extensions/learnings-monitor/store.test.mjs
00fa46d3a2c0ce2416de2ab7767b9c857c81396d4bb98202806637b8477ce97e extensions/learnings-monitor/worker.d.mts
740e2f714a1041da7cfb504bc23a7984f34b1420602288e37ac11ce199795cd9 extensions/learnings-monitor/worker.mjs
65d8e50f84f2318fdd92a212b8020452cb55cba6c9f9ad508638f43a8ce388bb extensions/learnings-monitor/worker.test.mjs
268a506d2cf7b2676cf3289c65a075633e2b9122150b5988259eb18bd166b8b0 extensions/openrouter-gate/README.md
1615f93229cf5fc09777bc953d20d99313fdd1a7ada0f0543c1a8b1a8c7097c8 extensions/openrouter-gate/catalog.ts
d45eaafcff595506328eae02665f926243cd504079533f8fc01e1529b3bb6e78 extensions/openrouter-gate/config.ts
dd0c0b21f4709cdea14c0bd08134f100e3eaf0bf61e59b3a61a9df93bc09add7 extensions/openrouter-gate/index.test.ts
d027a5ad6b42e02fdbd4f4ffde552389a8ca9bb99516fa73f5131f5e9f996086 extensions/openrouter-gate/index.ts
1cbce83fd4a629676926e248e5a089441a74f104859e3c79bccb4ccfe75e38fd extensions/openrouter-gate/picker.ts
63de8a2ba537c78cc85a5f6aba3dba6e205042005873d314ec61f20a3c65be6e extensions/subagent/README.md
f4cf4d98a78b41f355b7b71bb84fe433ecc35c1c8cee125c178c535ff1410163 extensions/system-one/AGENTS.md
e240732bdbf26ac65d37bfcdd6b3d006e1d51935373474cb957f1eb80e89b80f extensions/system-one/README.md
9fc468c9419c7c26e1615a63dd4d4cafe6ed2b71a1ac599777db884273c91516 extensions/winnow-local/README.md
8f271c4d79a4cf56ebb46a443e27bcee5a7b40134bb74260a6b1481623a1b10f extensions/winnow-local/index.ts
""".strip().splitlines()
# Include downloads left by the earlier terminal cleanup.
GIT = """cartwmic/pi-rtk-optimizer cartwmic/pi-subagents hk-vk/pi-connect
cartwmic/pi-cursor cartwmic/pi-codex-fast olixis/pi-openrouter-plus
cartwmic/system-one-tools cartwmic/pi-sub cartwmic/pi-token-usage
patlux/pi-auto-session-name""".split()
NPM = ["@juicesharp/rpiv-ask-user-question", "@injaneity/pi-computer-use", "@narumitw/pi-stamp"]
sources = {"https://github.com/" + name for name in GIT} | {"npm:" + name for name in NPM}
sources.add("git:github.com/patlux/pi-auto-session-name")

home = Path.home()
agent = home / ".pi/agent"
state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "agent-harness"
action = "retire-personal-pi-standalone-extras"
start = time.monotonic()
record = dict(action=action, action_id=str(uuid.uuid4()), ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              removed=[], packages=[], npm_dependencies=[], moved=[], skipped=[], outcome="error")


def present(path, kind=stat.S_ISREG):
    # lstat each component. Missing is normal on a fresh home. Propagate I/O errors.
    current = home
    for part in path.relative_to(home).parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return False
        if not (kind if current == path else stat.S_ISDIR)(mode):
            record["skipped"].append(str(current.relative_to(home)))
            return False
    return True


def write_json(path, data, raw):
    # Replace only a complete write, with the same trailing newline as Pi.
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        replacement = Path(temp) / path.name
        replacement.write_text(json.dumps(data, ensure_ascii=False, indent=2) + ("\n" if raw.endswith("\n") else ""))
        os.replace(replacement, path)


def origin_matches(path, url):
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    with path.open() as stream:
        config.read_file(stream)
    return config.get('remote "origin"', "url", fallback="").removesuffix(".git") == url


def retire_download(rel, marker, expected):
    record["step"] = rel
    root = agent / rel
    if not present(root, stat.S_ISDIR):
        return
    proof = root / marker
    if not present(proof) or not expected(proof):
        record["skipped"].append(rel)
        return
    backup = state / action / rel
    backup.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(backup):
        raise FileExistsError(backup)
    root.rename(backup)
    record["moved"].append(rel)


def cleanup():
    record["step"] = "settings.json"
    settings = agent / "settings.json"
    if present(settings):
        raw = settings.read_text()
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("packages", []), list):
            raise ValueError("invalid settings.json or packages")
        kept, removed = [], []
        for item in data.get("packages", []):
            source = item.get("source") if isinstance(item, dict) else item
            if not isinstance(source, str):
                raise ValueError("invalid settings.json package")
            name = source.rsplit("@", 1)[0] if "@" in source.split("/")[-1] else source
            if name in sources:
                removed.append(name)
            else:
                kept.append(item)
        if removed:
            data["packages"] = kept
            write_json(settings, data, raw)
            record["packages"] = removed

    # Pi uses one private npm project. Leaving the dependencies here would let
    # the next npm install bring the removed packages back.
    record["step"] = "npm/package.json"
    manifest = agent / "npm/package.json"
    if present(manifest):
        raw = manifest.read_text()
        data = json.loads(raw)
        if data.get("name") == "pi-extensions" and data.get("private") is True:
            deps = data.get("dependencies", {})
            retired = [name for name in NPM if name in deps]
            if retired:
                for name in retired:
                    del deps[name]
                write_json(manifest, data, raw)
                record["npm_dependencies"] = retired

    for line in FILES:
        digest, rel = line.split()
        record["step"] = rel
        path = agent / rel
        if present(path):
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                record["skipped"].append(rel)
                continue
            path.unlink()
            record["removed"].append(rel)

    for name in GIT:
        url = "https://github.com/" + name
        retire_download("git/github.com/" + name, ".git/config",
                        lambda p: origin_matches(p, url))
    for name in NPM:
        retire_download("npm/node_modules/" + name, "package.json",
                        lambda p: json.loads(p.read_text()).get("name") == name)


os.umask(0o077)
state.mkdir(parents=True, exist_ok=True)
with (state / (action + ".jsonl")).open("a") as log:
    try:
        cleanup()
        record.pop("step")
        record["outcome"] = "ok"
    except Exception as exc:
        record["reason"] = f'{record["step"]}: {exc}'
        raise
    finally:
        record.update(duration_ms=round((time.monotonic() - start) * 1000),
                      removed_paths=len(record["removed"]), removed_packages=len(record["packages"]))
        print(json.dumps(record), file=log)
PYTHON
