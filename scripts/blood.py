#!/usr/bin/env python3
"""Blood toolchain apply/build, prebuilt delivery, packaging, and CI check helper.

Subcommands:
  apply [SOURCE_DIR]      With Clang 16+: install pinned blood via ci-install-tool.sh and build all
                          home commands into ~/.local/share/blood/bin (standalone tools)
                          and ~/.local/share/blood/bin/.native (wrapped rewrites).
                          Without Clang 16+: skip downloading blood and install SHA-256-verified
                          prebuilt binaries from scripts/ci-tool-pins.txt after verifying src12
                          and --help, logging prebuilt-ok/stale/failed/unsupported and exiting 0.
  work-tools             Install the pinned report and comment selector on Apple silicon.
  build [SOURCE_DIR]      Same as apply without installing the blood compiler.
  stamps                  Print each command’s source hash and name for the launcher.
  check                   Ensure pinned blood (cached), require clang 16+, check/test/build
                          tests/blood/smoke and every blood/*/ package, and run the smoke binary.
  package OUT_DIR TAG     Build all blood/*/ entry packages (with -Wl,-z,nopack-relative-relocs via
                          BLOOD_CC on Linux), verify --help and (on Linux) glibc <= 2.34 with no
                          RELR, write tarballs + pin rows.
"""
from __future__ import annotations

import datetime
import gzip
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CLANG_RE = re.compile(r"clang version (\d+)")
ENTRY_RE = re.compile(r"\bentry\s*:")
STR_OR_COMMENT_RE = re.compile(r'//[^\n]*|"(?:\\.|[^"\\])*"')
GLIBC_VER_RE = re.compile(r"\bGLIBC_(\d+)\.(\d+)\b")
MAX_LINUX_GLIBC = (2, 34)


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "blood"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def host_platform() -> str | None:
    sys_name = platform.system()
    mach = platform.machine().lower()
    os_part = {"Linux": "linux", "Darwin": "darwin"}.get(sys_name)
    cpu_part = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(mach)
    if not os_part or not cpu_part:
        return None
    plat = f"{os_part}-{cpu_part}"
    return plat if plat in ("linux-amd64", "linux-arm64", "darwin-arm64") else None


def log_jsonl(filename: str, action: str, outcome: str, start_ms: int, row_id: str | None = None, **extra: object) -> None:
    path = state_dir() / filename
    row = {
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": row_id or str(uuid.uuid4()),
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
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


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


def has_fallback_wrapper(source_dir: Path, name: str) -> bool:
    return (source_dir / f"dot_local/bin/executable_{name}").is_file()


def read_pin(pins_path: Path, tool: str, plat: str) -> tuple[str, str, str, str, str] | None:
    if not pins_path.is_file():
        return None
    for line in pins_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 7 and parts[0] == tool and parts[2] == plat:
            return (parts[1], parts[3], parts[4], parts[5], parts[6])
    return None


def selector_archive() -> bytes:
    import http.client
    import urllib.request

    name = "test-changed"
    plat = host_platform()
    pin = read_pin(REPO / "scripts/ci-tool-pins.txt", name, plat) if plat else None
    if not pin:
        raise ValueError("no selector for this platform")
    tag, repo, filename, digest, member = pin
    stamp = expected_source_hashes(REPO, [REPO / "blood" / name])[name]
    if filename != f"{name}-{stamp[:12]}-{plat}.tar.gz" or member != name or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("selector does not match this checkout")
    cache = cache_dir() / "blood" / name
    archive = cache / f"{digest}.tar.gz"
    try:
        data = archive.read_bytes()
    except FileNotFoundError:
        data = b""
    if hashlib.sha256(data).hexdigest() != digest:
        base = os.environ.get("CI_TOOL_BASE_URL", "https://github.com")
        url = f"{base}/{repo}/releases/download/{tag}/{filename}"
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("selector checksum mismatch")
        except (OSError, http.client.HTTPException, ValueError) as error:
            if isinstance(error, PermissionError) or isinstance(getattr(error, "reason", None), PermissionError):
                raise PermissionError("selector download refused") from error
            state_dir().mkdir(parents=True, exist_ok=True)
            (state_dir() / "retry-selector").touch()
            (state_dir() / "retry").write_text(str(uuid.uuid4()))
            raise ValueError(f"selector download unavailable: {error}") from error
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, archive)
    (state_dir() / "retry-selector").unlink(missing_ok=True)
    return data


def checkout_selector(directory: Path) -> Path:
    data = selector_archive()
    exe = directory / "test-changed"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        exe.write_bytes(bundle.extractfile(exe.name).read())
    exe.chmod(0o700)
    return exe


def _write_stamp(dest_dir: Path, name: str, src_hash: str) -> None:
    stamp = dest_dir / f".{name}.stamp"
    tmp = dest_dir / f".{name}.stamp.tmp.{os.getpid()}"
    try:
        tmp.write_text(f"{src_hash}\n", encoding="utf-8")
        os.replace(tmp, stamp)
    finally:
        tmp.unlink(missing_ok=True)


def _unlink_stamp(dest_dir: Path, name: str) -> None:
    stamp = dest_dir / f".{name}.stamp"
    try:
        stamp.unlink()
    except FileNotFoundError:
        pass


def _target_dir_for(meta_dict: dict, out_bin: Path, out_native: Path) -> Path:
    return out_native if meta_dict.get("install_dir") == "native" else out_bin


def reconcile_installed(
    installed_path: Path,
    out_bin: Path,
    out_native: Path,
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
        target_dir = _target_dir_for(meta_dict, out_bin, out_native)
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


def _install_binary(
    installed: dict[str, dict],
    installed_path: Path,
    name: str,
    staged_path: Path,
    digest: str,
    src_hash: str,
    is_wrapped: bool,
    out_bin: Path,
    out_native: Path,
    extra_meta: dict[str, str],
) -> None:
    dest_dir = out_native if is_wrapped else out_bin
    dest_dir.mkdir(parents=True, exist_ok=True)
    install_dir_tag = "native" if is_wrapped else "bin"
    prev_meta = installed.get(name) if isinstance(installed.get(name), dict) else {}
    prev_dir = _target_dir_for(prev_meta, out_bin, out_native) if prev_meta else dest_dir

    dest_tmp = dest_dir / f".{name}.tmp.{os.getpid()}"
    try:
        shutil.copy2(staged_path, dest_tmp)
        dest_tmp.chmod(0o755)
        if is_wrapped:
            _unlink_stamp(dest_dir, name)
        os.replace(dest_tmp, dest_dir / name)
    finally:
        dest_tmp.unlink(missing_ok=True)

    # Remove legacy bin/<name> copy once a wrapped binary moves into bin/.native/<name>.
    if prev_dir != dest_dir:
        old_target = prev_dir / name
        old_want = prev_meta.get("bin_sha256")
        if old_target.is_file() and not old_target.is_symlink() and old_want and sha256_file(old_target) == old_want:
            old_target.unlink()
            _unlink_stamp(prev_dir, name)

    installed[name] = {
        "bin_sha256": digest,
        "install_dir": install_dir_tag,
        "src_sha256": src_hash,
        **extra_meta,
    }
    save_installed(installed_path, installed)
    _write_stamp(dest_dir, name, src_hash)


def blood_version(blood_bin: str) -> str:
    r = subprocess.run([blood_bin, "--version"], capture_output=True, text=True, timeout=30)
    return (r.stdout.splitlines()[0] if r.stdout.splitlines() else "").strip()


def _verify_help(binary: Path) -> tuple[bool, str]:
    try:
        r = subprocess.run([str(binary), "--help"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, str(err)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        msg = detail[0] if detail else f"exit {r.returncode}"
        return False, f"--help exited {r.returncode}: {msg}"
    return True, "ok"


def _drop_wrapped_binary(
    installed: dict[str, dict],
    installed_path: Path,
    name: str,
    out_bin: Path,
    out_native: Path,
) -> bool:
    removed = False
    meta = installed.get(name)
    meta_dict = meta if isinstance(meta, dict) else {}
    want = meta_dict.get("bin_sha256")
    # Always remove the native stamp so blood-exec falls back to Python even when a locally replaced binary is preserved.
    _unlink_stamp(out_native, name)
    if meta_dict:
        target_dir = _target_dir_for(meta_dict, out_bin, out_native)
        target = target_dir / name
        if target.is_file() and not target.is_symlink():
            if want and sha256_file(target) == want:
                target.unlink()
                _unlink_stamp(target_dir, name)
                removed = True
            else:
                print(f"[blood] WARN: leaving {target} untouched (checksum differs from installed.json)", file=sys.stderr)
        else:
            _unlink_stamp(target_dir, name)
        installed.pop(name, None)
        save_installed(installed_path, installed)
    return removed


def _is_prebuilt_current(
    meta_dict: dict,
    name: str,
    src_hash: str,
    pin_version: str,
    pin_sha256: str,
    is_wrapped: bool,
    out_bin: Path,
    out_native: Path,
) -> bool:
    want_dir_tag = "native" if is_wrapped else "bin"
    if (
        meta_dict.get("src_sha256") != src_hash
        or meta_dict.get("pin_version") != pin_version
        or meta_dict.get("pin_sha256") != pin_sha256
        or meta_dict.get("install_dir") != want_dir_tag
    ):
        return False
    want_sha = meta_dict.get("bin_sha256")
    if not want_sha:
        return False
    dest_dir = out_native if is_wrapped else out_bin
    target = dest_dir / name
    stamp = dest_dir / f".{name}.stamp"
    if not (target.is_file() and not target.is_symlink() and os.access(target, os.X_OK) and stamp.is_file()):
        return False
    try:
        if stamp.read_text(encoding="utf-8").strip() != src_hash:
            return False
    except OSError:
        return False
    return sha256_file(target) == want_sha


def _apply_prebuilt(
    source_dir: Path,
    pkgs: list[Path],
    expected: dict[str, str],
    wrapped_names: set[str],
    out_bin: Path,
    out_native: Path,
    installed_path: Path,
    start_ms: int,
    cc_detail: str,
    *,
    work_tools: bool = False,
) -> int:
    apply_id = str(uuid.uuid4())
    if not pkgs:
        removed = reconcile_installed(installed_path, out_bin, out_native, expected)
        log_jsonl("install.jsonl", "blood_apply", "prebuilt-ok", start_ms, row_id=apply_id, installed=[], skipped=[], removed=removed, packages={})
        print(f"[blood] prebuilt ok: installed=[] removed={removed}")
        return 0

    plat = host_platform()
    pins_path = source_dir / "scripts/ci-tool-pins.txt"
    if work_tools:
        if plat != "darwin-arm64":
            plat = None
    else:
        pins_path = Path(os.environ.get("CI_TOOL_PINS") or pins_path)
    installer = source_dir / "scripts/ci-install-tool.sh"
    installed = load_installed(installed_path)
    installed_ok: list[str] = []
    skipped: list[str] = []
    pkg_outcomes: dict[str, str] = {}
    dropped_failed: list[str] = []
    refusal = ""

    with tempfile.TemporaryDirectory(prefix="blood-prebuilt-") as scratch:
        scratch_dir = Path(scratch)
        for pkg in pkgs:
            name = pkg.name
            src_hash = expected[name]
            src12 = src_hash[:12]
            if not plat:
                refusal = f"unsupported platform {platform.system()}/{platform.machine()}"
                log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-unsupported", start_ms, apply_id=apply_id, package=name, error=refusal)
                pkg_outcomes[name] = "prebuilt-unsupported"
                if name in wrapped_names and _drop_wrapped_binary(installed, installed_path, name, out_bin, out_native):
                    dropped_failed.append(name)
                skipped.append(name)
                if work_tools and refusal:
                    break
                continue

            want_file = f"{name}-{src12}-{plat}.tar.gz"
            pin = read_pin(pins_path, name, plat)
            if pin is None or pin[2] != want_file:
                log_jsonl(
                    "install.jsonl",
                    "blood_apply_package",
                    "prebuilt-stale",
                    start_ms,
                    apply_id=apply_id,
                    package=name,
                    platform=plat,
                    expected_file=want_file,
                    pinned_file=pin[2] if pin else None,
                    error=cc_detail,
                )
                pkg_outcomes[name] = "prebuilt-stale"
                if name in wrapped_names and _drop_wrapped_binary(installed, installed_path, name, out_bin, out_native):
                    dropped_failed.append(name)
                skipped.append(name)
                continue

            cur_meta = installed.get(name) if isinstance(installed.get(name), dict) else {}
            if _is_prebuilt_current(cur_meta, name, src_hash, pin[0], pin[3], name in wrapped_names, out_bin, out_native):
                log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-ok", start_ms, apply_id=apply_id, package=name, platform=plat, pin_version=pin[0], src12=src12, reused=True)
                pkg_outcomes[name] = "prebuilt-ok"
                installed_ok.append(name)
                continue

            stage_dir = scratch_dir / name
            stage_dir.mkdir(parents=True, exist_ok=True)
            dl_env = {**os.environ, "CI_TOOL_PINS": str(pins_path)}
            dl = subprocess.run(
                ["sh", str(installer), name, str(stage_dir)],
                env=dl_env,
                capture_output=True,
                text=True,
            )
            if dl.returncode != 0:
                err_line = (dl.stderr or dl.stdout).strip().splitlines()
                err_msg = " ".join(err_line) if err_line else f"ci-install-tool exit {dl.returncode}"
                if dl.returncode == os.EX_NOPERM:
                    refusal = err_msg
                log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-failed", start_ms, apply_id=apply_id, package=name, platform=plat, error=err_msg)
                pkg_outcomes[name] = "prebuilt-failed"
                if name in wrapped_names and _drop_wrapped_binary(installed, installed_path, name, out_bin, out_native):
                    dropped_failed.append(name)
                skipped.append(name)
                if work_tools and refusal:
                    break
                continue

            staged_bin = stage_dir / name
            ok_help, help_detail = _verify_help(staged_bin)
            if not ok_help:
                refusal = help_detail
                log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-unsupported", start_ms, apply_id=apply_id, package=name, platform=plat, error=help_detail)
                pkg_outcomes[name] = "prebuilt-unsupported"
                if name in wrapped_names and _drop_wrapped_binary(installed, installed_path, name, out_bin, out_native):
                    dropped_failed.append(name)
                skipped.append(name)
                if work_tools and refusal:
                    break
                continue

            try:
                digest = sha256_file(staged_bin)
                _install_binary(
                    installed,
                    installed_path,
                    name,
                    staged_bin,
                    digest,
                    src_hash,
                    name in wrapped_names,
                    out_bin,
                    out_native,
                    {"pin_version": pin[0], "pin_sha256": pin[3], "source": "prebuilt"},
                )
            except OSError as exc:
                if not work_tools:
                    raise
                refusal = str(exc)
                pkg_outcomes[name] = "prebuilt-failed"
                skipped.append(name)
                log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-failed", start_ms,
                          apply_id=apply_id, package=name, platform=plat, error=refusal)
                break
            log_jsonl("install.jsonl", "blood_apply_package", "prebuilt-ok", start_ms, apply_id=apply_id, package=name, platform=plat, pin_version=pin[0], src12=src12)
            pkg_outcomes[name] = "prebuilt-ok"
            installed_ok.append(name)

    # Clean up removed packages and any stale wrapped binaries (never standalone tools like lead-next).
    removed = dropped_failed
    if not work_tools:
        stale = reconcile_installed(installed_path, out_bin, out_native, expected, stale_removable=wrapped_names)
        removed = sorted(set(dropped_failed) | set(stale))

    outcomes_set = set(pkg_outcomes.values())
    if not skipped:
        overall = "prebuilt-ok"
    elif "prebuilt-failed" in outcomes_set:
        overall = "prebuilt-failed"
    elif "prebuilt-unsupported" in outcomes_set:
        overall = "prebuilt-unsupported"
    else:
        overall = "prebuilt-stale"
    availability = {}
    for tool in skipped:
        if tool in wrapped_names:
            availability[tool] = "fallback"
        elif (out_bin / tool).is_file() and os.access(out_bin / tool, os.X_OK):
            availability[tool] = "kept previous"
        else:
            availability[tool] = "missing"
    log_jsonl(
        "install.jsonl",
        "blood_apply",
        overall,
        start_ms,
        row_id=apply_id,
        platform=plat,
        installed=installed_ok,
        skipped=skipped,
        removed=removed,
        packages=pkg_outcomes,
        availability=availability,
    )

    if plat and skipped and not (work_tools and refusal):
        (state_dir() / "retry").write_text(apply_id)
    if work_tools and refusal:
        print(f"[blood] {name}: {refusal}", file=sys.stderr)
        print("[blood] STOP: Report this failure. Do not bypass protection. Later setup steps did not run.", file=sys.stderr)
        return 1
    if skipped:
        groups = []
        for status in ("missing", "kept previous", "fallback"):
            names = [tool for tool, state in availability.items() if state == status]
            if names:
                groups.append(f"{status}: {', '.join(names)}")
        print("[blood] WARN: " + "; ".join(groups), file=sys.stderr)
        if not work_tools:
            print(f"[blood] {cc_detail}. To build locally: {clang_hint()}", file=sys.stderr)
    if installed_ok or not skipped:
        print(f"[blood] prebuilt ok: installed={installed_ok} skipped={skipped} removed={removed}")
    return 0


def install_packages(source_dir: Path, *, work_tools: bool = False) -> tuple[list[Path], set[str]]:
    """The update and profile comparison must agree on which programs go on PATH."""
    if work_tools:
        names = ("repo-facts", "shx-waiting")
        return [source_dir / "blood" / name for name in names], set(names)
    pkgs = [p for p in find_packages(source_dir) if has_entry(p) and p.name != "test-changed"]
    return pkgs, {p.name for p in pkgs if has_fallback_wrapper(source_dir, p.name)}


def cmd_apply(source_dir: Path, install_tool: bool) -> int:
    start_ms = int(time.time() * 1000)
    out_bin = Path(os.environ.get("BLOOD_INSTALL_BIN") or Path.home() / ".local/share/blood/bin")
    out_native = Path(os.environ.get("BLOOD_INSTALL_NATIVE") or out_bin / ".native")
    installed_path = state_dir() / "installed.json"

    pkgs, wrapped_names = install_packages(source_dir)
    expected = expected_source_hashes(source_dir, pkgs)

    # Check Clang BEFORE downloading the 130 MB Blood compiler: hosts without Clang 16+ use prebuilt binaries instead.
    cc_ok, _, cc_detail = check_clang()
    if not cc_ok:
        return _apply_prebuilt(source_dir, pkgs, expected, wrapped_names, out_bin, out_native, installed_path, start_ms, cc_detail)

    if install_tool:
        inst = subprocess.run(
            ["sh", str(source_dir / "scripts/ci-install-tool.sh"), "blood", str(Path.home() / ".local/bin")],
            text=True,
        )
        if inst.returncode != 0:
            log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, error="ci-install-tool blood failed")
            return inst.returncode

    blood_bin = os.environ.get("BLOOD_BIN") or ""
    if not blood_bin:
        cand = Path.home() / ".local/bin/blood"
        blood_bin = str(cand) if cand.is_file() and os.access(cand, os.X_OK) else (shutil.which("blood") or "")
    if not blood_bin or not os.access(blood_bin, os.X_OK):
        removed = reconcile_installed(installed_path, out_bin, out_native, expected) if not pkgs else []
        msg = "blood executable not found"
        print(f"[blood] ERROR: {msg}", file=sys.stderr)
        log_jsonl("install.jsonl", "blood_apply", "failed", start_ms, removed=removed, error=msg)
        return 1

    ver = blood_version(blood_bin)
    if not pkgs:
        removed = reconcile_installed(installed_path, out_bin, out_native, expected)
        log_jsonl("install.jsonl", "blood_apply", "ok", start_ms, blood_version=ver, built=[], removed=removed)
        print(f"[blood] ok: built=[] removed={removed} ({ver})")
        return 0

    db_root = cache_dir() / "dotfiles-blood-db"
    db_root.mkdir(parents=True, exist_ok=True)
    out_bin.mkdir(parents=True, exist_ok=True)
    out_native.mkdir(parents=True, exist_ok=True)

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
            _install_binary(
                installed,
                installed_path,
                name,
                out_tmp,
                digest,
                expected[name],
                name in wrapped_names,
                out_bin,
                out_native,
                {"blood_version": ver, "source": "local"},
            )

    removed = reconcile_installed(installed_path, out_bin, out_native, expected)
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


def verify_linux_elf_compat(binary: Path) -> tuple[bool, str]:
    readelf = os.environ.get("BLOOD_READELF") or shutil.which("readelf")
    if not readelf:
        return False, "readelf not found"
    dyn = subprocess.run([readelf, "-dW", str(binary)], capture_output=True, text=True, timeout=30)
    if dyn.returncode != 0:
        return False, f"readelf -dW failed: {dyn.stderr.strip()}"
    if "RELR" in dyn.stdout:
        return False, f"ELF contains DT_RELR/RELR entries ({binary.name})"
    ver = subprocess.run([readelf, "-VW", str(binary)], capture_output=True, text=True, timeout=30)
    if ver.returncode != 0:
        return False, f"readelf -VW failed: {ver.stderr.strip()}"
    if "GLIBC_ABI_DT_RELR" in ver.stdout:
        return False, f"ELF requires GLIBC_ABI_DT_RELR ({binary.name})"
    versions = [(int(m.group(1)), int(m.group(2))) for m in GLIBC_VER_RE.finditer(ver.stdout)]
    too_new = sorted({v for v in versions if v > MAX_LINUX_GLIBC})
    if too_new:
        rendered = ", ".join(f"GLIBC_{a}.{b}" for a, b in too_new)
        return False, f"ELF requires glibc above {MAX_LINUX_GLIBC[0]}.{MAX_LINUX_GLIBC[1]}: {rendered}"
    return True, "ok"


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


def cmd_package(out_dir: Path, tag: str, source_dir: Path = REPO) -> int:
    if not re.fullmatch(r"blood-bins-[0-9a-f]{12}", tag):
        print(f"[blood] ERROR: tag must match blood-bins-<commit12> (got {tag!r})", file=sys.stderr)
        return 1
    if (source_dir / ".git").exists():
        head = subprocess.run(["git", "-C", str(source_dir), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True)
        if head.returncode == 0 and head.stdout.strip():
            want_tag = f"blood-bins-{head.stdout.strip()}"
            if tag != want_tag:
                print(f"[blood] ERROR: tag {tag!r} does not match checkout HEAD {want_tag!r}", file=sys.stderr)
                return 1
    plat = host_platform()
    if not plat:
        print(f"[blood] ERROR: unsupported platform {platform.system()}/{platform.machine()}", file=sys.stderr)
        return 1
    pins_path = Path(os.environ.get("CI_TOOL_PINS") or source_dir / "scripts/ci-tool-pins.txt")
    try:
        blood_bin = ensure_cached_blood(pins_path)
    except RuntimeError as err:
        print(f"[blood] ERROR: {err}", file=sys.stderr)
        return 1
    cc_ok, _, cc_detail = check_clang()
    if not cc_ok:
        print(f"[blood] ERROR: {cc_detail}", file=sys.stderr)
        return 1

    pkgs = [p for p in find_packages(source_dir) if has_entry(p)]
    expected = expected_source_hashes(source_dir, pkgs)
    out_dir.mkdir(parents=True, exist_ok=True)
    pin_rows: list[str] = []

    with tempfile.TemporaryDirectory(prefix="blood-pkg-") as scratch:
        scratch_dir = Path(scratch)
        build_env = dict(os.environ)
        if platform.system() == "Linux":
            cc_real = os.environ.get("BLOOD_CC") or shutil.which("clang")
            if not cc_real:
                print("[blood] ERROR: clang not found for BLOOD_CC wrapper", file=sys.stderr)
                return 1
            cc_wrap = scratch_dir / "clang-norelr.sh"
            quoted_cc = shlex.quote(cc_real)
            cc_wrap.write_text(
                "#!/bin/sh\n"
                'for a in "$@"; do\n'
                '  case "$a" in\n'
                f'    -c|-S|-E|--version|-v) exec {quoted_cc} "$@" ;;\n'
                "  esac\n"
                "done\n"
                f'exec {quoted_cc} "$@" -Wl,-z,nopack-relative-relocs\n',
                encoding="utf-8",
            )
            cc_wrap.chmod(0o755)
            build_env["BLOOD_CC"] = str(cc_wrap)
        for idx, pkg in enumerate(pkgs):
            name = pkg.name
            src12 = expected[name][:12]
            db = scratch_dir / f"db-{idx}"
            db.mkdir()
            if not fetch_locked_deps(blood_bin, pkg):
                print(f"[blood] ERROR: blood pkg fetch failed for {name}", file=sys.stderr)
                return 1
            out_exe = scratch_dir / name
            r = subprocess.run(
                [blood_bin, "--db", str(db), "build", "--release", "-o", str(out_exe)],
                cwd=pkg,
                env=build_env,
            )
            if r.returncode != 0:
                print(f"[blood] ERROR: blood build failed for {name}", file=sys.stderr)
                return 1
            out_exe.chmod(0o755)

            ok_help, help_detail = _verify_help(out_exe)
            if not ok_help:
                print(f"[blood] ERROR: {name} {help_detail}", file=sys.stderr)
                return 1

            if platform.system() == "Linux":
                ok_elf, elf_detail = verify_linux_elf_compat(out_exe)
                if not ok_elf:
                    print(f"[blood] ERROR: {elf_detail}", file=sys.stderr)
                    return 1

            tar_name = f"{name}-{src12}-{plat}.tar.gz"
            tar_path = out_dir / tar_name
            member = name
            extra = {}
            if name == "repo-facts":
                # Installed commands already have these helpers. A standalone download needs them too.
                member = "libexec/repo-facts"
                extra[name] = source_dir / "scripts/blood-release/repo-facts"
                extra["libexec/designing-the-smallest-version/scripts/repo_facts.py"] = source_dir / "scripts/blood-release/repo_facts.py"
                skills = source_dir / "dot_local/share/agent-harness/canonical/skills"
                for script in ("deriving-readable-docs/scripts/surfaces.py",
                               "designing-the-smallest-version/scripts/rust_imports.py",
                               "designing-the-smallest-version/scripts/repo_facts_io.py"):
                    extra[f"libexec/{script}"] = skills / script
            _write_deterministic_tar_gz(tar_path, member, out_exe, extra)
            digest = sha256_file(tar_path)
            pin_rows.append(f"{name} {tag} {plat} cartwmic/dotfiles {tar_name} {digest} {member}")
            print(f"[blood] packaged {tar_name} ({digest[:12]})")

    pins_out = out_dir / f"pins-{plat}.txt"
    pins_out.write_text("\n".join(pin_rows) + ("\n" if pin_rows else ""), encoding="utf-8")
    return 0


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
    if argv == ["work-tools"] or argv[:1] == ["apply"]:
        retry = state_dir() / "retry"
        if retry.is_file():
            retry.replace(state_dir() / "last-attempt")
        if (state_dir() / "retry-selector").is_file():
            started = int(time.time() * 1000)
            try:
                selector_archive()
            except ValueError as error:
                log_jsonl("install.jsonl", "blood_selector", "fallback", started, package="test-changed", error=str(error))
                print(f"[blood] WARN: fallback: test-changed ({error})", file=sys.stderr)
            except OSError as error:
                log_jsonl("install.jsonl", "blood_selector", "failed", started, package="test-changed", error=str(error))
                print(f"[blood] STOP: {error}. Report this failure. Do not bypass protection.", file=sys.stderr)
                return 1
            else:
                log_jsonl("install.jsonl", "blood_selector", "cached", started, package="test-changed")
    if argv == ["work-tools"]:
        start = int(time.time() * 1000)
        packages, wrapped = install_packages(REPO, work_tools=True)
        out = Path.home() / ".local/share/blood/bin"
        return _apply_prebuilt(REPO, packages, expected_source_hashes(REPO, packages), wrapped,
                               out, out / ".native", state_dir() / "installed.json", start,
                               "work downloads only", work_tools=True)
    if argv == ["stamps"]:
        for name, stamp in expected_source_hashes(REPO).items():
            print(stamp, name)
        return 0
    if not argv or argv[0] not in ("apply", "build", "check", "package"):
        print("usage: blood.py apply [SOURCE_DIR] | build [SOURCE_DIR] | work-tools | check | stamps | package OUT_DIR TAG [SOURCE_DIR]", file=sys.stderr)
        return 2
    if argv[0] == "check":
        return cmd_check()
    if argv[0] == "package":
        if len(argv) < 3:
            print("usage: blood.py package OUT_DIR TAG [SOURCE_DIR]", file=sys.stderr)
            return 2
        src = Path(argv[3]).resolve() if len(argv) > 3 else REPO
        return cmd_package(Path(argv[1]).resolve(), argv[2], src)
    source_dir = Path(argv[1]).resolve() if len(argv) > 1 else REPO
    return cmd_apply(source_dir, install_tool=(argv[0] == "apply"))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
