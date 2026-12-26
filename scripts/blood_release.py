"""Screen and publish the reviewed Blood release on the publishing computer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from blood import expected_source_hashes, sha256_file


def prepare_rewrites(first: str, draft: dict) -> dict:
    if not re.fullmatch(r"[a-z][a-z0-9-]*", first) or "card" in draft or "sha256" in draft:
        raise ValueError("Use a command name and an unsigned request draft")
    lines = [
        "May we move your small programs to Blood one by one, at home and at work, without asking for each?",
        f"Start with {first}. Each program stays on exactly the machines that have it today, does the same job and arrives through the normal update.",
        *draft["lines"],
    ]
    return {**draft, "lines": [f"{i}. {line}" for i, line in enumerate(lines, 1)]}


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
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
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
        require_reviewed_build(pr, head)
        subprocess.run(gh + ["release", "create", tag, "--verify-tag", "--title", tag,
                        "--notes", "Prebuilt commands for Linux and macOS. Extract the full archive before running. The repository report needs Git and Python 3. Use Python 3.11 or later for Cargo manifests.",
                        *archives], check=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "prepare":
        print(json.dumps(prepare_rewrites(sys.argv[2], json.load(sys.stdin)), indent=2))
        sys.exit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "publish":
        sys.exit(publish_release(REPO, sys.argv[2], sys.argv[3]))
    sys.exit("usage: blood_release.py prepare COMMAND < draft.json | publish RUN PR")
