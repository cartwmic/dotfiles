"""Codex seat protect hook (AGENT-41 run 4, Slice 4): the PreToolUse decision on a generated Codex seat, beside the shared seat guard.

It keeps the guard's decision unchanged. The rules (amended.md lines 123-131, as corrected):
- The tool name is mapped once by seats/mappers/codex.py, the mapping the guard shares. Bash and Monitor run the shell rules. Edit (from
  apply_patch) runs the patch rules. Write and NotebookEdit must name a path that is not protected. Any other tool the shared policy
  classifies, and any MCP tool, is left to the guard. A tool nobody classifies is refused (fail closed).
- A shell command that names a protected path is allowed only when it is one plain read from the signed list (cat, ls, sha256sum, grep,
  head, stat) or `codex-seat-launch --check`. Every other command that names one is refused: redirects, compound commands, substitutions,
  env or command prefixes, interpreters, and unparseable text.
- $HOME, ${HOME} and a leading ~ are expanded before a command or patch name is judged. A computed path ($ or a backtick, and a slash) is
  refused unless the command is one plain read and its literal text before the first computed character names or leads into a protected
  path. A computed word with no literal text before it is not judged (the limit in CONTRACT.md).
- Every non-shell input (apply_patch targets and move destinations, Write, NotebookEdit, MCP and classified tools) is also judged by the
  browse-only rule core, hooks/browse_only.py. A core that cannot load refuses the action.
- A shell command that starts a nested agent or launcher, changes the seat table, or sets an identity, home, policy or override variable is
  refused, whether or not it names a path.
- A patch that touches a protected path is refused, and so is a patch that names no file.
- Paths resolve against the working directory and the home, through symlinks in both directions: a name that is a link to a protected
  path, a path that runs through a protected link, and a protected folder replaced by a link (checked at its target).

The protected set is read from the shared inventory, not from a list kept here: the rows of seats/codex-seat-dependencies.json, and
codex_seat_io.paths_for (the manifest, the trust record, the launch log, the seat homes, the capabilities and the policy). The Codex binary the trust state records is not one of them: it is T3's file, checked by digest at each launch. The seat table and every recovery file beside it, and the hook, seat, agent-check, coordinator and vouch trees, are fixed here.

Limits (recorded in CONTRACT.md): a path computed inside an interpreter or a $(...) that does not name a protected path in text is not
seen; a computed path that starts with a variable is not judged; a write by the same user that does not go through this hook is not stopped by it.

main() answers with the mapper's native deny: JSON on stdout with exit 0. Any crash in decide() is a refused action, never a silent allow.
The home is the installed layout's home (install_home: the launchers' own rule, codex_seat_io.install_root). $HOME, the password database
and any argument do not change it. A hook outside its installed layout refuses every action. If the mapper cannot load, the answer is
still a native deny.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

SEATS_DIR = Path(__file__).resolve().parents[1] / "seats"
SEAT_REL = os.path.join(".local", "share", "agent-harness", "seats")
INVENTORY_FILE = "codex-seat-dependencies.json"
TREE_KEYS = ("codex_homes",)  # the paths_for keys that are folders; every other key is one file
PROTECTED_TREES = (
    ".local/share/agent-harness/hooks",
    ".local/share/agent-harness/seats",
    ".local/share/agent-harness/agent_check",
    ".local/share/agent-harness/coordinator-instance",
    ".local/share/vouch/vouch",
)
TABLE_DIR = ".config/agent-harness"  # the seat table and every recovery file named seat-models.json*
TABLE_NAME = "seat-models.json"

READ_ONLY = ("cat", "ls", "sha256sum", "grep", "head", "stat")
SEAT_MODELS_READS = ("show", "get", "switch-state")
CHILD_NAMES = ("codex", "claude", "pi", "agy", "antigravity", "app-server")
OVERRIDE = re.compile(r"^(CODEX_[A-Z0-9_]*|SEATS_POLICY_PATH|SEAT_[A-Z0-9_]*|T3_SEAT|COORDINATOR_SEAT|XDG_[A-Z0-9_]*|HOME|PATH)=")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HOME_BRACE = re.compile(r"\$\{HOME\}")
HOME_PLAIN = re.compile(r"\$HOME(?![A-Za-z0-9_])")
HOME_TILDE = re.compile(r"(?:^|(?<=[\s\"'=:;&|(]))~(?=/|$|[\s\"';&|)])")
OPERATOR_CHARS = set(";&|()<>")


def _deny(rule, reason):
    return {"outcome": "deny", "rule": rule, "reason": reason}


def _allow(rule):
    return {"outcome": "allow", "rule": rule, "reason": ""}


def _module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _mapper():
    """The Codex mapper, one copy shared with the guard: seats/mappers/codex.py."""
    return _module("codex_mapper", SEATS_DIR / "mappers" / "codex.py")


def _seat_io():
    """codex_seat_io, which owns paths_for. Imported from the seats folder beside this hook."""
    seats = str(SEATS_DIR)
    if seats not in sys.path:
        sys.path.insert(0, seats)
    import codex_seat_io
    return codex_seat_io


def _policy():
    """(seat_policy module, the reviewed policy). A policy that does not load raises, and the caller refuses."""
    seat_policy = _module("seat_policy", SEATS_DIR / "seat_policy.py")
    return seat_policy, seat_policy.load()


def install_home():
    """The account home this hook is installed in, by the launchers' own rule (codex_seat_io.install_root): the folder four levels above
    the seats folder that holds this hook's reviewed files. $HOME is not read, and no argument changes it."""
    return _seat_io().install_root(str(SEATS_DIR))


def protected_locations(home):
    """(exact, trees): the locations the Codex seat protects under home, as written (no symlink resolution). Built from the shared inventory
    and paths_for, plus the fixed trees."""
    seats = os.path.join(home, SEAT_REL)
    rows = json.loads((SEATS_DIR / INVENTORY_FILE).read_text(encoding="utf-8"))["dependencies"]
    exact = {os.path.join(home, row["installed"]) for row in rows}
    trees = {os.path.join(home, rel) for rel in PROTECTED_TREES}
    for key, path in _seat_io().paths_for(home, seats).items():
        if key == "home":
            continue
        (trees if key in TREE_KEYS else exact).add(path)
    return exact, trees


def _table_dirs(home):
    return {os.path.join(home, TABLE_DIR), os.path.realpath(os.path.join(home, TABLE_DIR))}


def locations(home):
    """The protected set under home, derived once per decision and passed down: `written` (the roots as written, for the mention text),
    `exact` and `trees` (the same roots with their symlink targets added), and `table` (the seat table's folders). Nothing is kept
    between decisions."""
    exact, trees = protected_locations(home)
    written = exact | trees
    exact = exact | {os.path.realpath(p) for p in exact}
    trees = trees | {os.path.realpath(p) for p in trees}
    return {"written": written, "exact": exact, "trees": trees, "table": _table_dirs(home)}


def protected(path, home, locs=None):
    """True when path, as written or after symlink resolution, is protected under home. A protected root is also taken through symlinks,
    so a folder that has been replaced by a link is refused by its target as well as by its name."""
    locs = locs or locations(home)
    exact, trees, table_dirs = locs["exact"], locs["trees"], locs["table"]
    for candidate in {os.path.abspath(str(path)), os.path.realpath(str(path))}:
        if candidate in exact:
            return True
        if any(_seat_io().inside(candidate, root) for root in trees):
            return True
        if os.path.dirname(candidate) in table_dirs and os.path.basename(candidate).startswith(TABLE_NAME):
            return True
    return False


def mention_text(locs, home):
    """The protected locations as text, so a command that names one by its literal text is seen even when it is not resolved."""
    rels = {os.path.relpath(p, home) for p in locs["written"] if _seat_io().inside(p, home)}
    return tuple(sorted(rels)) + (TABLE_DIR + "/" + TABLE_NAME, TABLE_NAME)


def expand_home_text(text, home):
    """$HOME, ${HOME} and a leading ~ become the home, in text, before anything is judged. Nothing else is expanded."""
    text = HOME_BRACE.sub(lambda m: home, text)
    text = HOME_PLAIN.sub(lambda m: home, text)
    return HOME_TILDE.sub(lambda m: home, text)


def _computed(text):
    return "$" in text or "`" in text


def _lex(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _is_operator(token):
    return bool(token) and all(c in OPERATOR_CHARS for c in token)


def _segments(tokens):
    """The words of each simple command, and the operators between them."""
    segments, current, operators = [], [], []
    for token in tokens:
        if _is_operator(token):
            operators.append(token)
            segments.append(current)
            current = []
        else:
            current.append(token)
    segments.append(current)
    return segments, operators


def _head(words):
    """The command a segment runs: its first word that is not an assignment (X=1 codex runs codex)."""
    i = 0
    while i < len(words) and ASSIGN.match(words[i]):
        i += 1
    if i >= len(words):
        return None, []
    return words[i], words[i + 1:]


def _child_problem(words):
    """The reason a segment starts a nested agent or launcher, or changes the seat table, or None. Only the command word is judged, as a
    whole word: a child name inside an argument or a quoted string is ordinary text. Wrappers and interpreters are not unwrapped."""
    command, args = _head(words)
    if command is None:
        return None
    base = os.path.basename(command)
    if base in CHILD_NAMES or (base.startswith("codex-") and not (base == "codex-seat-launch" and args == ["--check"])):
        return "starts a nested agent or launcher"
    if base == "seat-models" and (not args or args[0] not in SEAT_MODELS_READS):
        return "changes the seat table"
    return None


def _path_mentions(word, cwd, home, locs):
    if _computed(word):
        return False
    path = word if os.path.isabs(word) else os.path.join(cwd, word)
    return protected(path, home, locs)


def _home_or_above(path, home):
    """True when path is the home or one of its ancestors, including the root. Every protected root lies beneath the home, so such a prefix
    would match all of them while naming none of them."""
    home = os.path.normpath(home)
    return path == home or home.startswith(os.path.join(path, ""))


def _prefix_names_protected(word, cwd, home, locs):
    """A computed word ($ or a backtick) with a slash names a protected path when the literal text before its first computed character is
    inside a protected tree, or leads into a protected root or the seat table's file. A word with no literal text before its first computed
    character is not judged: nothing says where it points (the limit in CONTRACT.md)."""
    if "/" not in word or not _computed(word):
        return False
    prefix = word[:min(word.index(c) for c in "$`" if c in word)]
    if not prefix:
        return False
    path = os.path.normpath(_absolute(prefix, cwd))
    if any(_seat_io().inside(path, tree) for tree in locs["trees"]):
        return True
    if _home_or_above(path, home):  # the home, its ancestors and / are not compared below; roots beneath home still are
        return False
    roots = locs["exact"] | locs["trees"] | {os.path.join(d, TABLE_NAME) for d in locs["table"]}
    return any(root.startswith(path) for root in roots)


def decide_shell(command, cwd, home, locs):
    if not isinstance(command, str) or not command.strip():
        return _deny("codex_bad_payload", "the shell payload has no command text")
    text = expand_home_text(command, home)
    try:
        segments, operators = _segments(_lex(text))
    except ValueError:
        return _deny("codex_shell_boundary", "the command cannot be parsed, so it is refused")
    # One pass over the simple commands: identity words, the command head (nested agents, the seat table) and protected operands.
    named = any(lit in text for lit in mention_text(locs, home))
    for segment in segments:
        if any(OVERRIDE.match(word) for word in segment):
            return _deny("codex_shell_boundary", "the command sets a seat identity, home, policy or override variable")
        problem = _child_problem(segment)
        if problem:
            return _deny("codex_shell_boundary", "the command %s" % problem)
        named = named or any(_path_mentions(word, cwd, home, locs) for word in segment)
    words = [word for segment in segments for word in segment]
    single = len(segments) == 1 and not operators and "\n" not in text and "$(" not in text and "`" not in text
    plain = False
    if single and segments[0]:
        first = segments[0]
        plain = os.path.basename(first[0]) in READ_ONLY or (os.path.basename(first[0]) == "codex-seat-launch" and first[1:] == ["--check"])
    computed = any(_prefix_names_protected(word, cwd, home, locs) for word in words)
    if computed and not plain:
        return _deny("codex_shell_boundary", "a computed path may name a protected path, so the command is refused")
    if not named:
        return _allow("codex_shell_unprotected")
    if plain:
        if os.path.basename(segments[0][0]) == "codex-seat-launch":
            return _allow("codex_launch_check")
        return _allow("codex_shell_read")
    return _deny("codex_shell_boundary", "the command names a protected path and is not one plain read")


def _named_paths(names, cwd, home, locs, subject, allow_rule):
    """Each path a patch or a write names must be unprotected. subject ("patch" or "write") only words the reason."""
    for name in names:
        text = expand_home_text(name, home)
        if _computed(text):
            return _deny("codex_protected_write", "the %s names a computed path, so it is refused" % subject)
        path = text if os.path.isabs(text) else os.path.join(cwd, text)
        if protected(path, home, locs):
            return _deny("codex_protected_write", "the %s touches a protected path" % subject)
    return _allow(allow_rule)


def decide_patch(command, cwd, home, locs):
    if not isinstance(command, str):
        return _deny("codex_bad_payload", "the patch payload has no patch text")
    try:
        names = _mapper().patch_paths(command)  # the one patch reader the guard and the adapter share
    except ValueError:
        return _deny("codex_protected_write", "the patch names no file, or has a line this hook does not read, so it is refused")
    return _named_paths(names, cwd, home, locs, "patch", "codex_patch_unprotected")


def decide_write(tool_input, cwd, home, locs):
    """A Write or NotebookEdit call: every path it names must be a path that is not protected."""
    names = [tool_input.get(key) for key in ("file_path", "notebook_path", "path")]
    names = [name for name in names if isinstance(name, str) and name]
    if not names:
        return _deny("codex_protected_write", "the write names no path, so it is refused")
    return _named_paths(names, cwd, home, locs, "write", "codex_write_unprotected")


def _absolute(path, cwd):
    return path if os.path.isabs(path) else os.path.join(cwd, path)


def _browse_core():
    """The browse-only rule table: hooks/browse_only.py beside this hook, loaded by path as a module of its own (never `import`, so a planted
    module of that name cannot replace it). A core that does not load raises, and the caller refuses."""
    return _module("browse_only", Path(__file__).resolve().parent / "browse_only.py")


def decide_browse(mapped, tool_input, cwd, home):
    """The browse-only guard judges every non-shell input. Each apply_patch target and move destination is judged as an Edit. Each Write or
    NotebookEdit target (file_path, notebook_path or path, the names decide_write reads) is judged as a file_path, through the same absolute
    path handling. Every other input is judged under its mapped name. Shell input is judged by the shell rules and the Bash wiring. The core
    gets no read port: a non-shell decision never reads a file. A core that cannot load, or raises, refuses the action."""
    try:
        core = _browse_core()
        if mapped == "Edit":
            try:
                names = _mapper().patch_paths(tool_input.get("command"))
            except ValueError:
                return None  # decide_patch refuses a patch it cannot read
            calls = [("Edit", {"file_path": _absolute(expand_home_text(name, home), cwd)}) for name in names]
        elif mapped in ("Write", "NotebookEdit"):
            names = [tool_input.get(key) for key in ("file_path", "notebook_path", "path")]
            calls = [(mapped, {"file_path": _absolute(expand_home_text(name, home), cwd)})
                     for name in names if isinstance(name, str) and name]
        else:
            calls = [(mapped, tool_input)]
        for name, body in calls:
            refusal = core.decide(name, body, None, home)
            if refusal:
                return _deny("codex_browse_only", refusal[2])
    except Exception:
        return _deny("codex_browse_unavailable", "the browse-only guard could not run, so the action is refused")
    return None


def decide_protected(mapped, tool_input, cwd, home):
    """The protect rules for one mapped tool: the shell, patch and write rules, and the tools the guard judges. Nothing here runs the command."""
    if mapped in ("Bash", "Monitor"):
        return decide_shell(tool_input.get("command"), cwd, home, locations(home))
    if mapped == "Edit":
        return decide_patch(tool_input.get("command"), cwd, home, locations(home))
    if mapped in ("Write", "NotebookEdit"):
        return decide_write(tool_input, cwd, home, locations(home))
    if mapped.startswith("mcp__"):
        return _allow("codex_mcp_left_to_guard")
    seat_policy, policy = _policy()
    if seat_policy.tool_class(policy, mapped) is not None:
        return _allow("codex_classified_left_to_guard")
    return _deny("codex_unknown_tool", "the tool is not a known Codex tool, so it is refused")


def decide(payload, home):
    """The decision for one PreToolUse payload: {outcome: allow|deny, rule, reason}. Nothing here runs the command."""
    if not isinstance(payload, dict):
        return _deny("codex_bad_payload", "the payload is not an object")
    try:
        raw, mapped = _mapper().read(payload)
    except ValueError:
        return _deny("codex_bad_payload", "the payload has no tool name")
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return _deny("codex_bad_payload", "the payload has no working directory")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return _deny("codex_bad_payload", "the payload has no tool input")
    verdict = decide_protected(mapped, tool_input, cwd, home)
    if verdict["outcome"] == "allow" and mapped not in ("Bash", "Monitor"):
        return decide_browse(mapped, tool_input, cwd, home) or verdict  # the browse core runs only on what the protect rules allow
    return verdict


FALLBACK_REASON = "the protect hook could not load its mapper, so the action is refused"


def _native_deny(reason):
    """The same native deny the mapper writes, for when the mapper cannot load."""
    body = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
    return json.dumps(body) + "\n", "", 0


def answer(result):
    """stdout, stderr and exit code for a decision: Codex's native deny JSON, or nothing for an allow. If the mapper cannot load, the answer
    is still a native deny, whatever the decision was, so a fault is never an allow."""
    try:
        return _mapper().answer(result["outcome"], result["reason"])
    except Exception:
        return _native_deny(FALLBACK_REASON)


def log_record(result, seat, utc):
    """One line for the guard log: no command text, no path, no reason text, and not replayable."""
    return {"id": str(uuid.uuid4()), "kind": "protect", "seat": seat, "utc": utc, "rule": result["rule"], "outcome": result["outcome"],
            "replayable": False}


def _guard_log():
    """The seat guard's own module, for its one log writer (write_log, which uses log_path). Loaded from the seats folder beside this hook."""
    path = str(SEATS_DIR / "seat_guard.py")
    loader = importlib.machinery.SourceFileLoader("seat_guard_for_protect", path)
    spec = importlib.util.spec_from_file_location("seat_guard_for_protect", path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def record_decision(result):
    """Write the protect line for one decision. Best effort: a fault in loading the writer or writing the line never changes the decision."""
    try:
        seat = os.environ.get("COORDINATOR_SEAT") or ""
        utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _guard_log().write_log(log_record(result, seat, utc))
    except Exception:
        pass


def main(argv=None):
    try:
        home = install_home()
    except Exception:  # a hook outside its installed layout refuses every action
        result = _deny("codex_protect_layout", "the protect hook is not in its installed layout, so the action is refused")
    else:
        try:
            payload = json.loads(sys.stdin.read())
        except ValueError:
            result = _deny("codex_bad_payload", "the payload is not JSON")
        else:
            try:
                result = decide(payload, home)
            except Exception:  # any fault is a refused action, never an allow
                result = _deny("codex_protect_crash", "the protect hook failed, so the action is refused")
    record_decision(result)
    out, err, code = answer(result)
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
