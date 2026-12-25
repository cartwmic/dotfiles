#!/usr/bin/env python3
"""Blood toolchain apply/build and CI check helper.

Subcommands:
  apply [SOURCE_DIR]  Install pinned blood via ci-install-tool.sh (logging failures), reconcile removed
                      packages, and build all blood/*/ packages outside the checkout into
                      ~/.local/share/blood/bin. Missing/old clang (<16) warns and exits 0.
  check               Ensure pinned blood (cached), require clang 16+, check/test/build tests/blood/smoke
                      and every blood/*/ package outside the checkout, and run the smoke binary.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CLANG_RE = re.compile(r"clang version (\d+)")
ENTRY_RE = re.compile(r"\bentry\s*:")
STR_OR_COMMENT_RE = re.compile(r'//[^\n]*|"(?:\\.|[^"\\])*"')


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "blood"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def log_jsonl(filename: str, action: str, outcome: str, start_ms: int, **extra: object) -> None:
    path = state_dir() / filename
    row = {
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": str(uuid.uuid4()),
        "action": action,
        "outcome": outcome,
        "duration_ms": max(0, int(time.time() * 1000) - start_ms),
        **extra,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def clang_hint() -> str:
    if platform.system() == "Darwin":
        return "xcode-select --install"
    if shutil.which("pacman"):
        return "sudo pacman -S --needed clang"
    if shutil.which("apt-get"):
        return "sudo apt-get update && sudo apt-get install -y clang"
    return "install clang 16 or newer with your package manager"


def check_clang() -> tuple[bool, int | None, str]:
    cc = os.environ.get("BLOOD_CC") or "clang"
    resolved = cc if os.path.isfile(cc) and os.access(cc, os.X_OK) else shutil.which(cc)
    if not resolved:
        return False, None, f"{cc} not found (Blood needs clang 16+)"
    r = subprocess.run([resolved, "--version"], capture_output=True, text=True, timeout=30)
    m = CLANG_RE.search(r.stdout + "\n" + r.stderr)
    if not m:
        return False, None, f"could not parse clang major version from {cc}"
    major = int(m.group(1))
    if major < 16:
        return False, major, f"{cc} is major version {major} (Blood needs clang 16+)"
    return True, major, resolved


def find_packages(root: Path) -> list[Path]:
    blood_root = root / "blood"
    if not blood_root.is_dir():
        return []
    return sorted(
        d for d in blood_root.iterdir()
        if d.is_dir() and not d.name.startswith(".") and (d / "package.blood").is_file()
    )


def has_entry(pkg: Path) -> bool:
    text = (pkg / "package.blood").read_text(encoding="utf-8")
    return bool(ENTRY_RE.search(STR_OR_COMMENT_RE.sub(" ", text)))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_installed(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_installed(path: Path, data: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _blood_source_files(source_dir: Path) -> list[tuple[str, Path]]:
    blood_root = source_dir / "blood"
    if not blood_root.is_dir():
        return []
    files: list[tuple[str, Path]] = []
    for p in blood_root.rglob("*"):
        if p.is_dir():
            continue
        rel = p.relative_to(source_dir).as_posix()
        if "/.blood/" in f"/{rel}" or rel.endswith("/.blood"):
            continue
        files.append((rel, p))
    files.sort(key=lambda item: item[0])
    return files


def expected_source_hashes(source_dir: Path) -> dict[str, str]:
    pins_path = source_dir / "scripts/ci-tool-pins.txt"
    pins = ""
    if pins_path.is_file():
        for line in pins_path.read_text(encoding="utf-8").split("\n"):
            if line.startswith("blood "):
                pins += f"pin:{line}\n"
    all_files = _blood_source_files(source_dir)
    shared = "".join(
        f"{rel}:{sha256_file(p)}\n"
        for rel, p in all_files
        if rel in ("blood/package.blood", "blood/package.lock") or rel.startswith("blood/common/")
    )
    out: dict[str, str] = {}
    for pkg in find_packages(source_dir):
        if not has_entry(pkg):
            continue
        prefix = f"blood/{pkg.name}/"
        pkg_lines = "".join(f"{rel}:{sha256_file(p)}\n" for rel, p in all_files if rel.startswith(prefix))
        out[pkg.name] = hashlib.sha256((pins + shared + pkg_lines).encode("utf-8")).hexdigest()
    return out


def has_fallback_wrapper(source_dir: Path, name: str) -> bool:
    return (source_dir / f"dot_local/bin/executable_{name}").is_file()


def _write_stamp(dest_dir: Path, name: str, src_hash: str) -> None:
    stamp = dest_dir / f".{name}.stamp"
    tmp = dest_dir / f".{name}.stamp.tmp.{os.getpid()}"
    tmp.write_text(f"{src_hash}\n", encoding="utf-8")
    os.replace(tmp, stamp)


def _unlink_stamp(dest_dir: Path, name: str) -> None:
    stamp = dest_dir / f".{name}.stamp"
    try:
        stamp.unlink()
    except FileNotFoundError:
        pass


def _target_dir_for(meta_dict: dict, out_bin: Path, out_libexec: Path) -> Path:
    return out_libexec if meta_dict.get("install_dir") == "libexec" else out_bin


def reconcile_installed(
    installed_path: Path,
    out_bin: Path,
    out_libexec: Path,
    expected: dict[str, str],
    *,
    stale_removable: set[str] | None = None,
) -> list[str]:
    prev = load_installed(installed_path)
    if not prev:
        return []
    removed: list[str] = []
    kept = dict(prev)
    for name, meta in sorted(prev.items()):
        in_source = name in expected
        meta_dict = meta if isinstance(meta, dict) else {}
        is_stale = in_source and bool(stale_removable and name in stale_removable) and meta_dict.get("src_sha256") != expected[name]
        if in_source and not is_stale:
            continue
        target_dir = _target_dir_for(meta_dict, out_bin, out_libexec)
        target = target_dir / name
        want = meta_dict.get("bin_sha256")
        if target.is_file() and not target.is_symlink():
            if want and sha256_file(target) == want:
                target.unlink()
                _unlink_stamp(target_dir, name)
                removed.append(name)
            else:
                print(f"[blood] WARN: leaving {target} untouched (checksum differs from installed.json)", file=sys.stderr)
        else:
            _unlink_stamp(target_dir, name)
        kept.pop(name, None)
    if kept != prev:
        save_installed(installed_path, kept)
    return removed


def blood_version(blood_bin: str) -> str:
    r = subprocess.run([blood_bin, "--version"], capture_output=True, text=True, timeout=30)
    return (r.stdout.splitlines()[0] if r.stdout.splitlines() else "").strip()


def cmd_apply(source_dir: Path, install_tool: bool) -> int:
    start_ms = int(time.time() * 1000)
    out_bin = Path(os.environ.get("BLOOD_INSTALL_BIN") or Path.home() / ".local/share/blood/bin")
    out_libexec = Path(os.environ.get("BLOOD_INSTALL_LIBEXEC") or out_bin.parent / "libexec")
    installed_path = state_dir() / "installed.json"

    if install_tool:
        inst = subprocess.run(
            ["sh", str(source_dir / "scripts/ci-install-tool.sh"), "blood", str(Path.home() / ".local/bin")],
            text=True,
        )
        if inst.returncode != 0:
            log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, error="ci-install-tool blood failed")
            return inst.returncode

    pkgs = [p for p in find_packages(source_dir) if has_entry(p)]
    expected = expected_source_hashes(source_dir)
    wrapped_names = {p.name for p in pkgs if has_fallback_wrapper(source_dir, p.name)}

    blood_bin = os.environ.get("BLOOD_BIN") or ""
    if not blood_bin:
        cand = Path.home() / ".local/bin/blood"
        blood_bin = str(cand) if cand.is_file() and os.access(cand, os.X_OK) else (shutil.which("blood") or "")
    if not blood_bin or not os.access(blood_bin, os.X_OK):
        removed = reconcile_installed(installed_path, out_bin, out_libexec, expected) if not pkgs else []
        msg = "blood executable not found"
        print(f"[blood] ERROR: {msg}", file=sys.stderr)
        log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, removed=removed, error=msg)
        return 1

    ver = blood_version(blood_bin)
    cc_ok, _, cc_detail = check_clang()
    if not cc_ok:
        # Clean up removed packages and stale wrapped binaries (which have Python fallbacks).
        # Never delete standalone Blood-only tools (such as lead-next) when Clang is absent.
        removed = reconcile_installed(installed_path, out_bin, out_libexec, expected, stale_removable=wrapped_names)
        skipped = [p.name for p in pkgs]
        skip_note = f" ({', '.join(skipped)})" if skipped else ""
        print(
            f"[blood] WARN: {cc_detail}; skipping Blood builds{skip_note} — Python fallback commands stay in place for wrapped tools (install with: {clang_hint()})",
            file=sys.stderr,
        )
        log_jsonl("install.jsonl", "blood_apply", "skipped-no-clang", start_ms, blood_version=ver, skipped=skipped, removed=removed, error=cc_detail)
        return 0

    if not pkgs:
        removed = reconcile_installed(installed_path, out_bin, out_libexec, expected)
        log_jsonl("install.jsonl", "blood_apply", "ok", start_ms, blood_version=ver, built=[], removed=removed)
        print(f"[blood] ok: built=[] removed={removed} ({ver})")
        return 0

    db_root = cache_dir() / "dotfiles-blood-db"
    db_root.mkdir(parents=True, exist_ok=True)
    out_bin.mkdir(parents=True, exist_ok=True)
    out_libexec.mkdir(parents=True, exist_ok=True)

    # Build every package into a staging folder first so a build failure leaves existing binaries and installed.json untouched.
    staged: list[tuple[str, Path, str]] = []
    with tempfile.TemporaryDirectory(prefix="blood-build-") as scratch:
        stage_dir = Path(scratch)
        for pkg in pkgs:
            if not fetch_locked_deps(blood_bin, pkg):
                msg = f"blood pkg fetch failed for {pkg.name}"
                print(f"[blood] ERROR: {msg}", file=sys.stderr)
                log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, blood_version=ver, error=msg)
                return 1
            pkg_db = db_root / hashlib.sha256(pkg.name.encode()).hexdigest()[:16]
            pkg_db.mkdir(parents=True, exist_ok=True)
            out_tmp = stage_dir / f"{len(staged)}.bin"
            r = subprocess.run([blood_bin, "--db", str(pkg_db), "build", "--release", "-o", str(out_tmp)], cwd=pkg)
            if r.returncode != 0:
                msg = f"blood build failed for {pkg.name}"
                print(f"[blood] ERROR: {msg}", file=sys.stderr)
                log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, blood_version=ver, error=msg)
                return 1
            out_tmp.chmod(0o755)
            staged.append((pkg.name, out_tmp, sha256_file(out_tmp)))

        installed = load_installed(installed_path)
        for name, out_tmp, digest in staged:
            is_wrapped = name in wrapped_names
            dest_dir = out_libexec if is_wrapped else out_bin
            install_dir_tag = "libexec" if is_wrapped else "bin"
            prev_meta = installed.get(name) if isinstance(installed.get(name), dict) else {}
            prev_dir = _target_dir_for(prev_meta, out_bin, out_libexec) if prev_meta else dest_dir

            dest_tmp = dest_dir / f".{name}.tmp.{os.getpid()}"
            shutil.copy2(out_tmp, dest_tmp)
            os.replace(dest_tmp, dest_dir / name)
            src_hash = expected[name]
            _write_stamp(dest_dir, name, src_hash)

            if prev_dir != dest_dir:
                old_target = prev_dir / name
                old_want = prev_meta.get("bin_sha256")
                if old_target.is_file() and not old_target.is_symlink() and old_want and sha256_file(old_target) == old_want:
                    old_target.unlink()
                    _unlink_stamp(prev_dir, name)

            installed[name] = {
                "bin_sha256": digest,
                "blood_version": ver,
                "install_dir": install_dir_tag,
                "src_sha256": src_hash,
            }
            save_installed(installed_path, installed)

    removed = reconcile_installed(installed_path, out_bin, out_libexec, expected)
    built = [name for name, _, _ in staged]
    log_jsonl("install.jsonl", "blood_apply", "ok", start_ms, blood_version=ver, built=built, removed=removed)
    print(f"[blood] ok: built={built} removed={removed} ({ver})")
    return 0


def fetch_locked_deps(blood_bin: str, pkg: Path) -> bool:
    for candidate in (pkg, pkg.parent):
        if (candidate / "package.lock").is_file():
            return subprocess.run([blood_bin, "pkg", "fetch"], cwd=candidate).returncode == 0
    return True


def ensure_cached_blood(pins_path: Path) -> str:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        return env_bin
    ver = ""
    for line in pins_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and parts[0] == "blood":
            ver = parts[1]
            break
    if not ver:
        raise RuntimeError(f"no blood pin in {pins_path}")
    target = cache_dir() / "dotfiles-ci" / f"blood-{ver}-{platform.system()}-{platform.machine()}"
    exe = target / "blood"
    if not (exe.is_file() and os.access(exe, os.X_OK)):
        target.parent.mkdir(parents=True, exist_ok=True)
        part = Path(tempfile.mkdtemp(prefix=".blood-part-", dir=target.parent))
        r = subprocess.run(["sh", str(REPO / "scripts/ci-install-tool.sh"), "blood", str(part)])
        if r.returncode != 0:
            shutil.rmtree(part, ignore_errors=True)
            raise RuntimeError("ci-install-tool blood failed")
        try:
            os.rename(part, target)
        except OSError:
            if not (exe.is_file() and os.access(exe, os.X_OK)):
                shutil.rmtree(target, ignore_errors=True)
                os.rename(part, target)
            else:
                shutil.rmtree(part, ignore_errors=True)
    return str(exe)


def cmd_check() -> int:
    start_ms = int(time.time() * 1000)
    pins_path = Path(os.environ.get("CI_TOOL_PINS") or REPO / "scripts/ci-tool-pins.txt")
    try:
        blood_bin = ensure_cached_blood(pins_path)
    except RuntimeError as err:
        print(f"[blood] ERROR: {err}", file=sys.stderr)
        log_jsonl("check.jsonl", "blood_check", "failed", start_ms, error=str(err))
        return 1

    if not os.access(blood_bin, os.X_OK):
        msg = f"blood binary not executable: {blood_bin}"
        print(f"[blood] ERROR: {msg}", file=sys.stderr)
        log_jsonl("check.jsonl", "blood_check", "failed", start_ms, error=msg)
        return 1

    ver = blood_version(blood_bin)
    print(f"[blood] toolchain: {ver} ({blood_bin})")

    cc_ok, major, cc_detail = check_clang()
    if not cc_ok:
        print(f"[blood] ERROR: {cc_detail}", file=sys.stderr)
        log_jsonl("check.jsonl", "blood_check", "failed", start_ms, blood_version=ver, error=cc_detail)
        return 1
    print(f"[blood] C compiler: {cc_detail} (clang {major})")

    smoke_dir = REPO / "tests/blood/smoke"
    pkg_dirs = [smoke_dir, *find_packages(REPO)]
    checked: list[str] = []

    with tempfile.TemporaryDirectory(prefix="blood-check-") as scratch:
        scratch_dir = Path(scratch)
        for idx, pkg in enumerate(pkg_dirs):
            rel = pkg.relative_to(REPO).as_posix()
            db = scratch_dir / f"db-{idx}"
            db.mkdir()
            print(f"[blood] checking {rel}")
            if not fetch_locked_deps(blood_bin, pkg):
                msg = f"blood pkg fetch failed in {rel}"
                log_jsonl("check.jsonl", "blood_check", "failed", start_ms, blood_version=ver, packages=checked, error=msg)
                return 1
            for verb in ("check", "test"):
                if subprocess.run([blood_bin, "--db", str(db), verb], cwd=pkg).returncode != 0:
                    msg = f"blood {verb} failed in {rel}"
                    log_jsonl("check.jsonl", "blood_check", "failed", start_ms, blood_version=ver, packages=checked, error=msg)
                    return 1
            if has_entry(pkg):
                out_exe = scratch_dir / f"bin-{idx}"
                if subprocess.run([blood_bin, "--db", str(db), "build", "--release", "-o", str(out_exe)], cwd=pkg).returncode != 0:
                    msg = f"blood build failed in {rel}"
                    log_jsonl("check.jsonl", "blood_check", "failed", start_ms, blood_version=ver, packages=checked, error=msg)
                    return 1
                if pkg == smoke_dir:
                    run = subprocess.run([str(out_exe)], capture_output=True, text=True, timeout=30)
                    if run.returncode != 0 or run.stdout.strip() != "blood-smoke ok":
                        msg = f"smoke binary failed (exit {run.returncode}, stdout {run.stdout.strip()!r})"
                        print(f"[blood] ERROR: {msg}", file=sys.stderr)
                        log_jsonl("check.jsonl", "blood_check", "failed", start_ms, blood_version=ver, packages=checked, error=msg)
                        return 1
                    print(f"[blood] smoke binary verified: {run.stdout.strip()}")
            checked.append(rel)

    log_jsonl("check.jsonl", "blood_check", "ok", start_ms, blood_version=ver, packages=checked)
    print(f"[blood] PASS: {' '.join(checked)}")
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("apply", "build", "check"):
        print("usage: blood.py apply [SOURCE_DIR] | build [SOURCE_DIR] | check", file=sys.stderr)
        return 2
    if argv[0] == "check":
        return cmd_check()
    source_dir = Path(argv[1]).resolve() if len(argv) > 1 else REPO
    return cmd_apply(source_dir, install_tool=(argv[0] == "apply"))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
