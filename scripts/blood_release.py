"""Screen and publish the reviewed Blood release on the publishing computer.

Run prepare before pushing the build tag, then publish RUN PR from the
reviewed checkout containing the download pins.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from typing import NamedTuple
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
  await gate.ci(target, null, [target], 0, true);
}
check().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", check, Path.home() / ".local/share/agent-harness", pr, head],
                   cwd=root, check=True)


def reviewed_packages(root, head, tag, stamps):
    pins = subprocess.check_output(["git", "show", f"{head}:scripts/ci-tool-pins.txt"], cwd=root, text=True)
    selected = {parts[0] for line in pins.splitlines()
                if len(parts := line.split()) >= 2 and parts[1] == tag and parts[0] in stamps}
    if not selected:
        raise SystemExit("No reviewed download rows for this build")
    return selected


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
    selected = reviewed_packages(root, head, tag, stamps)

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


class MiniBuild(NamedTuple):
    build: str
    attempt: int
    job: int
    directory: Path


MAC = "darwin-arm64"
LINUX = ("linux-amd64", "linux-arm64")
PERSONAL = {"design-matrix", "lead-next", "pace-check", "shx-share",
            "test-changed", "unread-results", "task-cost", "review-gaps", "plane-order"}
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"


def require_stalled(run, mini, info, page, annotations):
    tag = "blood-bins-" + mini.build[:12]
    if (not re.fullmatch("[0-9a-f]{40}", mini.build) or mini.attempt < 1 or mini.job < 1
            or info["id"] != int(run) or info["run_attempt"] != mini.attempt
            or info["head_sha"] != mini.build or info["head_branch"] != tag
            or info["path"] != ".github/workflows/blood-release.yml"
            or info["event"] != "push" or info["name"] != "Blood Release"
            or info["repository"]["full_name"] != "cartwmic/dotfiles"
            or info["head_repository"]["full_name"] != "cartwmic/dotfiles"):
        raise SystemExit("Expected the current Blood Release tag attempt")
    jobs = {j["name"]: j for j in page["jobs"]}
    if (page["total_count"] != 3 or len(page["jobs"]) != 3
            or set(jobs) != {f"Build ({p})" for p in (*LINUX, MAC)}
            or any(j["run_id"] != int(run) or j["run_attempt"] != mini.attempt
                   or j["head_sha"] != mini.build for j in jobs.values())):
        raise SystemExit("Expected all jobs from this release attempt")
    mac = jobs[f"Build ({MAC})"]
    for plat in LINUX:
        job = jobs[f"Build ({plat})"]
        if job["status"] != "completed" or job["conclusion"] != "success":
            raise SystemExit("Expected successful hosted Linux builds")
    if (mac["id"] != mini.job or mac["runner_id"] != 0 or mac["runner_name"] != "" or mac["steps"] != []
            or mac["runner_group_id"] != 0 or mac["runner_group_name"] != "" or mac["labels"] != ["macos-15"]):
        raise SystemExit("Expected an unassigned Mac without steps")
    if (mac["status"] != "completed" or mac["conclusion"] != "cancelled"
            or info["status"] != "completed" or info["conclusion"] not in ("failure", "cancelled")
            or not any(a["message"] == NO_RUNNER for a in annotations)):
        raise SystemExit("Wait for GitHub to confirm that no runner acquired the job")
    end = datetime.fromisoformat(mac["completed_at"].replace("Z", "+00:00"))
    if (end - datetime.fromisoformat(mac["created_at"].replace("Z", "+00:00"))).total_seconds() < 900:
        raise SystemExit("Mac must wait at least 15 minutes")


def account_id(account):
    value = account.get("id") if isinstance(account, dict) else None
    if type(value) is not int or value <= 0:
        raise SystemExit("Expected a positive GitHub account ID")
    return value


def repository_owner(repo):
    owner = repo.get("owner")
    if (repo.get("full_name") != "cartwmic/dotfiles" or repo.get("fork") is not False
            or not isinstance(owner, dict) or owner.get("login") != "cartwmic"):
        raise SystemExit("Expected the original cartwmic/dotfiles repository")
    return account_id(owner)


def require_owner_status(owner, statuses, context, digest):
    rows = [s for s in statuses if s["context"].casefold() == context]
    if ([s["state"] for s in rows] not in (["success"], ["success", "pending"])
            or any(account_id(s["creator"]) != owner for s in rows) or rows[0]["description"] != digest):
        raise SystemExit("Missing owner pass for the exact Mac archives and job")


def api(path="", *fields):
    endpoint = "repos/cartwmic/dotfiles" + ("/" + path if path else "")
    return json.loads(subprocess.check_output(["gh", "api", endpoint, *fields]))


def statuses(commit):
    pages = api(f"commits/{commit}/statuses?per_page=100", "--paginate", "--slurp")
    return [status for page in pages for status in page]


def require_no_failure(run, build, owner, *, hosted=False):
    seen = set()
    for status in statuses(build):
        key = status["context"].casefold()
        if not key.startswith(f"mini/blood-release/{run}/") or account_id(status["creator"]) != owner:
            continue
        if status["state"] == "failure" or (not hosted and key not in seen and status["state"] == "pending"):
            raise SystemExit("Mini build failed or is unfinished. Repair before release")
        seen.add(key)


def context(run, mini):
    return f"mini/blood-release/{run}/{mini.attempt}/{mini.job}"


def manifest_digest(archives):
    manifest = "".join(f"{sha256_file(a)}  {a.name}\n" for a in sorted(archives))
    return hashlib.sha256(manifest.encode()).hexdigest()


def stalled_build(run, directory):
    if not re.fullmatch("[1-9][0-9]*", run):
        raise SystemExit("Expected the Blood Release workflow run number")
    path = f"actions/runs/{run}"
    info = api(path)
    attempt = info["run_attempt"]
    jobs = api(f"{path}/attempts/{attempt}/jobs")
    mac = next((j for j in jobs["jobs"] if j["name"] == f"Build ({MAC})"), None)
    if not mac:
        raise SystemExit("Missing Mac build")
    mini = MiniBuild(info["head_sha"], attempt, mac["id"], directory)
    annotations = api(f"check-runs/{mini.job}/annotations") if mac["conclusion"] == "cancelled" else []
    require_stalled(run, mini, info, jobs, annotations)
    ref = api("git/ref/tags/blood-bins-" + mini.build[:12])["object"]
    if ref["type"] != "commit" or ref["sha"] != mini.build:
        raise SystemExit("Release tag does not point to the build commit")
    return mini


def require_mini_pass(run, mini, archives):
    owner = repository_owner(api())
    require_no_failure(run, mini.build, owner)
    require_owner_status(owner, statuses(mini.build), context(run, mini), manifest_digest(archives))
    if stalled_build(run, mini.directory) != mini:
        raise SystemExit("Release attempt changed")


def reviewed_main(root, build, pr, owner):
    if not re.fullmatch("[1-9][0-9]*", pr):
        raise SystemExit("Expected the merged pull request number")
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    subprocess.run([Path.home() / ".local/bin/mini-worker", "check-origin"], cwd=root, check=True, stdin=subprocess.DEVNULL,
                   env={"HOME": str(Path.home()), "PATH": os.environ["PATH"]})
    base = api("git/ref/heads/main")["object"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise SystemExit("Invalid main revision")
    if subprocess.run(["git", "cat-file", "-e", base + "^{commit}"], cwd=root, stderr=subprocess.DEVNULL).returncode:
        git("fetch", "--no-tags", "origin", base)
    pull = api(f"pulls/{pr}")
    head, merged = pull["head"]["sha"], pull["merge_commit_sha"]
    if (pull["merged"] is not True or pull["base"]["ref"] != "main" or account_id(pull["user"]) != owner
            or any(pull[key]["repo"]["full_name"] != "cartwmic/dotfiles" for key in ("head", "base"))
            or not all(re.fullmatch("[0-9a-f]{40}", rev) for rev in (head, merged, build))
            or git("merge-base", merged, base) != merged
            or git("merge-base", build, merged) != build):
        raise SystemExit("Expected a reviewed release from trusted main")
    if subprocess.run(["git", "cat-file", "-e", head + "^{commit}"], cwd=root, stderr=subprocess.DEVNULL).returncode:
        git("fetch", "--no-tags", "origin", f"refs/pull/{pr}/head")
        if git("rev-parse", "FETCH_HEAD") != head:
            raise SystemExit("Reviewed head changed during fetch")
    if build != merged and git("merge-base", build, head) != build:
        raise SystemExit("Expected a reviewed release from trusted main")
    if build != head:
        paths = ["scripts/blood.py", "scripts/ci-install-tool.sh", ".github/workflows/blood-release.yml",
                 "blood/package.lock", "blood/workspace.blood", "blood/common", "blood/components", "blood/sqlite"]
        paths.extend(f"blood/{name}" for name in sorted(PERSONAL)
                     if git("ls-tree", build, f"blood/{name}"))
        if git("diff", "--name-only", build, head, "--", *paths):
            raise SystemExit("Build inputs differ from the reviewed head")

        def tools(commit):
            return [line for line in git("show", f"{commit}:scripts/ci-tool-pins.txt").splitlines()
                    if line.split()[:1] == ["blood"]]
        if tools(build) != tools(head):
            raise SystemExit("Compiler differs from the reviewed head")
    review = next((s for s in statuses(head) if s["context"] == "land/reviewed"), None)
    if not review or account_id(review["creator"]) != owner or review["state"] != "success":
        raise SystemExit("Missing owner's review of the merged pull request")
    return base


def post_result(run, mini, state, description):
    return api(f"statuses/{mini.build}", "-f", f"state={state}", "-f", f"context={context(run, mini)}",
        "-f", f"description={description}")


def check_personal_archive(name, file):
    if not file.is_file() or file.is_symlink():
        raise SystemExit(f"Missing Mini archive: {file.name}")
    with tarfile.open(file, "r:gz") as bundle:
        if bundle.getnames() != [name]:
            raise SystemExit("Expected only the selected personal executable")
        member = bundle.getmember(name)
        if not member.isfile() or not member.size or not member.mode & 0o111:
            raise SystemExit("Invalid personal executable")
        data = bundle.extractfile(member).read()
        try:
            (start, end), = instruction_ranges(data)
            if data.startswith(b"\xcf\xfa\xed\xfe") and 0 < start < end <= len(data):
                return
        except (ValueError, struct.error):
            pass
        raise SystemExit("Invalid personal executable for Apple silicon")


def unpack_personal(directory, expected):
    remaining = set(expected)
    with tarfile.open(directory / "archives.tar", "r:") as bundle:
        for entry in bundle:
            name = entry.name.removeprefix("./")
            if not entry.isfile() or name not in remaining:
                raise SystemExit("Unexpected or duplicate personal archive")
            remaining.remove(name)
            with (directory / name).open("xb") as output:
                shutil.copyfileobj(bundle.extractfile(entry), output)
    if remaining:
        raise SystemExit("Expected the complete personal archive set")


def prepare_mini(root, run, pr, directory, names, record=None):
    if not names or not names <= PERSONAL:
        raise SystemExit("Use hosted builds for work or unknown packages")
    mini = stalled_build(run, directory)
    owner = repository_owner(api())
    if record is not None:
        record.update(build=mini.build, attempt=mini.attempt, job=mini.job)
    base = reviewed_main(root, mini.build, pr, owner)
    require_no_failure(run, mini.build, owner)
    if any(s["context"].casefold() == context(run, mini) for s in statuses(mini.build)):
        raise SystemExit("Mini result already recorded for this job")
    if directory.exists():
        raise SystemExit("Choose a new output directory")
    if account_id(json.loads(subprocess.check_output(["gh", "api", "user"]))) != owner:
        raise SystemExit("Use the owner's GitHub account")
    with tempfile.TemporaryDirectory(prefix="blood-mini-") as tmp:
        pending = post_result(run, mini, "pending", f"reviewed {mini.build} job {mini.job}")
        try:
            logs = Path.home() / ".local/state/mini-worker"
            logs.mkdir(mode=0o700, parents=True, exist_ok=True)
            log = logs / f"{run}-{mini.attempt}-{mini.job}.log"
            if record is not None:
                record["log"] = str(log)
            with log.open("ab") as stream:
                result = subprocess.run([Path.home() / ".local/bin/mini-worker", "build", mini.build, base, tmp],
                                        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stream,
                                        env={"HOME": str(Path.home()), "PATH": os.environ["PATH"],
                                             "MINI_CONTEXT": context(run, mini), "MINI_PENDING_ID": str(pending["id"])})
            if result.returncode == 1:
                post_result(run, mini, "failure", "Mini build failed")
                pending = None
                raise SystemExit("Mini build failed")
            receipt = f"mini complete {mini.build} {context(run, mini)} {pending['id']}\n".encode()
            if result.returncode or result.stdout != receipt:
                raise SystemExit("Mini unavailable or incomplete")
            inputs = subprocess.check_output(["git", "archive", mini.build, "blood", "scripts/ci-tool-pins.txt"],
                                             cwd=root)
            with tempfile.TemporaryDirectory() as source:
                with tarfile.open(fileobj=io.BytesIO(inputs)) as bundle:
                    bundle.extractall(source, filter="data")
                stamps = expected_source_hashes(Path(source))
            expected = {f"{name}-{stamp[:12]}-{MAC}.tar.gz" for name, stamp in stamps.items() if name in PERSONAL}
            unpack_personal(Path(tmp), expected)
            if not names <= stamps.keys():
                raise SystemExit("Expected the complete personal archive set")
            archives = []
            for name in sorted(names):
                file = Path(tmp) / f"{name}-{stamps[name][:12]}-{MAC}.tar.gz"
                check_personal_archive(name, file)
                archives.append(file)
            check_release_text(archives)
            if stalled_build(run, directory) != mini:
                raise SystemExit("Release attempt changed")
            directory.mkdir(mode=0o700)
            for file in archives:
                shutil.copyfile(file, directory / file.name)
                print(f"{sha256_file(file)}  {file.name}", flush=True)
            post_result(run, mini, "success", manifest_digest(archives))
            pending = None
            require_mini_pass(run, mini, archives)
        finally:
            if pending is not None:
                post_result(run, mini, "error", "Mini unavailable")
    return 0


def publish_release(root: Path, run: str, pr: str, *, mini: MiniBuild | None = None) -> int:
    """Publish only the checked files from the tag build verified against this reviewed checkout."""
    if not run.isdecimal():
        raise SystemExit("Expected the Blood Release workflow run number")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    subprocess.run(["git", "diff", "--exit-code", "--quiet", head], cwd=root, check=True)
    gh = ["gh", "--repo", "cartwmic/dotfiles"]
    if mini is None:
        info = json.loads(subprocess.check_output(gh + ["run", "view", run, "--json",
                          "headSha,headBranch,conclusion,workflowName,event"]))
        build = info["headSha"]
    else:
        build = mini.build
    if not re.fullmatch("[0-9a-f]{40}", build):
        raise SystemExit("Invalid build commit")
    tag = "blood-bins-" + build[:12]
    if mini is None and info != dict(headSha=build, headBranch=tag, conclusion="success",
                                     workflowName="Blood Release", event="push"):
        raise SystemExit("Expected a successful Blood Release tag build")
    check_inputs(root, build)
    with tempfile.TemporaryDirectory(prefix="blood-publish-") as tmp:
        command = gh + ["run", "download", run, "--dir", tmp]
        if mini is not None:
            for plat in LINUX:
                command.extend(["--name", f"blood-bins-{plat}"])
        subprocess.run(command, check=True)
        downloads = []
        stamps = expected_source_hashes(root)
        selected = reviewed_packages(root, head, tag, stamps)
        if mini is not None and not selected <= PERSONAL:
            raise SystemExit("Use hosted builds for work or unknown packages")
        for plat in (*LINUX, MAC):
            folder = Path(tmp) / f"blood-bins-{plat}"
            if mini is not None and plat == MAC:
                folder.mkdir()
            for name, stamp in stamps.items():
                if name not in selected:
                    continue
                file = folder / f"{name}-{stamp[:12]}-{plat}.tar.gz"
                if mini is not None and plat == MAC:
                    source = mini.directory / file.name
                    if not source.is_file() or source.is_symlink():
                        raise SystemExit(f"Missing Mini archive: {file.name}")
                    shutil.copyfile(source, file)
                if not file.is_file() or file.is_symlink():
                    raise SystemExit(f"Missing release archive: {file.name}")
                downloads.append((name, plat, file))
        downloads = verify_downloads(root, build, head, stamps, downloads)
        archives = [file for _, _, file in downloads]
        if mini is not None:
            for name, plat, file in downloads:
                if plat == MAC:
                    check_personal_archive(name, file)
        check_release_text(archives)
        require_reviewed_build(root, pr, head)
        if mini is not None:
            require_mini_pass(run, mini, [file for _, plat, file in downloads if plat == MAC])
        else:
            require_no_failure(run, build, repository_owner(api()), hosted=True)
        subprocess.run(gh + ["release", "create", tag, "--verify-tag", "--title", tag,
                        "--notes", "Prebuilt commands for Linux and macOS. Extract the full archive before running. The repository report needs Git and Python 3. Use Python 3.11 or later for Cargo manifests.",
                        *archives], check=True)
    return 0


def private_release(action, run, pr, directory, *packages):
    started = datetime.now(timezone.utc)
    log = Path.home() / ".local/state/blood/mini-release.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    record = dict(action=action, run=run, pr=pr, packages=packages, started=started.isoformat(), outcome="interrupted")
    try:
        if action == "prepare-mini":
            result = prepare_mini(REPO, run, pr, Path(directory), set(packages), record)
        else:
            mini = stalled_build(run, Path(directory))
            record.update(build=mini.build, attempt=mini.attempt, job=mini.job)
            result = publish_release(REPO, run, pr, mini=mini)
        record["outcome"] = "success"
        return result
    except SystemExit as error:
        record["outcome"] = str(error)
        raise
    except Exception as error:
        record["outcome"] = type(error).__name__
        raise
    finally:
        record["seconds"] = (datetime.now(timezone.utc) - started).total_seconds()
        with log.open("a") as stream:
            print(json.dumps(record), file=stream)


if __name__ == "__main__":
    if sys.argv[1:] == ["prepare"]:
        prepare_release(REPO)
        sys.exit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "publish":
        sys.exit(publish_release(REPO, sys.argv[2], sys.argv[3]))
    if ((len(sys.argv) >= 6 and sys.argv[1] == "prepare-mini")
            or (len(sys.argv) == 5 and sys.argv[1] == "publish-mini")):
        sys.exit(private_release(*sys.argv[1:]))
    sys.exit("usage: blood_release.py prepare | publish RUN PR | prepare-mini RUN MERGED_PR DIR PACKAGE... | publish-mini RUN PR DIR")
