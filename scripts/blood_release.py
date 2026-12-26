"""Build the next downloads without changing any input to the installed updater."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO = Path(__file__).resolve().parents[1]
STAGE = REPO / "scripts/blood-release"
sys.path.insert(0, str(REPO / "scripts"))
from blood import (STR_OR_COMMENT_RE, _blood_source_files, cmd_package, find_packages,
                   has_entry, host_platform, sha256_file)


def stage(root: Path) -> None:
    # The current installer stamps every command with the whole shared workspace.
    # Keep pending sources separate until the downloads can be pinned together.
    shutil.copytree(REPO / "blood", root / "blood", ignore=shutil.ignore_patterns(".blood"))
    shutil.copytree(STAGE / "blood", root / "blood", dirs_exist_ok=True)
    (root / "scripts").mkdir()
    shutil.copyfile(REPO / "scripts/ci-tool-pins.txt", root / "scripts/ci-tool-pins.txt")


def dependency_name(block: str) -> str:
    match = re.search(r'\bname\s*:\s*"([^"]+)"', block)
    if not match:
        raise ValueError("missing dependency name in Blood manifest or lock")
    return match[1]


def package_inputs(pkg: Path) -> tuple[set[str], set[str]]:
    pending = [pkg]
    local: set[str] = set()
    external: set[str] = set()
    while pending:
        current = pending.pop()
        if current.name in local:
            continue
        local.add(current.name)
        manifest = (current / "package.blood").read_text(encoding="utf-8")
        manifest = STR_OR_COMMENT_RE.sub(lambda m: "" if m[0].startswith("//") else m[0], manifest)
        for dep_text in re.split(r'\bDep\s*\{', manifest)[1:]:
            if not re.search(r'\bsource\s*:\s*\.Path\b', dep_text):
                external.add(dependency_name(dep_text))
                continue
            match = re.search(r'\bpath\s*:\s*"([^"]+)"', dep_text)
            if not match:
                raise ValueError(f"missing dependency path in {current}/package.blood")
            path = match[1]
            dep = (current / path).resolve()
            if dep.parent != pkg.parent.resolve():
                raise ValueError(f"expected a sibling Blood package: {path}")
            pending.append(dep)
    return local, external


def expected_source_hashes(source_dir: Path, pkgs: list[Path] | None = None) -> dict[str, str]:
    pins_path = source_dir / "scripts/ci-tool-pins.txt"
    pins = ""
    if pins_path.is_file():
        for line in pins_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("blood "):
                pins += f"pin:{line}\n"
    lock = source_dir / "blood/package.lock"
    locked = {}
    if lock.is_file():
        for block in re.findall(r'LockedDep\s*\{[^}]*\}', lock.read_text(encoding="utf-8")):
            locked[dependency_name(block)] = block
    files = [(rel, sha256_file(p)) for rel, p in _blood_source_files(source_dir)]
    entries = pkgs if pkgs is not None else [p for p in find_packages(source_dir) if has_entry(p)]
    out = {}
    for pkg in entries:
        local, external = package_inputs(pkg)
        inputs = pins + "".join(f"lock:{locked[name]}\n" for name in sorted(external))
        inputs += "".join(f"{rel}:{sha}\n" for rel, sha in files if rel.split("/")[1] in local)
        out[pkg.name] = hashlib.sha256(inputs.encode("utf-8")).hexdigest()
    return out


def _write_deterministic_tar_gz(tar_path: Path, member_name: str, binary: Path,
                                extra: dict[str, Path] | None = None) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, path in {member_name: binary, **(extra or {})}.items():
            data = path.read_bytes()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644 if name.endswith(".py") else 0o755
            tf.addfile(info, io.BytesIO(data))
    with open(tar_path, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            gz.write(buf.getvalue())


def package(root: Path, out: Path, tag: str) -> int:
    raw = root / "raw"
    if cmd_package(raw, tag, root):
        return 1
    plat = host_platform()
    stamps = expected_source_hashes(root)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for line in (raw / f"pins-{plat}.txt").read_text().splitlines():
        name, _, _, repo, filename, _, member = line.split()
        archive = out / f"{name}-{stamps[name][:12]}-{plat}.tar.gz"
        if name == "repo-facts":
            with tarfile.open(raw / filename) as bundle:
                binary = root / name
                binary.write_bytes(bundle.extractfile(name).read())
            member = "libexec/repo-facts"
            skills = REPO / "dot_local/share/agent-harness/canonical/skills"
            extra = {name: STAGE / name,
                     "libexec/designing-the-smallest-version/scripts/repo_facts.py": STAGE / "repo_facts.py",
                     "libexec/designing-the-smallest-version/scripts/repo_facts_io.py": STAGE / "repo_facts_io.py"}
            for script in ("deriving-readable-docs/scripts/surfaces.py",
                           "designing-the-smallest-version/scripts/rust_imports.py"):
                extra[f"libexec/{script}"] = skills / script
            _write_deterministic_tar_gz(archive, member, binary, extra)
        else:
            shutil.copyfile(raw / filename, archive)
        rows.append(f"{name} {tag} {plat} {repo} {archive.name} {sha256_file(archive)} {member}")
    (out / f"pins-{plat}.txt").write_text("\n".join(rows) + "\n")
    return 0


def check_release_text(archives: list[Path]) -> None:
    """Run only on the publishing computer. Never send private terms to a build worker."""
    name = subprocess.check_output(["git", "config", "--global", "user.name"], text=True).split()
    if len(name) < 2:
        raise SystemExit("Cannot check the publisher's first and last name")
    terms = Path.home() / ".config/public-text-check/terms"
    with tempfile.TemporaryDirectory(prefix="blood-public-") as tmp:
        local = Path(tmp) / "terms"
        local.write_text(terms.read_text() + "\n" + "\n".join((name[0], name[-1])) + "\n")
        env = dict(os.environ, PUBLIC_TEXT_TERMS_FILE=str(local), PUBLIC_TEXT_SKIP="")
        for archive in archives:
            with tarfile.open(archive) as bundle:
                if not bundle.getmembers():
                    raise SystemExit(f"Empty release archive: {archive.name}")
                for member in bundle:
                    if not member.isfile() or not member.size:
                        raise SystemExit(f"Unexpected archive entry in {archive.name}")
                    # Keep strings separated at binary data without relying on platform strings(1).
                    text = bundle.extractfile(member).read().decode("utf-8", errors="replace")
                    source = Path(tmp) / "program"
                    source.write_text(re.sub(r"[\x00-\x08\x0b-\x1f\ufffd]+", "\n", text))
                    print(f"Checking {archive.name} / {member.name}", flush=True)
                    result = subprocess.run(["public-text-check", "--repo", "cartwmic/dotfiles",
                                             "--file", f"body={source}"], env=env, check=True,
                                            stdout=subprocess.PIPE, text=True)
                    if not result.stdout.startswith("public-text-check: OK "):
                        raise SystemExit(f"Text check skipped for {archive.name}")


def require_reviewed_build(pr: str, head: str) -> None:
    """Use the installed landing rules for this exact build, before any public upload."""
    if not re.fullmatch(r"[1-9][0-9]*", pr):
        raise SystemExit("Expected the reviewed pull request number")
    check = """
const [root, number, head] = process.argv.slice(1);
const { readRecord } = require(root + "/workflow_clients/land-io.ts");
const { landReady } = require(root + "/workflow_clients/land-ready.ts");
const { openReasons } = require(root + "/change/review.ts");
const { loadSeatModels } = require(root + "/seats/load-seat-models.ts");
const repo = "cartwmic/dotfiles", pr = Number(number);
async function check() {
  const record = readRecord(repo, pr);
  const round = record?.rounds.at(-1);
  if (!round || round.head !== head) throw Error("No review of this commit");
  const reasons = openReasons(record, head, round.intent, loadSeatModels().reviewers);
  if (reasons.length) throw Error("Review is incomplete");
  const gate = landReady({repo, projectPath: process.cwd()});
  const target = {pr, head};
  await gate.ci(target, {names: ["ci-ok"], strict: true}, [target], 0);
  await gate.ci(target, null, [target], 0);
}
check().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", check, Path.home() / ".local/share/agent-harness", pr, head],
                   cwd=REPO, check=True)


def publish_release(root: Path, run: str, pr: str) -> int:
    """Publish only the checked files from the tag build of this checkout."""
    if not run.isdecimal():
        raise SystemExit("Expected the Blood Release workflow run number")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    tag = "blood-bins-" + head[:12]
    gh = ["gh", "--repo", "cartwmic/dotfiles"]
    info = json.loads(subprocess.check_output(gh + ["run", "view", run, "--json",
                      "headSha,headBranch,conclusion,workflowName,event"]))
    if info != dict(headSha=head, headBranch=tag, conclusion="success", workflowName="Blood Release", event="push"):
        raise SystemExit("Expected a successful Blood Release tag build for HEAD")
    with tempfile.TemporaryDirectory(prefix="blood-publish-") as tmp:
        subprocess.run(gh + ["run", "download", run, "--dir", tmp], check=True)
        archives = []
        for plat in ("linux-amd64", "linux-arm64", "darwin-arm64"):
            folder = Path(tmp) / f"blood-bins-{plat}"
            for name, stamp in expected_source_hashes(root).items():
                file = folder / f"{name}-{stamp[:12]}-{plat}.tar.gz"
                if not file.is_file() or file.is_symlink():
                    raise SystemExit(f"Missing release archive: {file.name}")
                archives.append(file)
        check_release_text(archives)
        require_reviewed_build(pr, head)
        subprocess.run(gh + ["release", "create", tag, "--verify-tag", "--title", tag,
                        "--notes", "Prebuilt commands for Linux and macOS. Extract the full archive before running. The repository report needs Git and Python 3. Use Python 3.11 or later for Cargo manifests.",
                        *archives], check=True)
    return 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        stage(root)
        if len(sys.argv) == 4 and sys.argv[1] == "package":
            sys.exit(package(root, Path(sys.argv[2]), sys.argv[3]))
        if len(sys.argv) == 4 and sys.argv[1] == "publish":
            sys.exit(publish_release(root, sys.argv[2], sys.argv[3]))
        sys.exit("usage: blood_release.py package OUT TAG | publish RUN PR")
