#!/bin/sh

set -eu

SCRIPT_NAME="apply_harness_config"
CANONICAL_ROOT="${AGENT_HARNESS_CANONICAL_ROOT:-$HOME/.local/share/agent-harness/canonical}"
SKILLS_ROOT="$CANONICAL_ROOT/skills"
MCP_FILE="$CANONICAL_ROOT/mcp/servers.json"
GENERATED_ROOT="${AGENT_HARNESS_GENERATED_ROOT:-$HOME/.local/share/agent-harness/generated}"
ADAPTERS_ROOT="${AGENT_HARNESS_ADAPTERS_ROOT:-$HOME/.local/share/agent-harness/adapters}"
EXTERNAL_ROOT="${AGENT_HARNESS_EXTERNAL_ROOT:-$HOME/.local/share/agent-harness/external-skills}"

log() {
  echo "[$SCRIPT_NAME] $1"
}

log_error() {
  echo "[$SCRIPT_NAME] ERROR: $1" >&2
}

require_file() {
  if [ ! -f "$1" ]; then
    log_error "Required file not found: $1"
    exit 1
  fi
}

require_dir() {
  if [ ! -d "$1" ]; then
    log_error "Required directory not found: $1"
    exit 1
  fi
}

ensure_parent() {
  mkdir -p "$(dirname "$1")"
}

# The one owner-only writer. Every generated file that can hold a resolved value goes through it, and so do the Pi and Cursor
# MCP files: a new file is created with the given mode (0600, or 0700 for the executable Claude script), and an existing
# one is narrowed to it. Use it as: python_private FILE... <<'PY' ... PY, the Python on stdin; sys.argv[1:] are the arguments.
# fetch_header is here because the Claude and Codex writers share it.
WRITE_PRIVATE_PY='import os, shlex, sys
def fetch_header(server):
    # The command that prints a server header kept in 1Password (its headerRefs) as a JSON object, or None. One header per server.
    if not server.get("headerRefs"):
        return None
    [(header, ref)] = server["headerRefs"].items()
    return shlex.join([os.path.expanduser("~/.local/user_scripts/mcp_key_header.sh"), header, ref])

def write_private(path, text, mode=0o600):
    # The file can hold a resolved value such as an API key, so only its owner may read it.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)
'
python_private() {
  python3 -c "$WRITE_PRIVATE_PY
exec(sys.stdin.read())" "$@"
}

resolve_secret() {
  secret_ref="$1"

  if ! command -v op >/dev/null 2>&1; then
    return 1
  fi

  # Prefer a 1Password service-account token so `op` runs fully
  # non-interactive (no biometric / desktop-app prompt). Token is loaded
  # from $OP_SERVICE_ACCOUNT_TOKEN if already exported, otherwise from a
  # local file (default: ~/.config/agent-harness/op-service-token).
  # Override the path with $AGENT_HARNESS_OP_TOKEN_FILE.
  if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
    token_file="${AGENT_HARNESS_OP_TOKEN_FILE:-$HOME/.config/agent-harness/op-service-token}"
    if [ -r "$token_file" ]; then
      OP_SERVICE_ACCOUNT_TOKEN=$(cat "$token_file")
      export OP_SERVICE_ACCOUNT_TOKEN
    fi
  fi

  # Without a token `op` would fall back to the desktop app: refuse, and never call it (playbook 78819cbd). The caller
  # logs the secret as unavailable, as it does for any failed read.
  if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
    log_error "1Password service account token not set; refusing to use the desktop app (playbook 78819cbd)"
    return 1
  fi

  op read "$secret_ref" --no-newline 2>/dev/null
}

# The Python behind render_harness_mcp_json, one program with two phases so a render starts as few interpreters as it can.
# argv: MCP_FILE SECRETS_FILE OUT_FILE PHASE INLINE (SECRETS_FILE is "" when the harness has no secrets file; INLINE is 1 or 0).
#   first:  write the canonical servers to OUT_FILE; with a secrets file, print its (placeholder, op reference) pairs for the shell
#           to resolve; without one there is nothing to resolve first, so the inline pass follows in the same process.
#   inline: the inline pass alone, after the shell exported the resolved secrets (it reads OUT_FILE back, as it always did).
# A secret whose adapter entry says "fetch": "on-connect" is never read here. A header that is exactly its placeholder moves from the
# "headers" of the server to "headerRefs" ({header: op reference}), and each writer below turns that into its own program way to fetch it.
# Anywhere else such a placeholder stays unresolved, so the inline pass leaves that server out.
RENDER_MCP_PY='import json
import os
import pathlib
import re
import sys

mcp_file, secrets_arg, out_file, phase, inline = sys.argv[1:6]

def inline_pass():
    # Substitute ${VAR} references anywhere in the resolved JSON with values that op resolution just exported. Harnesses
    # therefore do not depend on env vars being set at session start. If a managed substitution remains unresolved, omit
    # only the affected server.
    out = pathlib.Path(out_file)
    data = json.loads(out.read_text())
    managed = set()
    if secrets_arg:
        secrets = json.loads(pathlib.Path(secrets_arg).read_text())
        managed = set(secrets.get("substitutions", {}))
    env_re = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")

    def substitute(obj):
        if isinstance(obj, str):
            def replace(m):
                val = os.environ.get(m.group(1))
                return val if val is not None else m.group(0)
            return env_re.sub(replace, obj)
        if isinstance(obj, dict):
            return {k: substitute(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [substitute(v) for v in obj]
        return obj

    def has_unresolved_managed_placeholder(obj):
        if isinstance(obj, str):
            return any(match.group(1) in managed for match in env_re.finditer(obj))
        if isinstance(obj, dict):
            return any(has_unresolved_managed_placeholder(v) for v in obj.values())
        if isinstance(obj, list):
            return any(has_unresolved_managed_placeholder(v) for v in obj)
        return False

    resolved = substitute(data)
    servers = resolved.get("mcpServers", {})
    for name in list(servers):
        if has_unresolved_managed_placeholder(servers[name]):
            print(f"[apply_harness_config] Skipping {name}: required substitution unavailable")
            del servers[name]

    write_private(out, json.dumps(resolved, indent=2) + "\n")

if phase == "inline":
    inline_pass()
else:
    canonical = json.loads(pathlib.Path(mcp_file).read_text())
    refs = {}  # placeholder -> op reference
    on_connect = {}  # "${placeholder}" -> op reference, for the ones the program fetches itself
    if secrets_arg:
        data = json.loads(pathlib.Path(secrets_arg).read_text())
        for placeholder, mapping in data.get("substitutions", {}).items():
            op_ref = mapping.get("op") if isinstance(mapping, dict) else None
            if op_ref and mapping.get("fetch") == "on-connect":
                on_connect["${" + placeholder + "}"] = op_ref
            elif op_ref:
                refs[placeholder] = op_ref
    for server in canonical.get("mcpServers", {}).values():
        headers = server.get("headers") or {}
        moved = {name: on_connect[value] for name, value in headers.items() if value in on_connect}
        if moved:
            server["headerRefs"] = moved
            server["headers"] = {name: value for name, value in headers.items() if name not in moved}
    write_private(pathlib.Path(out_file), json.dumps(canonical, indent=2) + "\n")
    if secrets_arg:
        for placeholder, op_ref in refs.items():
            print(f"{placeholder}\t{op_ref}")
    elif inline == "1":
        inline_pass()
'

render_harness_mcp_json() {
  harness="$1"
  out_file="$2"
  secrets_file="$ADAPTERS_ROOT/$harness/mcp-secrets.json"

  require_file "$MCP_FILE"
  ensure_parent "$out_file"

  if [ ! -f "$secrets_file" ]; then
    secrets_file=""
  fi

  inline_secrets=0
  if [ "${AGENT_HARNESS_INLINE_SECRETS:-1}" = "1" ]; then
    inline_secrets=1
  fi

  if [ -n "$secrets_file" ]; then
    # The (placeholder, op_ref) pairs come back in a variable so the while loop below runs in the *current* shell (a
    # `py | while` pipeline runs the loop in a subshell, which would discard `export` calls before the inline pass could see them).
    secrets_pairs=$(printf '%s\n' "$RENDER_MCP_PY" | python_private "$MCP_FILE" "$secrets_file" "$out_file" first "$inline_secrets")
    while IFS='	' read -r placeholder secret_ref; do
      [ -z "$placeholder" ] && continue
      if value=$(resolve_secret "$secret_ref"); then
        export "$placeholder=$value"
      else
        log "1Password secret unavailable for $placeholder from $secret_ref"
      fi
    done <<HEREDOC_END
$secrets_pairs
HEREDOC_END
    if [ "$inline_secrets" = "1" ]; then
      printf '%s\n' "$RENDER_MCP_PY" | python_private "$MCP_FILE" "$secrets_file" "$out_file" inline "$inline_secrets"
    fi
  else
    printf '%s\n' "$RENDER_MCP_PY" | python_private "$MCP_FILE" "" "$out_file" first "$inline_secrets"
  fi
}

# Link skills from a single source directory into dest_root.
# Replaces an existing symlink if it points into the same source tree. Canonical skills (linked
# first) also replace a link into the external skills root, so they win a name collision on an
# install that linked the external copy before the canonical one existed. Links to any other
# source and real directories are left alone.
_link_skills_from() {
  source_root="$1"
  dest_root="$2"

  [ -d "$source_root" ] || return 0

  # A symlink to a skill directory counts too (dotfiles links coordinator/model-fit into the checkout).
  find "$source_root" -mindepth 1 -maxdepth 1 \( -type d -o -type l \) | while IFS= read -r skill_dir; do
    if [ ! -f "$skill_dir/SKILL.md" ]; then
      continue
    fi

    skill_name=${skill_dir##*/}  # find prints no trailing slash: the same name basename gives, without a process per skill
    dest_path="$dest_root/$skill_name"

    if [ -L "$dest_path" ]; then
      current_target=$(readlink "$dest_path")
      if [ "$current_target" = "$skill_dir" ]; then
        continue
      fi
      # Only replace if existing link points into the same source tree
      case "$current_target" in
        "$source_root"/*)
          rm -f "$dest_path"
          ;;
        "$EXTERNAL_ROOT"/*)
          if [ "$source_root" != "$SKILLS_ROOT" ]; then
            log "Skill $skill_name already linked from another source, skipping"
            continue
          fi
          rm -f "$dest_path"
          log "Skill $skill_name: canonical replaces the external link $current_target"
          ;;
        *)
          log "Skill $skill_name already linked from another source, skipping"
          continue
          ;;
      esac
    elif [ -e "$dest_path" ]; then
      log "Skipping existing non-symlink skill path: $dest_path"
      continue
    fi

    ln -s "$skill_dir" "$dest_path"
    log "Linked skill: $dest_path -> $skill_dir"
  done
}

link_skill_dirs() {
  dest_root="$1"

  require_dir "$SKILLS_ROOT"
  mkdir -p "$dest_root"

  # Clean stale symlinks pointing into canonical or external skill roots
  find "$dest_root" -mindepth 1 -maxdepth 1 -type l | while IFS= read -r existing_link; do
    link_target=$(readlink "$existing_link")
    case "$link_target" in
      "$SKILLS_ROOT"/*|"$EXTERNAL_ROOT"/*)
        if [ ! -d "$link_target" ]; then
          rm -f "$existing_link"
          log "Removed stale skill link: $existing_link"
        fi
        ;;
    esac
  done

  # Link canonical skills first (they take precedence)
  _link_skills_from "$SKILLS_ROOT" "$dest_root"

  # Link external skills from each cloned repo: <repo>/<skill> (archive externals
  # that extract only skill dirs) and <repo>/skills/<skill> (a whole cloned repo).
  if [ -d "$EXTERNAL_ROOT" ]; then
    find "$EXTERNAL_ROOT" -mindepth 1 -maxdepth 1 -type d | while IFS= read -r repo_dir; do
      _link_skills_from "$repo_dir" "$dest_root"
      _link_skills_from "$repo_dir/skills" "$dest_root"
    done
  fi
}

render_claude_mcp_commands() {
  mcp_json="$1"
  out_file="$2"

  require_file "$mcp_json"
  ensure_parent "$out_file"

  python_private "$mcp_json" "$out_file" <<'PY'
import json
import pathlib
import re
import shlex
import sys

mcp_file = pathlib.Path(sys.argv[1])
out_file = pathlib.Path(sys.argv[2])
data = json.loads(mcp_file.read_text())
servers = data.get("mcpServers", {})

env_ref_re = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
# Compared only when a server here has a helper, so the script of a profile without one keeps its bytes.
compare_helper = ", 'headersHelper': e.get('headersHelper')" if any(cfg.get("headerRefs") for cfg in servers.values()) else ""

lines = [
    "#!/bin/sh",
    "set -eu",
    "",
    "log() {",
    "  echo \"[apply_harness_config:claude:mcp] $1\"",
    "}",
    "",
    "if ! command -v \"${CLAUDE_BIN:-claude}\" >/dev/null 2>&1; then",
    "  log \"claude CLI not found; generated commands only\"",
    "  exit 0",
    "fi",
    "",
    "# Claude's registration command skips a name that exists, so a changed canonical entry never reached Claude. Compare the stored user-scope",
    "# entry with the canonical one: missing -> add; same -> leave it alone (a server's stored sign-in survives); different -> remove, then add.",
    "stored_state() {",
    "  python3 - \"$1\" \"$2\" <<'EOF'",
    "import json, os, sys",
    "name, desired = sys.argv[1], json.loads(sys.argv[2])",
    "path = os.path.join(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~'), '.claude.json')",
    "try:",
    "    stored = json.load(open(path)).get('mcpServers', {}).get(name)",
    "except (OSError, ValueError):",
    "    stored = None",
    "def norm(e):",
    "    return {'type': e.get('type', 'stdio'), 'command': e.get('command'), 'url': e.get('url'), 'args': e.get('args') or [],",
    "            'env': e.get('env') or {}, 'headers': e.get('headers') or {}" + compare_helper + "}",
    "sys.exit(10 if stored is None else (0 if norm(stored) == norm(desired) else 11))",
    "EOF",
    "}",
    "",
    "sync_server() {",
    "  name=$1; desired=$2; shift 2",
    "  state=0",
    "  stored_state \"$name\" \"$desired\" || state=$?",
    "  case $state in",
    "    0) log \"$name: unchanged\" ;;",
    "    11)",
    "      log \"$name: changed in canonical, replacing\"",
    "      \"${CLAUDE_BIN:-claude}\" mcp remove -s user \"$name\" >/dev/null 2>&1 || true",
    "      \"$@\" || true ;;",
    "    *) \"$@\" || true ;;",
    "  esac",
    "}",
    "",
]

for name, cfg in servers.items():
    if "command" in cfg:
        args = " ".join([json.dumps(a) for a in cfg.get("args", [])])
        cmd = json.dumps(cfg["command"])
        # The server's own environment is stored with -e after the name (a prefix `env K=V claude ...` would only
        # reach the registering process).
        env_opts = "".join(f" -e {json.dumps(key + '=' + str(value))}" for key, value in cfg.get("env", {}).items())
        desired = {"type": "stdio", "command": cfg["command"], "args": cfg.get("args", []), "env": cfg.get("env", {})}
        lines.append(
            f"sync_server {json.dumps(name)} {shlex.quote(json.dumps(desired))} \"${{CLAUDE_BIN:-claude}}\" mcp add -s user {json.dumps(name)}{env_opts} -- {cmd}"
            + (f" {args}" if args else "")
        )
    elif cfg.get("headerRefs"):
        # `mcp add` has no option for a headersHelper, so this entry goes in as JSON.
        desired = {"type": "http", "url": cfg["url"], "headers": cfg.get("headers") or {}, "headersHelper": fetch_header(cfg)}
        entry = shlex.quote(json.dumps(desired))
        lines.append(f"sync_server {json.dumps(name)} {entry} \"${{CLAUDE_BIN:-claude}}\" mcp add-json -s user {json.dumps(name)} {entry}")
    elif cfg.get("type") == "http" or "url" in cfg:
        parts = [f"\"${{CLAUDE_BIN:-claude}}\" mcp add -s user --transport http {json.dumps(name)} {json.dumps(cfg['url'])}"]
        required_env_names = []
        for header_name, header_value in cfg.get("headers", {}).items():
            if isinstance(header_value, str):
                # Track every ${VAR} reference inside the header value so the
                # generated script can guard the registration on those vars
                # being set (e.g. "Bearer ${MCP_MEMORY_API_KEY}" depends on
                # MCP_MEMORY_API_KEY being exported by the apply step).
                refs = env_ref_re.findall(header_value)
                if refs:
                    required_env_names.extend(refs)
            # Single-quoted: a `${VAR:-}` left in a header is Claude Code's own run-time expansion, so the shell must not expand it.
            parts.append(f"--header {shlex.quote(f'{header_name}: {header_value}')}")
        desired = {"type": "http", "url": cfg["url"], "headers": {k: v for k, v in cfg.get("headers", {}).items() if isinstance(v, str)}}
        command = f"sync_server {json.dumps(name)} {shlex.quote(json.dumps(desired))} " + " ".join(parts)
        if required_env_names:
            condition = " || ".join([f"[ -z \"${{{env_name}:-}}\" ]" for env_name in required_env_names])
            missing_names = ", ".join(required_env_names)
            lines.append(
                f"if {condition}; then log {json.dumps(f'Skipping {name}: missing required env one of [{missing_names}]')}; "
                f"else {command}; fi"
            )
        else:
            lines.append(command)
    else:
        lines.append(f"log {json.dumps(f'Skipping unsupported MCP server shape for {name}')}")

# Servers dropped from canonical: Claude keeps a stored entry until it is removed, so remove it here (a no-op once it is gone).
# browser-harness is retired on both profiles (Browse replaced it: ask 1192 on personal, ask 1215 on the work Mac); the check below skips a name canonical has.
RETIRED = ("playwright", "browser-harness")  # playwright: the Playwright MCP server, retired (Michael, ask #1040)
for name in RETIRED:
    if name not in servers:
        lines.append(f"if \"${{CLAUDE_BIN:-claude}}\" mcp remove -s user {json.dumps(name)} >/dev/null 2>&1; then log {json.dumps(name + ': retired, removed')}; fi")

write_private(out_file, "\n".join(lines) + "\n", 0o700)
PY
}

apply_claude() {
  log "Applying Claude adapters"
  link_skill_dirs "$HOME/.claude/skills"

  resolved_mcp="$GENERATED_ROOT/claude/mcp-resolved.json"
  claude_script="$GENERATED_ROOT/claude/setup-mcp.sh"
  render_harness_mcp_json "claude" "$resolved_mcp"
  wrap_lazy_servers claude "$resolved_mcp"
  render_claude_mcp_commands "$resolved_mcp" "$claude_script"
  log "Generated Claude MCP script: $claude_script"

  if [ "${AGENT_HARNESS_APPLY_CLAUDE_MCP:-1}" = "1" ]; then
    "$claude_script"
  fi
}

render_codex_mcp_block() {
  mcp_json="$1"
  out_file="$2"

  require_file "$mcp_json"
  ensure_parent "$out_file"

  python_private "$mcp_json" "$out_file" <<'PY'
import json
import pathlib
import sys

mcp_file = pathlib.Path(sys.argv[1])
out_file = pathlib.Path(sys.argv[2])
data = json.loads(mcp_file.read_text())
servers = data.get("mcpServers", {})

import re
def run_time_env(value):
    """The variable name when a header value is exactly ${NAME:-}, else None."""
    m = re.fullmatch(r"\$\{([A-Z_][A-Z0-9_]*):-\}", value) if isinstance(value, str) else None
    return m.group(1) if m else None

lines = ["# BEGIN CHEZMOI AGENT HARNESS MCP"]
# Names of the servers rendered below. The next merge treats these as the harness's own
# (replaced, or dropped once no longer rendered); any other table in the block is foreign.
lines.append("# harness-servers: " + ",".join(
    n for n, c in servers.items() if "command" in c or c.get("type") == "http" or "url" in c
))
for name, cfg in servers.items():
    if "command" in cfg:
        lines.append(f"[mcp_servers.{name}]")
        lines.append(f"command = {json.dumps(cfg['command'])}")
        if cfg.get("args"):
            args = ", ".join(json.dumps(arg) for arg in cfg["args"])
            lines.append(f"args = [{args}]")
        if cfg.get("env"):
            lines.append("env = { " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in cfg["env"].items()) + " }")
        lines.append("")
    elif cfg.get("type") == "http" or "url" in cfg:
        lines.append(f"[mcp_servers.{name}]")
        lines.append(f"url = {json.dumps(cfg['url'])}")
        # A header whose value is exactly ${VAR:-} is read from the environment when the session runs: Codex's
        # env_http_headers maps the header to the variable name (and sends nothing when it is unset).
        plain = {k: v for k, v in cfg.get("headers", {}).items() if not run_time_env(v)}
        from_env = {k: run_time_env(v) for k, v in cfg.get("headers", {}).items() if run_time_env(v)}
        if plain:
            lines.append(
                "http_headers = { "
                + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in plain.items())
                + " }"
            )
        if from_env:
            lines.append(
                "env_http_headers = { "
                + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in from_env.items())
                + " }"
            )
        if fetch_header(cfg):
            lines.append(f"http_headers_helper = {json.dumps(fetch_header(cfg))}")
        lines.append("")
    else:
        lines.append(f"# Skipped {name}: unsupported MCP shape")
        lines.append("")

lines.append("# END CHEZMOI AGENT HARNESS MCP")
write_private(out_file, "\n".join(lines) + "\n")
PY
}

# Rewrite the harness block in ~/.codex/config.toml. Anything the Codex app wrote between the
# markers is kept: top-level key lines (e.g. `notify`) go above the first table of the file, other
# tables (e.g. [mcp_servers.node_repl] and its subtables) go after END. The harness's own servers
# are the ones the old block's `# harness-servers:` line names plus the ones rendered now; their
# tables are replaced, or dropped when no longer rendered. An old block with no such line (written
# before it existed) owns only what is rendered now, so older leftovers move out once. The result
# must parse as TOML (checked when tomllib exists, Python 3.11+), or the file is left as it was and
# this exits non-zero. The file holds resolved values such as an API key, so it is written owner-only (0600), as the other
# generated MCP files are. Same code on the personal and work profiles.
merge_codex_config() {
  block_file="$1"
  config_file="$HOME/.codex/config.toml"

  mkdir -p "$HOME/.codex"

  python_private "$block_file" "$config_file" <<'PY'
import pathlib
import re
import sys

try:
    import tomllib
except ImportError:  # Python < 3.11: merge without the parse check
    tomllib = None

block = pathlib.Path(sys.argv[1]).read_text().rstrip() + "\n"
config_path = pathlib.Path(sys.argv[2])
begin = "# BEGIN CHEZMOI AGENT HARNESS MCP"
end = "# END CHEZMOI AGENT HARNESS MCP"
header_re = re.compile(r"^\s*\[")
server_re = re.compile(r"""^\s*\[\[?\s*mcp_servers\s*\.\s*("[^"]*"|'[^']*'|[A-Za-z0-9_-]+)""")
owners_re = re.compile(r"^# harness-servers:(.*)$", re.M)

content = config_path.read_text() if config_path.exists() else ""
block_lines = set(block.splitlines())


def server_name(header):
    m = server_re.match(header)
    return m.group(1).strip("\"'") if m else None


def names(text):
    return {n.strip() for n in owners_re.search(text).group(1).split(",") if n.strip()} if owners_re.search(text) else set()


harness = names(block)  # rendered now


top_keys, foreign_tables = [], []
if begin in content and end in content:
    start = content.index(begin)
    finish = content.index(end, start) + len(end)
    old_text = content[start + len(begin):content.index(end, start)]
    old = old_text.splitlines()
    harness |= names(old_text)
    segments, current = [], None  # table segments: [header, lines]
    for line in old:
        if header_re.match(line):
            current = [line, [line]]
            segments.append(current)
        elif current is None:
            top_keys.append(line)
        else:
            current[1].append(line)
    # Comment lines the harness itself renders (e.g. "# Skipped x") are not foreign.
    drop = lambda ls: [l for l in ls if not (l.strip().startswith("#") and (l in block_lines or l.startswith("# harness-servers:")))]
    for header, lines in segments:
        if server_name(header) not in harness:
            foreign_tables += drop(lines)
    top_keys = drop(top_keys)
    prefix, suffix = content[:start], content[finish:].lstrip("\n")
else:
    prefix, suffix = content, ""

top_text = "\n".join(top_keys).strip("\n")
tables_text = "\n".join(foreign_tables).strip("\n")

prefix = prefix.rstrip()
if top_text:
    lines = prefix.splitlines()
    idx = next((i for i, l in enumerate(lines) if header_re.match(l)), len(lines))
    head = "\n".join(lines[:idx]).rstrip()
    tail = "\n".join(lines[idx:])
    prefix = (head + "\n" if head else "") + top_text + "\n" + ("\n" + tail if tail else "")
    prefix = prefix.rstrip()

new_content = prefix
if new_content:
    new_content += "\n\n"
new_content += block
if tables_text:
    new_content += "\n" + tables_text + "\n"
if suffix:
    new_content += "\n" + suffix
new_content = new_content.rstrip() + "\n"

if tomllib is None:
    print("[apply_harness_config] WARN: tomllib unavailable (Python < 3.11); Codex config merged without the parse check")
else:
    try:
        tomllib.loads(new_content)
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"[apply_harness_config] ERROR: merged Codex config does not parse ({exc}); {config_path} left unchanged")

if new_content != content:
    write_private(config_path, new_content)
elif config_path.exists() and (config_path.stat().st_mode & 0o777) != 0o600:
    # Already current, so nothing is rewritten; a file left world-readable by an earlier apply is still narrowed.
    config_path.chmod(0o600)
PY
}

apply_codex() {
  log "Applying Codex adapters"
  link_skill_dirs "$HOME/.codex/skills"

  resolved_mcp="$GENERATED_ROOT/codex/mcp-resolved.json"
  codex_block="$GENERATED_ROOT/codex/mcp.toml"
  render_harness_mcp_json "codex" "$resolved_mcp"
  wrap_lazy_servers codex "$resolved_mcp"
  render_codex_mcp_block "$resolved_mcp" "$codex_block"
  merge_codex_config "$codex_block"
  log "Updated Codex config: $HOME/.codex/config.toml"
}

# Claude, Codex and Pi: wrap the local MCP servers named in servers.list in the lazy stand-in,
# so a session does not start them until a call needs them. servers.list holds one name per
# line, optionally followed by that server's idle seconds and the word pi-only (a pi-only
# server is wrapped for Pi and left as rendered for Claude and Codex). Each server is refreshed
# once per apply run (the stand-in's --refresh mode saves its handshake and tool list into a
# state copy that the harnesses share; the first harness that wraps the server does it,
# LAZY_REFRESHED lists the names already done). A failed refresh is logged. The entry is still wrapped when a saved list with tools
# exists (an earlier state copy or the shipped seed); with none, it is left as rendered so the
# harness starts the server at session start instead of showing no tools.
# Roll back by removing the name from servers.list.
LAZY_REFRESHED=" "
wrap_lazy_servers() {
  lazy_harness="$1"
  resolved_json="$2"
  lazy_list="${PI_MCP_LAZY_LIST:-$HOME/.local/share/pi-mcp-lazy/servers.list}"
  lazy_bin="${PI_MCP_LAZY_BIN:-$HOME/.local/bin/pi-mcp-lazy}"
  lazy_idle="${PI_MCP_LAZY_IDLE:-600}"

  if [ ! -f "$lazy_list" ]; then
    log "pi-mcp-lazy: no server list at $lazy_list; MCP entries stay as rendered"
    return 0
  fi
  if [ ! -x "$lazy_bin" ]; then
    log_error "pi-mcp-lazy: stand-in not executable at $lazy_bin; MCP entries stay as rendered"
    return 0
  fi

  lazy_done=$(mktemp)
  python_private "$resolved_json" "$lazy_list" "$lazy_bin" "$lazy_idle" "$lazy_harness" "$LAZY_REFRESHED" "$lazy_done" <<'PY'
import json
import os
import pathlib
import subprocess
import sys

path, list_file, binp, idle, harness, already, done_file = sys.argv[1:8]
refreshed_now = []

def run_bounded(argv, env, cwd, limit):
    """Run argv; on timeout ask it to stop (SIGTERM, so the stand-in stops the server it started) before killing it."""
    p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env, cwd=cwd)
    try:
        _, err = p.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        p.terminate()
        try:
            _, err = p.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()
            _, err = p.communicate()
        return False, "timed out after %ss" % limit
    return p.returncode == 0, (err or "").strip()[-600:]
data = json.loads(pathlib.Path(path).read_text())
servers = data.get("mcpServers", {})
entries = []  # (name, idle seconds): one server per line, "NAME", "NAME IDLE", "NAME pi-only" or "NAME IDLE pi-only"
for l in pathlib.Path(list_file).read_text().splitlines():
    f = l.split("#", 1)[0].split()
    if not f:
        continue
    if "pi-only" in f[1:] and harness != "pi":
        continue
    nums = [x for x in f[1:] if x != "pi-only"]
    entries.append((f[0], nums[0] if nums else idle))

def say(msg):
    print(f"[apply_harness_config] pi-mcp-lazy: {msg}")

for name, name_idle in entries:
    cfg = servers.get(name)
    if not isinstance(cfg, dict) or "command" not in cfg:
        say(f"{name} is not a local (command) server in this profile; skipped")
        continue
    args = [str(a) for a in cfg.get("args", [])]
    env = dict(os.environ)
    env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
    cwd = cfg.get("cwd") or None
    # Arguments and env values can carry a resolved secret (a server URL); keep them out of the log.
    hidden = [a for a in args if a.startswith(("http://", "https://"))]
    hidden += [str(v) for v in (cfg.get("env") or {}).values() if len(str(v)) > 3]
    if " %s " % name not in already:
        refreshed_now.append(name)
        try:
            ok, tail = run_bounded([binp, "--refresh", name, "--", cfg["command"], *args], env, cwd, 240)
        except Exception as e:  # never abort the apply for the other entries
            ok, tail = False, str(e)
        for s in hidden:
            tail = tail.replace(s, "<hidden>")
        if ok:
            say(f"refreshed {name}")
        else:
            say(f"refresh of {name} failed: {tail}")
    try:
        usable, _ = run_bounded([binp, "--check", name, "--", cfg["command"], *args], env, cwd, 30)
    except Exception:
        usable = False
    if not usable:
        say(f"{name} has no saved tool list; left as rendered, so the harness starts it at session start")
        continue
    wrapped = {"command": binp, "args": [name, name_idle, "--", cfg["command"], *args]}
    wrapped.update({k: v for k, v in cfg.items() if k not in ("command", "args")})
    servers[name] = wrapped

write_private(path, json.dumps(data, indent=2) + "\n")
pathlib.Path(done_file).write_text(" ".join(refreshed_now))
PY
  LAZY_REFRESHED="$LAZY_REFRESHED$(cat "$lazy_done") "
  rm -f "$lazy_done"
}

# Merge the rendered servers into Pi's mcp.json. Names this script wrote on an earlier apply
# (recorded in $3, plus the retired names below that predate that record) and that are no longer
# rendered are pruned; entries it never wrote are kept. The file is written owner-only (0600).
merge_pi_mcp() {
  harness_json="$1"
  target_json="$2"
  managed_json="$3"

  python_private "$harness_json" "$target_json" "$managed_json" <<'PY'
import json
import pathlib
import re
import sys

harness_path = pathlib.Path(sys.argv[1])
target_path = pathlib.Path(sys.argv[2])
managed_path = pathlib.Path(sys.argv[3])

# Harness-managed before the managed-names record existed, since removed from canonical.
RETIRED = {"furi", "automation-mcp"}

harness = json.loads(harness_path.read_text())
harness_servers = harness.get("mcpServers", {})

# A header whose value is exactly ${NAME:-} must be read when the session runs. Pi resolves ${NAME} at run time too, but
# fails the whole server when NAME is unset, so Pi gets a command value (its "!" form) that falls back to "none".
for server in harness_servers.values():
    headers = server.get("headers") if isinstance(server, dict) else None
    for key, value in list((headers or {}).items()):
        m = re.fullmatch(r"\$\{([A-Z_][A-Z0-9_]*):-\}", value) if isinstance(value, str) else None
        if m:
            headers[key] = '!printf %s "${' + m.group(1) + ':-none}"'
    # A header kept in 1Password: Pi runs the command when it connects. When it fails, Pi starts without that one server.
    for key, ref in server.pop("headerRefs", {}).items():
        server["headers"][key] = "!" + shlex.join([os.path.expanduser("~/.local/user_scripts/op_read_cached.sh"), ref])

if target_path.exists():
    existing = json.loads(target_path.read_text())
else:
    existing = {"mcpServers": {}}

existing_servers = existing.get("mcpServers", {})

previous = set(RETIRED)
if managed_path.exists():
    try:
        previous |= set(json.loads(managed_path.read_text()))
    except (ValueError, TypeError):
        pass  # unreadable record: prune only the retired names

stale = sorted(n for n in previous if n in existing_servers and n not in harness_servers)
kept = {n: c for n, c in existing_servers.items() if n not in stale}

# Harness-managed servers overwrite their keys; manual additions are preserved
merged_servers = {**kept, **harness_servers}
result = {**existing, "mcpServers": merged_servers}

write_private(target_path, json.dumps(result, indent=2) + "\n")
managed_path.parent.mkdir(parents=True, exist_ok=True)
managed_path.write_text(json.dumps(sorted(harness_servers)) + "\n")
for name in stale:
    print(f"[apply_harness_config] Pruned Pi MCP server no longer in canonical: {name}")
PY
}

apply_pi() {
  log "Applying Pi adapters"
  link_skill_dirs "$HOME/.pi/agent/skills"

  resolved_mcp="$GENERATED_ROOT/pi/mcp-resolved.json"
  pi_mcp_json="$HOME/.pi/agent/mcp.json"
  render_harness_mcp_json "pi" "$resolved_mcp"
  wrap_lazy_servers pi "$resolved_mcp"
  ensure_parent "$pi_mcp_json"
  merge_pi_mcp "$resolved_mcp" "$pi_mcp_json" "$GENERATED_ROOT/pi/mcp-managed.json"
  log "Updated Pi MCP config: $pi_mcp_json"
}

# Cursor: every canonical MCP server, except the names in canonical/mcp/cursor-exclude.txt, goes into ~/.cursor/mcp.json in
# Cursor's own form: a remote server is {"url", "headers"}, a local one {"command", "args", "env"}, and an environment
# variable read at run time is ${env:NAME} (the canonical ${NAME} and ${NAME:-} become that). Secrets resolve as they do for Claude
# (the claude adapter's 1Password references are reused, so a secret added for Claude reaches Cursor with no second list), and a
# server whose secret is unavailable is left out. Cursor cannot run a command for a header, so a header the other programs fetch when they
# connect (headerRefs) is left out and the server is used without it. Servers this script wrote on an earlier apply and that are no longer rendered
# are pruned (the record is generated/cursor/mcp-managed.json); entries it never wrote, and every other key, are kept. A file
# that is not a JSON object is left as it is. The file is kept 0600 (owner only), whether this run rewrites it or finds it current.
# Nothing prints a URL or key.
merge_cursor_mcp() {
  harness_json="$1"
  target_json="$2"
  managed_json="$3"
  exclude_file="$4"

  python_private "$harness_json" "$target_json" "$managed_json" "$exclude_file" <<'PY'
import json
import pathlib
import re
import sys

harness_path, target_path, managed_path, exclude_path = (pathlib.Path(a) for a in sys.argv[1:5])

def say(msg):
    print(f"[apply_harness_config] {msg}")

excluded = set()
if exclude_path.exists():
    for line in exclude_path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            excluded.add(line)

env_ref = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-)?\}")

def cursor_syntax(value):
    if isinstance(value, str):
        return env_ref.sub(lambda m: "${env:" + m.group(1) + "}", value)
    if isinstance(value, list):
        return [cursor_syntax(v) for v in value]
    if isinstance(value, dict):
        return {k: cursor_syntax(v) for k, v in value.items()}
    return value

def cursor_entry(cfg):
    if "command" in cfg:
        entry = {"command": cfg["command"]}
        for key in ("args", "env"):
            if cfg.get(key):
                entry[key] = cfg[key]
        return cursor_syntax(entry)
    entry = {"url": cfg["url"]}
    if cfg.get("headers"):
        entry["headers"] = cfg["headers"]
    return cursor_syntax(entry)

rendered = json.loads(harness_path.read_text()).get("mcpServers", {})
add = {name: cursor_entry(cfg) for name, cfg in rendered.items()
       if name not in excluded and isinstance(cfg, dict) and ("command" in cfg or "url" in cfg)}

existing = {}
if target_path.exists() and target_path.read_text().strip():
    try:
        existing = json.loads(target_path.read_text())
    except ValueError:
        existing = None
    if not isinstance(existing, dict) or not isinstance(existing.get("mcpServers", {}), dict):
        say(f"Cursor: {target_path} is not a JSON object with an mcpServers object; left as it is")
        sys.exit(0)

previous = set()
if managed_path.exists():
    try:
        previous = set(json.loads(managed_path.read_text()))
    except (ValueError, TypeError):
        pass  # unreadable record: prune nothing

old_servers = existing.get("mcpServers", {})
stale = sorted(n for n in previous if n in old_servers and n not in add)
kept = {n: c for n, c in old_servers.items() if n not in stale}
result = {**existing, "mcpServers": {**kept, **add}}
if result != existing:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    write_private(target_path, json.dumps(result, indent=2) + "\n")
    say("Updated Cursor MCP config: " + ", ".join(sorted(add)))
    for name in stale:
        say(f"Pruned Cursor MCP server no longer in canonical: {name}")
elif target_path.exists() and (target_path.stat().st_mode & 0o777) != 0o600:
    # Already current, so nothing is rewritten; a file left world-readable by an earlier apply is still narrowed.
    target_path.chmod(0o600)
managed_path.parent.mkdir(parents=True, exist_ok=True)
managed_path.write_text(json.dumps(sorted(add)) + "\n")
PY
}

# Cursor reads skills from ~/.agents/skills and ~/.cursor/skills at user level (and ~/.claude/skills and ~/.codex/skills when its
# third-party setting is on; checked in cursor-agent 2026.11.19's bundle). The canonical skills are linked into ~/.agents/skills
# (apply_agents_shared), so Cursor gets them there with no copy of its own: a second link in ~/.cursor/skills would list each twice.
apply_cursor() {
  log "Applying Cursor adapters"
  apply_agents_shared
  resolved_mcp="$GENERATED_ROOT/cursor/mcp-resolved.json"
  render_harness_mcp_json "claude" "$resolved_mcp"
  merge_cursor_mcp "$resolved_mcp" "$HOME/.cursor/mcp.json" "$GENERATED_ROOT/cursor/mcp-managed.json" "$CANONICAL_ROOT/mcp/cursor-exclude.txt"
}

# Antigravity (agy): every canonical MCP server, except the names in canonical/mcp/antigravity-exclude.txt, goes into ~/.gemini/config/mcp_config.json in
# agy's form: {"mcpServers": {name: {"command", "args", "env", "disabled": false} | {"serverUrl", "headers", "disabled": false}}}. Secrets resolve as they do for
# Claude (its 1Password references are reused); a server whose secret is unavailable is left out. agy has no documented syntax for an environment variable
# read at run time, so a header or env value that holds a ${NAME} reference is dropped (the X-Thread header of hindsight), and a server whose command, args or
# URL holds one is left out; no literal ${ ever reaches the file. It cannot run a command for a header either, so headerRefs are left out, as for Cursor. Local servers named in the pi-mcp-lazy list are wrapped, as for Claude and Codex. Servers this
# script wrote on an earlier apply and that are no longer rendered are pruned (record: generated/antigravity/mcp-managed.json); entries it never wrote, and every
# other key, are kept. A file that is not a JSON object is left as it is. The file is kept 0600. Nothing prints a URL or key.
merge_antigravity_mcp() {
  harness_json="$1"
  target_json="$2"
  managed_json="$3"
  exclude_file="$4"

  python_private "$harness_json" "$target_json" "$managed_json" "$exclude_file" "$MCP_FILE" <<'PY'
import datetime
import json
import os
import pathlib
import re
import sys

harness_path, target_path, managed_path, exclude_path, canonical_path = (pathlib.Path(a) for a in sys.argv[1:6])

def say(msg):
    print(f"[apply_harness_config] {msg}")

# Every decision is also one JSON line in the bridge's log (~/.local/state/antigravity-bridge/log.jsonl), so a server missing from agy can be explained later.
records = []

def record(action, server="", detail=""):
    records.append({"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "source": "apply_harness_config", "action": action, "server": server, "detail": detail})

def flush():
    state = pathlib.Path(os.environ.get("XDG_STATE_HOME") or (pathlib.Path.home() / ".local/state"))
    try:
        (state / "antigravity-bridge").mkdir(parents=True, exist_ok=True)
        with open(state / "antigravity-bridge" / "log.jsonl", "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
    except OSError:
        pass

excluded = set()
if exclude_path.exists():
    for line in exclude_path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            excluded.add(line)

env_ref = re.compile(r"\$\{[^}]*\}")

def has_ref(value):
    return bool(env_ref.search(json.dumps(value)))

def agy_entry(cfg):
    if "command" in cfg:
        if has_ref(cfg["command"]) or has_ref(cfg.get("args", [])):
            return None
        entry = {"command": cfg["command"]}
        if cfg.get("args"):
            entry["args"] = cfg["args"]
        env = {k: v for k, v in (cfg.get("env") or {}).items() if not has_ref(v)}
        if env:
            entry["env"] = env
    else:
        if has_ref(cfg["url"]):
            return None
        entry = {"serverUrl": cfg["url"]}
        headers = {k: v for k, v in (cfg.get("headers") or {}).items() if not has_ref(v)}
        if headers:
            entry["headers"] = headers
    entry["disabled"] = False
    return entry

rendered = json.loads(harness_path.read_text()).get("mcpServers", {})
try:
    canonical = json.loads(canonical_path.read_text()).get("mcpServers", {})
except (OSError, ValueError):
    canonical = {}
for name in sorted(canonical):
    if name not in rendered and name not in excluded:
        record("mcp-left-out", name, "secret-unavailable: a 1Password value it needs did not resolve (the shared render drops the server)")
add = {}
for name, cfg in rendered.items():
    if name in excluded:
        record("mcp-left-out", name, "excluded: listed in antigravity-exclude.txt")
        continue
    if not isinstance(cfg, dict) or not ("command" in cfg or "url" in cfg):
        record("mcp-left-out", name, "unsupported-shape: neither a command nor a url")
        continue
    entry = agy_entry(cfg)
    if entry is None:
        say(f"Antigravity: {name} needs a run-time environment reference agy cannot expand; left out")
        record("mcp-left-out", name, "run-time-reference: its command, args or url holds a ${...} reference agy cannot expand")
        continue
    add[name] = entry

existing = {}
if target_path.exists() and target_path.read_text().strip():
    try:
        existing = json.loads(target_path.read_text())
    except ValueError:
        existing = None
    if not isinstance(existing, dict) or not isinstance(existing.get("mcpServers", {}), dict):
        say(f"Antigravity: {target_path} is not a JSON object with an mcpServers object; left as it is")
        record("mcp-config-kept", "", "the target is not a JSON object with an mcpServers object; left as it is")
        flush()
        sys.exit(0)

previous = set()
if managed_path.exists():
    try:
        previous = set(json.loads(managed_path.read_text()))
    except (ValueError, TypeError):
        pass  # unreadable record: prune nothing

old_servers = existing.get("mcpServers", {})
stale = sorted(n for n in previous if n in old_servers and n not in add)
kept = {n: c for n, c in old_servers.items() if n not in stale}
result = {**existing, "mcpServers": {**kept, **add}}
if result != existing:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    write_private(target_path, json.dumps(result, indent=2) + "\n")
    say("Updated Antigravity MCP config: " + ", ".join(sorted(add)))
    for name in stale:
        say(f"Pruned Antigravity MCP server no longer in canonical: {name}")
        record("mcp-pruned", name, "no longer in the canonical list")
    record("mcp-config-written", "", "servers: " + ", ".join(sorted(add)))
elif target_path.exists() and (target_path.stat().st_mode & 0o777) != 0o600:
    target_path.chmod(0o600)
managed_path.parent.mkdir(parents=True, exist_ok=True)
managed_path.write_text(json.dumps(sorted(add)) + "\n")
record("mcp-apply", "", "%d server(s) for agy, %d left out, %d pruned; file %s" % (len(add), sum(1 for r in records if r["action"] == "mcp-left-out"), len(stale), "written" if result != existing else "unchanged"))
flush()
PY
}

# Antigravity reads skills only from ~/.gemini/config/skills (not ~/.agents/skills; proven on agy 1.5.20), and Omarchy keeps its own links there: link_skill_dirs
# adds the canonical (and external) skills, replaces only links that point into those roots, and leaves every other entry. Personal profile only: the step runs
# only where the chezmoi deploy left antigravity-exclude.txt, which .chezmoiignore withholds from every other profile.
antigravity_enabled() {
  [ -f "$CANONICAL_ROOT/mcp/antigravity-exclude.txt" ]
}

apply_antigravity_skills() {
  antigravity_enabled || return 0
  link_skill_dirs "$HOME/.gemini/config/skills"
}

apply_antigravity() {
  if ! antigravity_enabled; then
    log "Antigravity: not enabled on this profile (no antigravity-exclude.txt); skipped"
    return 0
  fi
  log "Applying Antigravity adapters"
  apply_antigravity_skills
  resolved_mcp="$GENERATED_ROOT/antigravity/mcp-resolved.json"
  render_harness_mcp_json "claude" "$resolved_mcp"
  wrap_lazy_servers claude "$resolved_mcp"
  merge_antigravity_mcp "$resolved_mcp" "$HOME/.gemini/config/mcp_config.json" "$GENERATED_ROOT/antigravity/mcp-managed.json" "$CANONICAL_ROOT/mcp/antigravity-exclude.txt"
  bridge="${AGENT_HARNESS_ANTIGRAVITY_BRIDGE:-$HOME/.local/user_scripts/antigravity_bridge.py}"
  if [ -f "$bridge" ]; then
    python3 "$bridge" || log_error "antigravity bridge failed (see ~/.local/state/antigravity-bridge/log.jsonl)"
  fi
}

apply_agents_shared() {
  log "Applying shared ~/.agents/skills"
  link_skill_dirs "$HOME/.agents/skills"
}

# Skill links only, for every harness; MCP settings are not touched (loop_engine_bump.py uses this).
apply_skill_links() {
  log "Linking canonical skills (skills only; MCP settings untouched)"
  link_skill_dirs "$HOME/.agents/skills"
  link_skill_dirs "$HOME/.claude/skills"
  link_skill_dirs "$HOME/.codex/skills"
  link_skill_dirs "$HOME/.pi/agent/skills"
  apply_antigravity_skills
}

apply_all() {
  apply_agents_shared
  apply_claude
  apply_codex
  apply_pi
  apply_cursor
  apply_antigravity
}

main() {
  if [ "$#" -eq 0 ]; then
    set -- all
  fi

  case "$1" in
    all)
      apply_all
      ;;
    *)
      for harness in "$@"; do
        case "$harness" in
          claude)
            apply_claude
            ;;
          codex)
            apply_codex
            ;;
          pi)
            apply_pi
            ;;
          cursor)
            apply_cursor
            ;;
          antigravity)
            apply_antigravity
            ;;
          skills)
            apply_skill_links
            ;;
          *)
            log_error "Unsupported harness: $harness"
            exit 1
            ;;
        esac
      done
      ;;
  esac
}

main "$@"
