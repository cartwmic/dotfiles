#!/bin/sh
# Build every Blood package under <source>/blood/* outside the checkout and install binaries atomically into ~/.local/share/blood/bin.
# Usage: scripts/blood-build.sh [--require-clang] [SOURCE_DIR]
# On personal machines (run_onchange_after_68_blood.sh): missing or old clang (<16) logs a warning and exits 0 so chezmoi apply never breaks.
# With --require-clang: missing or old clang fails closed (exit 1).
# Records installed binary SHA-256s in $XDG_STATE_HOME/blood/installed.json so reverting a package removes its binary cleanly without clobbering foreign files.
# Appends one structured JSONL line per run to $XDG_STATE_HOME/blood/install.jsonl.
set -eu

require_clang=0
while [ $# -gt 0 ]; do
  case "$1" in
    --require-clang) require_clang=1; shift ;;
    --) shift; break ;;
    -*) echo "[blood-build] ERROR: unknown option: $1" >&2; exit 2 ;;
    *) break ;;
  esac
done

script_dir=$(CDPATH='' cd -- "$(dirname "$0")" && pwd)
source_dir=${1:-$(CDPATH='' cd -- "$script_dir/.." && pwd)}
blood_root="$source_dir/blood"
out_bin="${BLOOD_INSTALL_BIN:-$HOME/.local/share/blood/bin}"
cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/dotfiles-blood-db"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/blood"
installed_file="$state_dir/installed.json"
log_file="$state_dir/install.jsonl"
blood_bin="${BLOOD_BIN:-}"

start_ms=$(python3 -c 'import time; print(int(time.time() * 1000))')
run_id=$(python3 -c 'import uuid; print(uuid.uuid4())')

log_record() {
  _outcome=$1 _ver=$2 _built=$3 _removed=$4 _err=$5
  python3 - "$log_file" "$run_id" "$_outcome" "$_ver" "$_built" "$_removed" "$_err" "$start_ms" <<'PY' 2>/dev/null || true
import datetime, json, os, sys, time
log_file, run_id, outcome, ver, built, removed, err, start_ms = sys.argv[1:9]
os.makedirs(os.path.dirname(log_file), exist_ok=True)
row = {
    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "id": run_id,
    "action": "blood_build",
    "outcome": outcome,
    "blood_version": ver,
    "built": [x for x in built.split() if x],
    "removed": [x for x in removed.split() if x],
    "duration_ms": max(0, int(time.time() * 1000) - int(start_ms)),
}
if err:
    row["error"] = err
with open(log_file, "a", encoding="utf-8") as f:
    f.write(json.dumps(row, sort_keys=True) + "\n")
PY
}

clang_install_hint() {
  case "$(uname -s)" in
    Darwin) echo "xcode-select --install" ;;
    Linux)
      if command -v pacman >/dev/null 2>&1; then
        echo "sudo pacman -S --needed clang"
      elif command -v apt-get >/dev/null 2>&1; then
        echo "sudo apt-get update && sudo apt-get install -y clang"
      else
        echo "install clang 16 or newer with your package manager"
      fi
      ;;
    *) echo "install clang 16 or newer" ;;
  esac
}

clang_major() {
  _cc=$1
  "$_cc" --version 2>/dev/null | awk '
    /clang version [0-9]+/ {
      for (i = 1; i <= NF; i++) {
        if ($i == "version" && (i + 1) <= NF) {
          split($(i + 1), a, ".")
          print a[1]
          exit
        }
      }
    }'
}

if [ -z "$blood_bin" ]; then
  if [ -x "$HOME/.local/bin/blood" ]; then
    blood_bin="$HOME/.local/bin/blood"
  elif command -v blood >/dev/null 2>&1; then
    blood_bin=$(command -v blood)
  fi
fi

if [ -z "$blood_bin" ] || [ ! -x "$blood_bin" ]; then
  msg="blood executable not found (expected $HOME/.local/bin/blood or blood on PATH)"
  echo "[blood-build] ERROR: $msg" >&2
  log_record "failed" "" "" "" "$msg"
  exit 1
fi

blood_ver=$("$blood_bin" --version 2>/dev/null | head -n 1 || true)

# Collect packages under blood/*/ containing package.blood.
pkgs=""
if [ -d "$blood_root" ]; then
  for dir in "$blood_root"/*; do
    [ -d "$dir" ] || continue
    [ -f "$dir/package.blood" ] || continue
    name=$(basename "$dir")
    case "$name" in
      .*|*[!A-Za-z0-9._-]*) continue ;;
    esac
    pkgs="$pkgs $name"
  done
fi

# Check clang >= 16 (BLOOD_CC if set, else clang on PATH).
cc="${BLOOD_CC:-clang}"
cc_ok=0
cc_msg=""
if command -v "$cc" >/dev/null 2>&1 || [ -x "$cc" ]; then
  major=$(clang_major "$cc" || true)
  case "$major" in
    ''|*[!0-9]*) cc_msg="could not parse clang major version from $cc" ;;
    *)
      if [ "$major" -ge 16 ]; then
        cc_ok=1
      else
        cc_msg="$cc is major version $major (Blood needs clang 16+)"
      fi
      ;;
  esac
else
  cc_msg="$cc not found (Blood needs clang 16+)"
fi

if [ "$cc_ok" -ne 1 ]; then
  hint=$(clang_install_hint)
  if [ "$require_clang" -eq 1 ]; then
    echo "[blood-build] ERROR: $cc_msg; install with: $hint" >&2
    log_record "failed" "$blood_ver" "" "" "$cc_msg"
    exit 1
  fi
  echo "[blood-build] WARN: $cc_msg; skipping Blood builds (install with: $hint)" >&2
  log_record "skipped-no-clang" "$blood_ver" "" "" "$cc_msg"
  exit 0
fi

mkdir -p "$state_dir" "$cache_dir"
if [ -n "$pkgs" ]; then
  mkdir -p "$out_bin"
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/blood-build.XXXXXX")
trap 'rm -rf "$scratch"' EXIT

built=""
built_meta="$scratch/built.tsv"
: > "$built_meta"

for name in $pkgs; do
  pkg_dir="$blood_root/$name"
  pkg_db="$cache_dir/$name"
  mkdir -p "$pkg_db"
  tmp_out="$out_bin/.$name.tmp.$$"
  rm -f "$tmp_out"
  if ! (cd "$pkg_dir" && "$blood_bin" --db "$pkg_db" build --release -o "$tmp_out"); then
    rm -f "$tmp_out"
    msg="blood build failed for $name"
    echo "[blood-build] ERROR: $msg" >&2
    log_record "failed" "$blood_ver" "$built" "" "$msg"
    exit 1
  fi
  chmod 755 "$tmp_out"
  if command -v sha256sum >/dev/null 2>&1; then
    bin_sha=$(sha256sum "$tmp_out" | cut -d' ' -f1)
  else
    bin_sha=$(shasum -a 256 "$tmp_out" | cut -d' ' -f1)
  fi
  mv -f "$tmp_out" "$out_bin/$name"
  printf '%s\t%s\n' "$name" "$bin_sha" >> "$built_meta"
  built="$built $name"
done

# Reconcile installed.json: remove binaries for packages removed from blood/ only when their sha256 still matches.
removed=$(python3 - "$installed_file" "$built_meta" "$out_bin" "$blood_ver" <<'PY'
import hashlib, json, os, sys
from pathlib import Path

installed_path, built_tsv, out_bin, blood_ver = sys.argv[1:5]
prev = {}
if os.path.isfile(installed_path):
    try:
        data = json.loads(Path(installed_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            prev = data
    except (OSError, ValueError):
        prev = {}

current = {}
for line in Path(built_tsv).read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    name, sha = line.split("\t", 1)
    current[name] = {"bin_sha256": sha, "blood_version": blood_ver}

removed = []
for name, meta in sorted(prev.items()):
    if name in current:
        continue
    target = Path(out_bin) / name
    want = meta.get("bin_sha256") if isinstance(meta, dict) else None
    if not target.is_file() or target.is_symlink():
        continue
    got = hashlib.sha256(target.read_bytes()).hexdigest()
    if want and got == want:
        target.unlink()
        removed.append(name)
    else:
        print(f"[blood-build] WARN: leaving {target} untouched (checksum differs from installed.json)", file=sys.stderr)

tmp = Path(installed_path + f".tmp.{os.getpid()}")
tmp.parent.mkdir(parents=True, exist_ok=True)
tmp.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")
os.replace(tmp, installed_path)
print(" ".join(removed))
PY
)

log_record "ok" "$blood_ver" "$built" "$removed" ""
echo "[blood-build] ok: built=[${built# }] removed=[$removed] ($blood_ver)"
