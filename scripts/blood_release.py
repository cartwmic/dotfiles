"""Screen and publish the reviewed Blood release on the publishing computer.

Run prepare before pushing the build tag, then publish RUN PR from the
reviewed checkout containing the download pins.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from blood import expected_source_hashes, log_jsonl, report_helpers, sha256_file


def instruction_ranges(data: bytes):
    """Only the executable text section of a supported 64-bit release image."""
    if data.startswith(b"\x7fELF\x02\x01\x01"):
        kind, machine = struct.unpack_from("<HH", data, 16)
        if kind not in (2, 3) or machine not in (62, 183):
            return
        offset, = struct.unpack_from("<Q", data, 40)
        width, count, index = struct.unpack_from("<HHH", data, 58)
        end = offset + count * width
        if width != 64 or index >= count or end > len(data):
            raise ValueError("Invalid ELF section table")
        headers = list(struct.iter_unpack("<IIQQQQ24x", data[offset:end]))
        pos, length = headers[index][4:6]
        names = data[pos:pos + length]
        for i, section_type, flags, _, start, size in headers:
            if section_type == 1 and flags == 6 and names.startswith(b".text\0", i):
                yield start, start + size
    elif data.startswith(b"\xcf\xfa\xed\xfe"):
        cpu, _, kind, count, size = struct.unpack_from("<5I", data, 4)
        if cpu != 0x0100000C or kind != 2:
            return
        offset = 32
        for _ in range(count):
            command, width = struct.unpack_from("<II", data, offset)
            if width < 8 or offset + width > size + 32 or offset + width > len(data):
                raise ValueError("Invalid Mach-O load command")
            if command == 0x19:
                sections, = struct.unpack_from("<I", data, offset + 64)
                if width != 72 + 80 * sections:
                    raise ValueError("Invalid Mach-O section table")
                for i in range(sections):
                    name, segment, length, start, flags = struct.unpack_from(
                        "<16s16s8xQI12xI", data, offset + 72 + 80 * i)
                    if (segment.rstrip(b"\0") == b"__TEXT" and name.rstrip(b"\0") == b"__text"
                            and flags & 0x80000000):
                        yield start, start + length
            offset += width


def release_text(data: bytes) -> bytes:
    """Scan all non-code bytes, terminated strings and recognizable addresses in code."""
    ranges = list(instruction_ranges(data))
    if not ranges:
        return data
    (start, end), = ranges
    if not 0 < start < end <= len(data):
        raise ValueError("Invalid instruction range")
    strings = []
    domain = re.compile(rb"@[^@\s]+\.(?:[A-Za-z]+(?![A-Za-z0-9-])|[Xx][Nn]--)")
    for match in re.compile(rb"[\x20-\x7e\x80-\xff]+").finditer(data, start, end):
        if data[match.end():match.end() + 1] == b"\0" or domain.search(match[0]):
            strings.append(match[0])
    return b"\0".join([data[:start], *strings, data[end:]])


def check_text(data: bytes, folder: Path, env: dict[str, str]) -> None:
    source = folder / "program"
    text = data.decode("utf-8", errors="replace")
    source.write_text(re.sub(r"[\x00-\x08\x0b-\x1f\ufffd]+", "\n", text))
    result = subprocess.run(["public-text-check", "--repo", "cartwmic/dotfiles",
                             "--file", f"body={source}"], env=env, check=True,
                            stdout=subprocess.PIPE, text=True)
    if not result.stdout.startswith("public-text-check: OK "):
        raise SystemExit("Release text check skipped")


def check_inputs(root: Path, commit: str) -> None:
    """Read the exact committed inputs, never an untracked build cache or a working copy."""
    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args])

    paths = git("ls-tree", "-rz", "--name-only", commit, "--", "blood").decode().split("\0")
    paths = [p for p in paths if p]
    if not paths:
        raise SystemExit("Missing Blood source")
    paths.extend(str(p.relative_to(root)) for p in report_helpers(root).values())
    paths.extend(["scripts/blood.py", "scripts/ci-install-tool.sh", ".github/workflows/blood-release.yml"])
    inputs = [commit.encode()]
    for path in paths:
        inputs.extend([path.encode(), git("show", f"{commit}:{path}")])
    pins = git("show", f"{commit}:scripts/ci-tool-pins.txt")
    inputs.extend(line for line in pins.splitlines() if line.startswith(b"blood "))
    with screening() as (folder, env):
        check_text(b"\n".join(inputs), folder, env)


def prepare_release(root: Path) -> None:
    start = int(time.time() * 1000)
    commit = None
    stage = "resolve"
    outcome = "failed"
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        stage = "screen"
        check_inputs(root, commit)
        stage = "tag"
        tag = "blood-bins-" + commit[:12]
        subprocess.run(["git", "tag", "--no-sign", tag, commit], cwd=root, check=True)
        outcome = "ok"
    finally:
        log_jsonl("release.jsonl", "blood_prepare", outcome, start, commit=commit, stage=stage)
    print(f"Checked {commit}. Start the build with git push origin refs/tags/{tag}")


@contextmanager
def screening():
    """Run only on the publishing computer. Never send private terms to a build worker."""
    name = subprocess.check_output(["git", "config", "--global", "user.name"], text=True).split()
    if len(name) < 2:
        raise SystemExit("Cannot check the publisher's first and last name")
    terms = Path.home() / ".config/public-text-check/terms"
    with tempfile.TemporaryDirectory(prefix="blood-public-") as tmp:
        local = Path(tmp) / "terms"
        local.write_text(terms.read_text() + "\n" + "\n".join((name[0], name[-1])) + "\n")
        env = dict(os.environ, PUBLIC_TEXT_TERMS_FILE=str(local), PUBLIC_TEXT_SKIP="")
        yield Path(tmp), env


def instruction_checks(folder: Path, env: dict[str, str]) -> dict[str, str]:
    """Keep every rule on raw bytes except the email branch checked on release_text."""
    default = Path.home() / ".local/share/agent-harness/public-text-classes.json"
    table = json.loads(Path(env.get("PUBLIC_TEXT_CLASSES_FILE") or default).expanduser().read_text())
    for rule in table["classes"]:
        if rule["name"] == "email address or secret reference":
            rule["pattern"] = rule["pattern"].replace(r"[\w.+-]+@", r"(?!)[\w.+-]+@", 1)
    path = folder / "instruction-classes.json"
    path.write_text(json.dumps(table))
    return dict(env, PUBLIC_TEXT_CLASSES_FILE=str(path))


def check_release_text(archives: list[Path]) -> None:
    with screening() as (folder, env):
        raw_env = instruction_checks(folder, env)
        for archive in archives:
            with tarfile.open(archive) as bundle:
                if not bundle.getmembers():
                    raise SystemExit(f"Empty release archive: {archive.name}")
                for member in bundle:
                    if not member.isfile() or not member.size:
                        raise SystemExit(f"Unexpected archive entry in {archive.name}")
                    print(f"Checking {archive.name} / {member.name}", flush=True)
                    raw = bundle.extractfile(member).read()
                    text = release_text(raw)
                    if text != raw:
                        check_text(raw, folder, raw_env)
                    check_text(text, folder, env)


def require_reviewed_build(root: Path, pr: str, head: str) -> None:
    """Use the installed landing rules for this exact build, before any public upload."""
    if not re.fullmatch(r"[1-9][0-9]*", pr):
        raise SystemExit("Expected the reviewed pull request number")
    check = """
const [root, number, head] = process.argv.slice(1);
const { readRecord } = require(root + "/workflow_clients/land-io.ts");
const { landReady } = require(root + "/workflow_clients/land-ready.ts");
const repo = "cartwmic/dotfiles", pr = Number(number);
async function check() {
  const record = readRecord(repo, pr);
  const round = record?.rounds.at(-1);
  if (!round || round.head !== head) throw Error("No review of this commit");
  const gate = landReady({repo, projectPath: process.cwd()});
  const info = await gate.api("pulls/" + pr);
  if (info.head.sha !== head || info.head.repo?.full_name !== repo || info.base.ref !== "main" ||
      info.draft || (info.state !== "open" && !info.merged)) {
    throw Error("Expected the reviewed commit on an open or merged pull request to main");
  }
  const target = {pr, head, branch: info.head.ref || "", title: info.title, body: info.body || ""};
  await gate.admit(target, round.fork);
  await gate.ci(target, {names: ["ci-ok"], strict: true}, [target], 0);
  await gate.ci(target, null, [target], 0);
}
check().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", check, Path.home() / ".local/share/agent-harness", pr, head],
                   cwd=root, check=True)


def verify_downloads(root, build, head, stamps, downloads):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True)

    pins = "scripts/ci-tool-pins.txt"
    expected = "dot_local/share/blood/expected.txt"
    if git("merge-base", build, head).strip() != build:
        raise SystemExit("Use a release built from an ancestor of the reviewed commit")
    changes = git("diff", "--raw", "--no-renames", build, head).splitlines()
    for change in changes:
        meta, path = change.split("\t", 1)
        if path not in (pins, expected) or not meta.startswith(":100644 100644 "):
            raise SystemExit(f"Rebuild after changing {path}")
    if git("show", f"{head}:{expected}") != "".join(f"{stamp} {name}\n" for name, stamp in stamps.items()):
        raise SystemExit("Regenerate expected.txt with python3 scripts/blood.py stamps")

    tag = "blood-bins-" + build[:12]
    selected = {parts[0] for line in git("show", f"{head}:{pins}").splitlines()
                if len(parts := line.split()) >= 2 and parts[1] == tag and parts[0] in stamps}
    if not selected:
        raise SystemExit("No reviewed download rows for this build")

    def split_rows(commit):
        other, programs = [], []
        for line in git("show", f"{commit}:{pins}").splitlines(keepends=True):
            parts = line.split()
            (programs if parts and parts[0] in selected else other).append(line)
        return other, programs

    other, rows = split_rows(head)
    if other != split_rows(build)[0]:
        raise SystemExit("Rebuild after changing unrelated pins")
    downloads = [entry for entry in downloads if entry[0] in selected]
    required = []
    for name, platform, file in downloads:
        member = "libexec/repo-facts" if name == "repo-facts" else name
        archive = f"{name}-{stamps[name][:12]}-{platform}.tar.gz"
        required.append(f"{name} {tag} {platform} cartwmic/dotfiles {archive} {sha256_file(file)} {member}\n")
    if sorted(rows) != sorted(required):
        raise SystemExit("Use the exact download rows from the reviewed release artifacts")
    return downloads


def publish_release(root: Path, run: str, pr: str) -> int:
    """Publish only the checked files from the tag build verified against this reviewed checkout."""
    if not run.isdecimal():
        raise SystemExit("Expected the Blood Release workflow run number")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    subprocess.run(["git", "diff", "--exit-code", "--quiet", head], cwd=root, check=True)
    gh = ["gh", "--repo", "cartwmic/dotfiles"]
    info = json.loads(subprocess.check_output(gh + ["run", "view", run, "--json",
                      "headSha,headBranch,conclusion,workflowName,event"]))
    build = info["headSha"]
    if not re.fullmatch("[0-9a-f]{40}", build):
        raise SystemExit("Invalid build commit")
    tag = "blood-bins-" + build[:12]
    if info != dict(headSha=build, headBranch=tag, conclusion="success", workflowName="Blood Release", event="push"):
        raise SystemExit("Expected a successful Blood Release tag build")
    check_inputs(root, build)
    with tempfile.TemporaryDirectory(prefix="blood-publish-") as tmp:
        subprocess.run(gh + ["run", "download", run, "--dir", tmp], check=True)
        downloads = []
        stamps = expected_source_hashes(root)
        for plat in ("linux-amd64", "linux-arm64", "darwin-arm64"):
            folder = Path(tmp) / f"blood-bins-{plat}"
            for name, stamp in stamps.items():
                file = folder / f"{name}-{stamp[:12]}-{plat}.tar.gz"
                if not file.is_file() or file.is_symlink():
                    raise SystemExit(f"Missing release archive: {file.name}")
                downloads.append((name, plat, file))
        if build != head:
            downloads = verify_downloads(root, build, head, stamps, downloads)
        archives = [file for _, _, file in downloads]
        check_release_text(archives)
        require_reviewed_build(root, pr, head)
        subprocess.run(gh + ["release", "create", tag, "--verify-tag", "--title", tag,
                        "--notes", "Prebuilt commands for Linux and macOS. Extract the full archive before running. The repository report needs Git and Python 3. Use Python 3.11 or later for Cargo manifests.",
                        *archives], check=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["prepare"]:
        prepare_release(REPO)
        sys.exit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "publish":
        sys.exit(publish_release(REPO, sys.argv[2], sys.argv[3]))
    sys.exit("usage: blood_release.py prepare | publish RUN PR")
