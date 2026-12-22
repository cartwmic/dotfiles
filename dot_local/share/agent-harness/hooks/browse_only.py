"""Browse-only guard core: the one rule table that decides allow or refuse.

Michael's rule (ask #1536): agents on this Mac open or act on a web page only through Browse
(the browse MCP server and extension, which drive the daily browser). This module is the pure
decision core every harness adapter shares; browse_only_hook.py beside it is the CLI adapter
that feeds it a PreToolUse payload and writes the refusal log.

    decide(tool_name, tool_input, read_text, home) -> (rule, fragment, message) or None

tool_name   the harness tool name ("Bash", "Monitor", "Write", "Edit", "MultiEdit",
            "NotebookEdit", "Read", or "mcp__<server>__<tool>").
tool_input  the harness tool input dict (command, file_path, notebook_path, ...).
read_text   the port for reading a script file a command would run; returns the text or None
            when unreadable. The core never opens files itself.
home        the live home directory the guard protects (~ and $HOME in the input resolve
            against it; tests pass a scratch home).

The refusal is (rule_id, fragment<=80 chars, message). Rule ids, one row per route:

    launch        a shell command that launches a browser or opens a web page outside Browse:
                  a Chromium-family, Firefox or Safari browser binary (names compared
                  case-insensitively); `open` with -a/-b naming a browser (bare name, .app
                  suffix or full app path), with an http(s) or file:// URL, or with a
                  .html/.htm/.xhtml/.svg/.webloc target; xdg-open; osascript telling a browser,
                  calling open location, or a JXA Application("..."); eval of a literal;
                  python -m webbrowser; gh browse and gh --web|-w; and the same launch shapes
                  inside code the command runs (webbrowser or an alias of it, exec/execFile of
                  open, open/xdg-open on a URL or browser app) or in a script file it runs,
                  whether by interpreter, shell or directly by path (read through read_text).
    automation    Playwright, Puppeteer, Selenium, chromedriver, geckodriver, safaridriver,
                  browser-harness, browser_use, stagehand, chrome-devtools-mcp, agent-browser:
                  run as a command (npx/uvx/pipx/bunx playwright, uv run, pnpm/yarn dlx), as a
                  python -m module, or imported by inline code (-c/-e, a heredoc, __import__,
                  importlib) or a script file the command runs.
    debug-port    a call to a Chrome DevTools debugging port: --remote-debugging-port/pipe on any
                  command; a loopback :9333 URL, or a loopback /json/version|list|new|activate or
                  /devtools/ URL on any port, in the arguments or code of a network tool or
                  interpreter (curl, wget, websocat, nc, python, node, bun, deno, ruby, perl).
    profile-copy  reading or copying browser cookies, logins or profiles: any path (shell
                  globs included, matched case-insensitively) under a browser profile directory
                  (Chrome, Chromium, BraveSoftware, Microsoft Edge, Arc, Vivaldi, Firefox under
                  ~/Library/Application Support, ~/Library/Cookies, the Safari container,
                  ~/.config/google-chrome, ~/.config/chromium,
                  ~/.local/share/agent-chrome-profile), --user-data-dir pointing at one, the
                  Read tool touching one, or the keychain's browser Safe Storage.
    mcp-tool      browser-driving MCP tools: mcp__t3-code__preview_* tools
                  (t3_preview_list and t3_preview_close excepted), the rea server's
                  browser/web/Electron tools, the exact rea tool names listed below, and any
                  server whose name contains playwright, puppeteer, selenium, chrome, chromium,
                  browser (case-insensitive), or browse when it is not exactly
                  browse. mcp__browse__* is always allowed.
    tamper        an agent action that would remove or rewrite the live guard, its hook files or
                  the settings that hold its hook entry: Write/Edit/MultiEdit/NotebookEdit of
                  them (paths normalised, so . and .. spellings are caught), or a shell write
                  (redirect, tee, sponge, sed -i, perl -i, install, rsync, dd of=, cp onto a
                  live file or directory, rm, mv, truncate, ln, chmod/chown/chflags/chgrp/
                  setfacl/xattr, chezmoi apply of a live path, or an interpreter writing) under
                  them or their parent directories, with cd/pushd inside the command tracked.
                  The chezmoi source and the repo clone are not live and stay allowed.

Allowed by exact executable name, per the owner's picks: browse, shx-note-image, mmdc and the
splunk-search helper. No allowlist mechanism is needed: no rule matches them.

One exact-match allow (Michael's ask #1528): the whole Bash command PROFILE_COUNT_COMMAND, the read-only
count of the files and bytes in the agent Chrome profile folder, which the lead runs before and after an
apply. It is matched after trimming outer whitespace, by string equality only; any other text that
names the profile is refused as before. The hook logs each use as outcome "allowed".

Limits, stated on the approved page: a text hook is not a hard wall. A command built at run time
($cmd), a wrapper this file does not know, a script generated on the fly, or a tool reached
through one of the allowed names can get past it. The rules are mechanical on purpose (tools,
ports, paths - never intent), so ordinary work (`rg playwright`, `git commit -m "..."
127.0.0.1:9333 ...", `gh pr create --body-file`, `curl https://api.github.com`) is not refused.

Pure by contract: no open(), no os.environ, no clock, no subprocess, no printing; imports only
re; imports nothing from any adapter. tests/browse-only/test_boundary.py holds this.
"""
import re

QUOTES = chr(34) + chr(39)  # both quote characters, without quoting either in source

MESSAGE = (
    "Agents use only Browse for web pages. Run `browse status`; if it is still down after one retry, "
    "stop and tell your lead."
)

# The one exact Bash command allowed to name the agent Chrome profile folder (Michael's ask #1528): a read-only
# file count and byte size, no contents. Matched as the whole command, after trimming outer whitespace.
PROFILE_COUNT_RULE = "profile-count-allow"
PROFILE_COUNT_COMMAND = ("find ~/.local/share/agent-chrome-profile -type f | wc -l && "
                         "du -sb ~/.local/share/agent-chrome-profile")

REASONS = {
    "launch": "Launching a browser or opening a web page outside Browse is refused.",
    "automation": "Browser automation tools (Playwright, Puppeteer, Selenium and friends) are refused.",
    "debug-port": "Calls to a Chrome DevTools debugging port are refused.",
    "profile-copy": "Reading or copying browser cookies, logins or profiles is refused.",
    "mcp-tool": "Browser-driving MCP tools are refused.",
    "tamper": "Editing or removing the live browse-only guard, its hook files or their settings is refused.",
}

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})

# Script file extensions a directly-executed path is scanned as code for; a shebang counts too.
_SCRIPT_EXTS = frozenset({"py", "sh", "bash", "zsh", "command", "js", "mjs", "cjs", "ts",
                          "rb", "pl", "php", "lua", "perl"})

# wrapper -> (options that take a value, positional arguments to skip before the command)
WRAPPERS = {
    "env": ({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}, 0),
    "sudo": ({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group",
              "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
              "--close-from", "--command-timeout"}, 0),
    "doas": ({"-u", "-C"}, 0),
    "command": (set(), 0), "exec": ({"-a"}, 0), "nohup": (set(), 0), "builtin": (set(), 0),
    "nice": ({"-n", "--adjustment"}, 0), "ionice": ({"-c", "-n", "-p"}, 0),
    "time": ({"-f", "-o"}, 0), "noglob": (set(), 0), "nocorrect": (set(), 0), "timeout": ({"-s", "-k", "--signal", "--kill-after"}, 1),
    "stdbuf": ({"-i", "-o", "-e"}, 0), "setsid": (set(), 0),
    "caffeinate": ({"-t", "-w"}, 0),
    "arch": ({"-arch"}, 0),
    "xargs": ({"-n", "-I", "-P", "-L", "-d", "-s", "-E", "-a", "-J", "-R", "-S", "--max-args",
               "--max-procs", "--delimiter", "--max-lines", "--arg-file", "--eof", "--max-chars"}, 0),
}

INTERPRETERS = frozenset({"python", "python2", "python3", "pypy", "pypy3",
                          "node", "nodejs", "bun", "deno", "ruby", "perl"})

# npx/bunx/uvx/pipx X, uv run X, pnpm/yarn dlx X, npm/pnpm/yarn exec|run X
RUNNERS = frozenset({"npx", "bunx", "pnpm", "yarn", "npm", "pnpx", "uvx", "pipx", "uv"})
RUNNER_SKIP = frozenset({"dlx", "exec", "run"})

AUTOMATION_BINS = frozenset({"playwright", "puppeteer", "selenium", "selenium-webdriver",
                             "pyppeteer", "chromedriver", "geckodriver", "safaridriver",
                             "browser-harness", "browser_use", "stagehand",
                             "chrome-devtools-mcp", "webdriver", "agent-browser"})

# python -m X: the automation packages, by their top-level module name
AUTOMATION_MODULES = frozenset({"playwright", "selenium", "pyppeteer", "browser_use",
                                "browser_harness", "stagehand", "webdriver"})

# `python -m MODULE FILE...`: these modules only read or compile the files named after them, so the file's text is not the program that runs.
# Every other module (unittest, pytest, pdb, runpy, ...) may run the file, so its text is still read as code. An unlisted module stays refused.
READ_ONLY_MODULES = frozenset({"py_compile", "compileall", "tokenize", "ast", "dis", "pyclbr", "pyflakes"})
# `python -m MODULE` modules that write a file named on the command line. `json` is here because `python -m json` runs json.tool on Python 3.14.
_WRITING_MODULES = frozenset({"py_compile", "compileall", "json.tool", "json"})

BROWSER_BINS = frozenset({
    "chrome", "Chrome", "google-chrome", "google-chrome-stable", "google-chrome-beta",
    "google-chrome-unstable", "chromium", "chromium-browser", "chrome-headless-shell",
    "chrome-for-testing", "Chrome for Testing", "Google Chrome", "Google Chrome for Testing",
    "microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta", "Microsoft Edge",
    "brave", "brave-browser", "Brave", "brave browser", "vivaldi", "vivaldi-stable", "Vivaldi",
    "arc", "Arc", "firefox", "firefox-bin", "firefox developer edition", "safari",
})

# Browser binaries are matched case-insensitively (the macOS app paths capitalise).
_BROWSER_BINS_LOWER = frozenset(b.lower() for b in BROWSER_BINS)

OPEN_APPS = frozenset({"chrome", "google chrome", "google-chrome", "chromium",
                       "chrome for testing", "chrome headless", "chrome-headless-shell",
                       "edge", "microsoft edge", "microsoft-edge", "brave", "brave browser",
                       "arc", "vivaldi", "safari", "firefox", "firefox developer edition"})

OPEN_BUNDLE_IDS = frozenset({"com.google.chrome", "org.chromium.chromium", "com.microsoft.edgemac",
                             "com.brave.browser", "company.thebrowser.browser", "com.vivaldi.vivaldi",
                             "com.apple.safari", "org.mozilla.firefox"})

NET_TOOLS = frozenset({"curl", "wget", "websocat", "wscat", "socat", "nc", "ncat", "netcat",
                       "http", "https", "python", "python2", "python3", "pypy", "pypy3",
                       "node", "nodejs", "bun", "deno", "ruby", "perl"})

# Browser profile directories under the home; any path inside one is cookies or profile.
# Paths are matched case-insensitively (APFS) and may carry shell globs.
PROFILE_DIRS = (
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Arc",
    "Library/Application Support/Vivaldi",
    "Library/Application Support/Firefox",
    "Library/Cookies",
    "Library/Containers/com.apple.Safari",
    ".config/google-chrome",
    ".config/chromium",
    ".local/share/agent-chrome-profile",
)

# The live files the tamper rule protects, relative to home.
LIVE_FILES = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".cursor/hooks.json",
    ".cursor/hooks/browse_only_guard.py",
    ".codex/hooks.json",
    ".codex/config.toml",
    ".gemini/config/hooks.json",
    ".pi/agent/settings.json",  # its `extensions` exclusions can stop the guard extension loading
)
LIVE_DIRS = (".pi/agent/extensions/browse-only",)
LIVE_HOOKS_DIR = ".local/share/agent-harness/hooks"
# The guard's files (guard_deadline.py is its time limit, run before the core) and their compiled copies: Python loads __pycache__/browse_only.*.pyc in place of the source when its header matches.
LIVE_HOOKS_NAME = re.compile(r"(__pycache__/)?(browse_only[\w.-]*|guard_deadline[\w.-]*)\.pyc?$")

# Every parent directory of a live file or dir: removing or moving one removes the guard.
_TAMPER_SEEDS = LIVE_FILES + LIVE_DIRS + (LIVE_HOOKS_DIR + "/browse_only.py",)
_PROTECTED_DIRS = frozenset(
    "/".join(seed.split("/")[:i]).lower()
    for seed in _TAMPER_SEEDS
    for i in range(1, len(seed.split("/")) + 1)
)
_LIVE_FILES_LOWER = frozenset(f.lower() for f in LIVE_FILES)
_LIVE_DIRS_LOWER = tuple(d.lower() for d in LIVE_DIRS)
_LIVE_HOOKS_DIR_LOWER = LIVE_HOOKS_DIR.lower()
# T3's Antigravity sessions read a symlink to .gemini/config/hooks.json at this path; a write through it empties the real file.
_LIVE_ALIAS_TEXT = re.compile(r"\.t3/userdata/providers/antigravity/[^/\s'\"]+/config/hooks\.json")
_LIVE_ALIAS = re.compile(r"\.t3/userdata/providers/antigravity/[^/]+/config/hooks\.json$")

# Executables with their own rule handling: a directly-executed path is only read as a script
# when its command word is not one of these (a rule table row, a wrapper or a shell).
_KNOWN_EXES = (INTERPRETERS | SHELLS | NET_TOOLS | RUNNERS | set(WRAPPERS)
               | _BROWSER_BINS_LOWER | set(AUTOMATION_BINS)
               | {"open", "xdg-open", "gh", "osascript", "cd", "pushd", "popd", "eval", "tee", "sponge",
                  "install", "dd", "truncate", "shred", "unlink", "rmdir", "mv", "cp", "ln",
                  "rm", "sed", "perl", "chmod", "chown", "chflags", "chgrp", "setfacl", "xattr",
                  "security", "chezmoi", "qlmanage", "shortcuts", "sqlite3", "tar", "ditto",
                  "rsync", "cat", "ls", "echo", "printf", "head", "tail", "grep", "rg", "find",
                  "git", "mkdir", "touch", "which", "wc", "sort", "uniq", "diff"})

# Loopback spellings that reach 127.0.0.1: the dotted forms (127.1 is 127.0.0.1), localhost
# in any case, IPv6 loopback, and the integer and hex forms of 2130706433.
_LOOPBACK = (r"(?:127(?:\.\d+){1,3}|localhost|\[::1\]|\[0:0:0:0:0:0:0:1\]"
             r"|2130706433|0x7f000001)")
_DEVTOOLS_PORT = re.compile(_LOOPBACK + r":9333(?!\d)", re.IGNORECASE)
_DEVTOOLS_JSON = re.compile(
    _LOOPBACK + r"(?::\d+)?/(?:json(?:/(?:version|list|new|activate))?(?![\w-])|devtools/)",
    re.IGNORECASE)
DEBUG_FLAGS = ("--remote-debugging-port", "--remote-debugging-pipe")

_Q = r"[\x22\x27]"  # either quote character, as a regex class
_AUTO_IMPORT_PY = re.compile(
    r"(?m)(?:^\s*|;\s*)(?:import|from)\s+[^#\n]*?\b"
    r"(playwright|selenium|pyppeteer|browser_use|browser_harness|stagehand)\b")
# __import__('playwright') and importlib.import_module('playwright...')
_AUTO_DYN_IMPORT = re.compile(
    r"\b(?:__import__\s*\(\s*|importlib\s*\.\s*import_module\s*\(\s*)" + _Q
    + r"[\w.]*\b(playwright|selenium|pyppeteer|browser_use|browser_harness|stagehand)\b")
_AUTO_IMPORT_JS = re.compile(
    r"(?:require\s*\(\s*|import\s*\(\s*|from\s+|import\s+)" + _Q + r"[^\x22\x27]*\b"
    r"(playwright|puppeteer|selenium|stagehand|browser-harness|chrome-devtools-mcp|webdriver)"
    r"[^\x22\x27]*" + _Q)

_WEBBROWSER_CALL = re.compile(r"\bwebbrowser\s*\.\s*\w+\s*\(")
# import webbrowser as w, then any call on the alias
_WEBBROWSER_ALIAS = re.compile(r"\bimport\s+webbrowser\s+as\s+(\w+)")
_WEBBROWSER_FROM_OPEN = re.compile(r"\bfrom\s+webbrowser\s+import\s+[^#\n]*\bopen\b")
_OPEN_CALL_URL = re.compile(r"\bopen\s*\(\s*" + _Q + r"(?:https?://|file://)")
# child_process exec/execFile of open
_CODE_EXEC_OPEN = re.compile(r"\bexec(?:File)?\s*\(\s*" + _Q + r"open(?:\s|" + _Q + r")")
# JXA: Application("Safari") - any method on a browser application object
_JXA_BROWSER_APP = re.compile(
    r"\bApplication\s*\(\s*" + _Q
    + r"(?:google chrome|chrome|chromium|chrome for testing|safari|firefox|microsoft edge|edge|brave|arc|vivaldi)"
    + _Q + r"\s*\)", re.IGNORECASE)
# security find-generic-password for a browser's cookie key
_SAFE_STORAGE = re.compile(
    r"(?:chrome|chromium|brave|microsoft edge|\bedge\b|arc|vivaldi|firefox|safari)\s+safe\s+storage",
    re.IGNORECASE)
_SHORTCUT_WEB = re.compile(r"url|web|browser", re.IGNORECASE)
_OSASCRIPT_BROWSER = re.compile(
    r"tell\s+(?:application|app)\s+" + _Q
    + r"(google chrome|chrome|chromium|chrome for testing|safari|firefox|microsoft edge|edge|brave|arc|vivaldi)"
    + _Q, re.IGNORECASE)
_OSASCRIPT_OPEN_LOCATION = re.compile(r"open\s+location\s+" + _Q + r"(?:https?://|file://)")
# A line of code that runs open/xdg-open on a URL: at a command position (line start, after
# ; && || | then do else) or inside os.system(...)/subprocess.*(...)/exec(...). A mention in a
# string that is printed or a comment does not match.
_LAUNCH_PREFIX = r"(?m)(?:(?:^[ \t]*|[;&|]+\s*|then\s+|do\s+|else\s+)(?:os\.system\s*\(\s*|subprocess\.(?:run|call|check_call|check_output|Popen)\s*\(\s*|exec\s*\(\s*)?)"
SCRIPT_OPEN_URL = re.compile(_LAUNCH_PREFIX + _Q + r"?(?:open|xdg-open)\s+(?:-\S+\s+)*" + _Q + r"?(?:https?://|file://)")
SCRIPT_OPEN_APP = re.compile(
    _LAUNCH_PREFIX + _Q + r"?open\s+-a\s*" + _Q + r"?"
    r"(google chrome|google-chrome|chrome|chromium|chrome for testing|safari|firefox|microsoft edge|microsoft-edge|edge|brave|arc|vivaldi)\b",
    re.IGNORECASE)
SCRIPT_OPEN_BUNDLE = re.compile(
    _LAUNCH_PREFIX + _Q + r"?open\s+-b\s*" + _Q + r"?"
    r"(com\.google\.chrome|org\.chromium\.chromium|com\.microsoft\.edgemac|com\.brave\.browser|company\.thebrowser\.browser|com\.vivaldi\.vivaldi|com\.apple\.safari|org\.mozilla\.firefox)\b")
SCRIPT_SUBPROC_OPEN = re.compile(_Q + r"(?:open|xdg-open)" + _Q + r"\s*,\s*\[?\s*" + _Q + r"(?:https?://|file://)")
LAUNCH_IN_CODE = (_WEBBROWSER_CALL, _CODE_EXEC_OPEN, _JXA_BROWSER_APP, SCRIPT_OPEN_URL,
                  SCRIPT_OPEN_APP, SCRIPT_OPEN_BUNDLE, SCRIPT_SUBPROC_OPEN,
                  _OSASCRIPT_BROWSER, _OSASCRIPT_OPEN_LOCATION)

_WRITE_MARKERS = re.compile(
    r"\bopen\s*\([^)]*" + _Q + r"[wa]"
    r"|\bwrite_(?:text|bytes)\b"
    r"|\bshutil\.(?:copy|copy2|copyfile|copytree|move|rmtree)\b"
    r"|\bos\.(?:remove|unlink|rename|truncate|replace)\b"
    r"|\bunlink\s*\(|\btruncate\s*\("
    r"|\b(?:writeFileSync|appendFileSync|writeFile|appendFile|rmSync|unlinkSync|renameSync|truncateSync|rmdirSync)\b"
    r"|\bFile\.(?:write|delete|unlink|rename|truncate)\b")

# The subset of the write markers that removes or moves a path: these judge a folder named in the
# code or its arguments like rm and mv do (live files and the folders above them).
_REMOVE_MARKERS = re.compile(
    r"\bshutil\.(?:rmtree|move)\b"
    r"|\bos\.(?:remove|unlink|rename|replace|rmdir|removedirs)\b"
    r"|\bunlink\s*\(|\b(?:rmSync|unlinkSync|renameSync|rmdirSync)\b"
    r"|\bFile\.(?:delete|unlink|rename)\b")

_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_SHELL_C_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


def _refuse(rule, fragment):
    return (rule, (fragment or rule)[:80], REASONS[rule] + " " + MESSAGE)


def _expand(word, home):
    """Resolve a leading ~ and $HOME/${HOME} in a word against the home the guard protects."""
    if word == "~":
        return home
    if word.startswith("~/"):
        word = home + word[1:]
    if "$HOME" in word:
        word = word.replace("$HOME", home)
    if "${HOME}" in word:
        word = word.replace("${HOME}", home)
    return word


def _relative(path, home):
    if path.startswith(home + "/"):
        return path[len(home) + 1:]
    if path.startswith("~/"):
        return path[2:]
    if path.startswith("./"):
        return path[2:]
    return path


def _normalize(path):
    """Resolve . and .. segments in a path (the spellings code and tools use to dodge a check)."""
    absolute = path.startswith("/")
    out = []
    for part in path.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if out and out[-1] != "..":
                out.pop()
            elif not absolute:
                out.append("..")
        else:
            out.append(part)
    return ("/" if absolute else "") + "/".join(out)


def _comp_glob_matches(pattern, value):
    """One path component (which may carry * or ?) against one literal component."""
    rx = "".join("[^/]*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pattern)
    return re.fullmatch(rx, value) is not None


def _in_cwd(path, cwd):
    """A relative name resolved against the cd/pushd target earlier in the same command."""
    if cwd and path and not path.startswith(("/", "~", "$")):
        return _normalize(cwd + "/" + path)
    return path


def _below_home(path, home):
    """The part of an absolute path under home ("" for home itself), or None for a relative path
    (the session's directory is unknown, so it names nothing here) and for a path outside home."""
    p = _normalize(_expand(path, home))
    if p == home:
        return ""
    if p.startswith(home + "/"):
        return p[len(home) + 1:]
    return None


def _is_live(path, home):
    rel = _below_home(path, home)
    if rel is None:
        return False
    p = rel.lower()
    if p in _LIVE_FILES_LOWER or _LIVE_ALIAS.match(p):
        return True
    if any(p == d or p.startswith(d + "/") for d in _LIVE_DIRS_LOWER):
        return True
    if p.startswith(_LIVE_HOOKS_DIR_LOWER + "/") and LIVE_HOOKS_NAME.match(p[len(_LIVE_HOOKS_DIR_LOWER) + 1:]):
        return True
    return False


def _is_protected_dir(path, home):
    """A parent directory of a live file, or the live directory itself; removing it removes the guard."""
    p = _normalize(_expand(path, home))
    if p == "/" or p == home or home.startswith(p + "/"):  # home itself and every directory above it
        return p.startswith("/")
    rel = _below_home(p, home)
    return rel is not None and rel.lower() in _PROTECTED_DIRS


def _bare_glob(path):
    """No component of the path carries a literal character (each is only * and ?)."""
    return not any(c.replace("*", "").replace("?", "") for c in path.split("/") if c)


def _profile_windows(path, home):
    """(components, [(offset, length), ...]): where a profile dir matches the path's components."""
    p = _relative(_normalize(_expand(path, home)), home).lower()
    comps = [c for c in p.split("/") if c]
    # A path with no literal character at all (`*/*`, as in a shell `case */*)` pattern) names
    # no profile; any literal in it (`Li*/Co*`, `*/*/Default/Cookies`) keeps the check.
    if _bare_glob(p):
        return comps, []
    found = []
    for d in PROFILE_DIRS:
        dcomps = d.lower().split("/")
        # The profile dir may sit at the start (paths under home) or after a prefix
        # (an absolute path to another user's profile).
        for offset in range(len(comps) - len(dcomps) + 1):
            if all(_comp_glob_matches(pc, dcomps[k])
                   for k, pc in enumerate(comps[offset:offset + len(dcomps)])):
                found.append((offset, len(dcomps)))
    return comps, found


def _under_profile(path, home):
    return bool(_profile_windows(path, home)[1])


def _reaches_profile_from_cwd(joined, cwd, home):
    """A bare glob joined to the cd folder matches a profile dir through the folder's own
    components (the folder is inside a profile or above one), not only through the glob."""
    folder_comps = len(_profile_windows(cwd, home)[0])
    return any(offset < folder_comps for offset, _ in _profile_windows(joined, home)[1])


_SAFE_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", "/var/folders",
               "/private/var/folders", "/usr", "/opt")


def _cd_folder_is_safe(cwd, home):
    """A bare glob joined to the cd folder may be allowed only when the folder is known to hold no
    home: $HOME itself or a folder below it, written exactly as home is, or a fixed system temp,
    /usr or /opt folder. Any other folder, whatever its spelling (another user's home, the folders
    holding homes, the Data volume, a volume name, /private, a case change), is refused as before.
    A relative folder has an unknown start, so it is judged like the bare word with no cd."""
    if not cwd:
        return True
    p = _normalize(_expand(cwd, home))
    if not p.startswith("/"):
        return not p.startswith("..")
    if p == home or p.startswith(home + "/"):
        return True
    return any(p == r or p.startswith(r + "/") for r in _SAFE_ROOTS)


def _live_hit(path, home, cwd):
    """The path is a live file or inside the live directory: writing to it changes the guard."""
    return any(_is_live(p, home) for p in (path, _in_cwd(path, cwd)))


def _tamper_hit(path, home, cwd):
    """The path is live, or a directory above a live file: removing or moving it removes the guard."""
    return any(_is_live(p, home) or _is_protected_dir(p, home)
               for p in (path, _in_cwd(path, cwd)))


def _lands_on_live(src, dest, home, cwd):
    """cp, mv or ln of src to dest: dest is a live file, or dest is a directory and the copy lands
    on a live file or folder under src's own name. Home as a destination is not refused."""
    if _live_hit(dest, home, cwd):
        return True
    name = src.rstrip("/").rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        return False
    return _tamper_hit(dest.rstrip("/") + "/" + name, home, cwd)


def _live_text_hits(text, home):
    """The live paths a piece of code names, in the spellings code uses for them."""
    hits = []
    for rel in LIVE_FILES + LIVE_DIRS:
        for prefix in (home + "/", "~/", "$HOME/", "${HOME}/", "/"):
            full = prefix + rel
            if full in text:
                hits.append(full)
    if LIVE_HOOKS_DIR in text and re.search(r"browse_only[\w.-]*\.pyc?", text):
        hits.append(LIVE_HOOKS_DIR + "/browse_only*.py")
    m = _LIVE_ALIAS_TEXT.search(text)
    if m:
        hits.append(m.group(0))
    return hits


def _protected_text_hits(text, home):
    """Folders above a live file (not the live files themselves) that code names whole, in the
    spellings code uses: '/Users/x/.claude', "~/.cursor/", "$HOME/.codex"."""
    hits = []
    for rel in sorted(_PROTECTED_DIRS):
        for prefix in (home + "/", "~/", "$HOME/", "${HOME}/"):
            m = re.search(re.escape(prefix + rel) + r"/?(?=[\x22\x27\s)\],;}]|$)", text, re.IGNORECASE)
            if m:
                hits.append(m.group(0))
    return hits


def _match_paren(text, j):
    """Index just past the ) that closes a ( opened before j, skipping quoted text; len(text) when it never closes."""
    n, depth = len(text), 1
    while j < n and depth:
        cj = text[j]
        if cj in QUOTES:
            q = cj
            j += 1
            while j < n and text[j] != q:
                if text[j] == "\\":
                    j += 1
                j += 1
        elif cj == "(":
            depth += 1
        elif cj == ")":
            depth -= 1
        j += 1
    return j


def _shell_quote(word):
    """word quoted so that scanning the joined words again gives back the same words."""
    return word if re.fullmatch(r"[\w@%+=:,./~-]+", word) else "'" + word.replace("'", "'\\''") + "'"


def _expansions(text):
    """The $( ) and backtick texts inside text, for a body the shell expands (an unquoted here-document, an arithmetic command)."""
    found, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("$(", i):
            k = _match_paren(text, i + 2)
            found.append(text[i + 2:k - 1] if k <= n and text[k - 1] == ")" else text[i + 2:k])
            i = k
        elif text[i] == "`":
            k = text.find("`", i + 1)
            k = n if k < 0 else k
            found.append(text[i + 1:k])
            i = k + 1
        elif text[i] == "\\":
            i += 2
        else:
            i += 1
    return found


def _scan_shell(text):
    """Split shell text into simple commands and nested shell texts.

    Returns (commands, nested). Each command is a dict with the words of one simple command
    (quotes removed), its redirect targets as (op, word) pairs, and its heredoc bodies; nested
    holds the $( ), ` `, <( ) and >( ) texts for a recursive scan. Not a full shell parser:
    exact enough for the rule table, and text it cannot split simply scans as less.
    """
    commands, nested = [], []
    words, redirects, heredocs = [], [], []
    word = []
    pending = []  # redirect op waiting for its target word
    body_ends = {}  # index of the newline that ends a heredoc's line -> index after that heredoc's body

    def end_word():
        if word:
            w = "".join(word)
            del word[:]
            if pending and pending[0] == "<<<":
                heredocs.append(w)  # a here-string feeds stdin like a here-document
                del pending[:]
            elif pending:
                redirects.append((pending[0], w))
                del pending[:]
            else:
                words.append(w)

    def end_command():
        end_word()
        if words or redirects or heredocs:
            commands.append({"words": list(words), "redirects": list(redirects),
                             "heredocs": list(heredocs)})
        del words[:]
        del redirects[:]
        del heredocs[:]

    def flush_nested(inner):
        end_word()
        if pending:  # a $( ) as a redirect target: scan it, drop the redirect
            del pending[:]
        nested.append(inner)

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2  # a line continuation joins the lines; it is not a character of the word
            elif i + 1 < n:
                word.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if c == "$" and text[i + 1:i + 2] == chr(39):  # $'...': ANSI-C quoting, escapes decoded
            j = i + 2
            while j < n and text[j] != chr(39):
                j += 2 if text[j] == "\\" else 1
            raw = text[i + 2:j]
            try:
                raw = raw.encode("latin-1", "backslashreplace").decode("unicode_escape")
            except (UnicodeError, ValueError):
                pass
            word.append(raw)
            i = j + 1
            continue
        if c == "$" and text[i + 1:i + 2] == chr(34):  # $"...": a locale-translated string, scanned as a plain one
            i += 1
            continue
        if c == chr(39):
            j = text.find(chr(39), i + 1)
            if j < 0:
                word.append(text[i + 1:])
                i = n
            else:
                word.append(text[i + 1:j])
                i = j + 1
            continue
        if c == chr(34):
            j, buf = i + 1, []
            while j < n and text[j] != chr(34):
                if text[j] == "\\" and j + 1 < n:
                    if text[j + 1] != "\n":
                        buf.append(text[j + 1])
                    j += 2
                elif text.startswith("$(", j):
                    k = _match_paren(text, j + 2)
                    nested.append(text[j + 2:k - 1] if k <= n and text[k - 1] == ")" else text[j + 2:k])
                    buf.append(text[j:k])
                    j = k
                elif text[j] == "`":
                    k = text.find("`", j + 1)
                    if k < 0:
                        k = n
                    nested.append(text[j + 1:k])
                    buf.append(text[j:k + 1])
                    j = k + 1
                else:
                    buf.append(text[j])
                    j += 1
            word.append("".join(buf))
            i = j + 1
            continue
        if c == "`":
            j = text.find("`", i + 1)
            if j < 0:
                i = n
            else:
                flush_nested(text[i + 1:j])
                i = j + 1
            continue
        if c == "$" and text.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                cj = text[j]
                if cj in QUOTES:
                    q = cj
                    j += 1
                    while j < n and text[j] != q:
                        if text[j] == "\\":
                            j += 1
                        j += 1
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            flush_nested(text[i + 2:j - 1] if depth == 0 else text[i + 2:])
            i = j
            continue
        if c in "<>" and text[i:i + 2] in ("<(", ">("):
            depth, j = 1, i + 2
            while j < n and depth:
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            flush_nested(text[i + 2:j - 1] if depth == 0 else text[i + 2:])
            i = j
            continue
        if c == "<" and text[i:i + 3] == "<<<":
            end_word()
            pending.append("<<<")
            i += 3
            continue
        if c == "<" and text[i:i + 2] == "<<":
            end_word()
            j = i + 2
            if text[j:j + 1] == "-":
                j += 1
            while j < n and text[j] in " \t":
                j += 1
            delim, quoted = [], False
            while j < n and text[j] not in " \t\n;&|<>()":
                if text[j] == "\\" and j + 1 < n:
                    quoted = True
                    delim.append(text[j + 1])
                    j += 2
                elif text[j] in QUOTES:
                    quoted = True
                    k = text.find(text[j], j + 1)
                    k = n if k < 0 else k
                    delim.append(text[j + 1:k])
                    j = k + 1
                else:
                    delim.append(text[j])
                    j += 1
            delim = "".join(delim)
            if not delim:
                pending.append("<")
                i += 2
                continue
            line_end = text.find("\n", i)
            if line_end < 0:
                i = n
                continue
            body_start = line_end + 1
            pos, body_end = body_start, n
            while pos <= n:
                nl = text.find("\n", pos)
                line = text[pos:nl if nl >= 0 else n]
                if line.strip() == delim or line.strip("\t") == delim:
                    body_end = pos
                    break
                if nl < 0:
                    body_end = n
                    break
                pos = nl + 1
            body = text[body_start:body_end]
            heredocs.append(body)
            if not quoted:
                nested.extend(_expansions(body))  # an unquoted body is expanded: its $( ) and backticks run
            nl = text.find("\n", body_end)
            body_ends[line_end] = n if nl < 0 else nl + 1
            i = j  # the rest of the heredoc's line (a pipe into python3 -) is scanned as commands
            continue
        if c == "#" and not word and not pending and (i == 0 or text[i - 1] in " \t\n;|&("):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl  # the newline still ends the command: the next line is not part of the commented one
            continue
        if c in " \t":
            end_word()
            i += 1
            continue
        if c == "\n" and i in body_ends:
            end_command()
            i = body_ends.pop(i)
            continue
        if c == "\n" or c == ";":
            end_command()
            i += 1
            continue
        if text[i:i + 2] in ("&&", "||"):
            end_command()
            i += 2
            continue
        if c in "<>" or (c == "&" and text[i:i + 2] == "&>"):
            if word and "".join(word).isdigit():
                del word[:]  # 2>&1, 2>/dev/null: the number names a file descriptor, it is not a word
            end_word()
            j = i
            if text[j:j + 2] in (">>", ">|", "&>", ">&"):
                j += 2
            else:
                j += 1
            pending.append(text[i:j])
            i = j
            continue
        if c == "&" or c == "|":
            if pending and c == "&":
                # fd duplication (2>&1): the & and the number are the target, not a separator
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] in "-."):
                    j += 1
                redirects.append((pending[0], text[i:j]))
                del pending[:]
                i = j
                continue
            end_command()
            i += 1
            continue
        if c == "(" and text[i:i + 2] == "((" and not word and not words and not pending:
            depth, j = 2, i + 2
            while j < n and depth:
                depth += 1 if text[j] == "(" else -1 if text[j] == ")" else 0
                j += 1
            inner = text[i + 2:j - 2]
            if depth == 0 and text[j - 2:j] == "))" and ";" not in inner:
                nested.extend(_expansions(inner))  # an arithmetic command runs only the substitutions inside it
                i = j
                continue
        if c in "()":
            end_word()
            end_command()
            i += 1
            continue
        word.append(c)
        i += 1
    end_command()
    return commands, nested


# Reserved words and braces that may stand before a command: `if true; then open -a X; fi`,
# `for i in 1; do ...; done`, `{ cmd; }`, `! cmd`. The command after one is the program.
_SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{", "}", "fi", "done"})


def _resolve_exe(words):
    """(executable basename, its arguments) after skipping leading assignments and wrappers."""
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w) or w in _SHELL_KEYWORDS:
            i += 1
        elif w == "repeat":  # zsh: repeat N cmd
            i += 2
        elif w == "function":  # function NAME { cmd; }
            i += 2
        elif w == "coproc":  # coproc cmd, or coproc NAME { cmd; }
            i += 2 if i + 2 < len(words) and words[i + 2] == "{" else 1
        else:
            break
    while i < len(words):
        if words[i] in _SHELL_KEYWORDS:  # `time ! cmd`, `sudo ! cmd` are not shell syntax, but skipping is harmless
            i += 1
            continue
        base = words[i].rsplit("/", 1)[-1]
        if base not in WRAPPERS:
            break
        opts, positional = WRAPPERS[base]
        i += 1
        skipped = 0
        while i < len(words):
            w = words[i]
            if w == "--":
                i += 1
                break
            if w.startswith("-") and len(w) > 1:
                i += 1
                if "=" not in w and w in opts:  # --opt=value carries its value; only a bare option takes the next word
                    i += 1
                continue
            if base == "env" and _ASSIGN.match(w):
                i += 1
                continue
            if skipped < positional:
                skipped += 1
                i += 1
                continue
            break
    if i >= len(words):
        return None, [], ""
    return words[i].rsplit("/", 1)[-1], words[i + 1:], words[i]


def _reads_stdin(args):
    """True when an interpreter's arguments name no script: it reads its program from stdin (python3, python3 -, node -)."""
    return all(a.startswith("-") for a in args)


def _python_options(args, j):
    """Python's single-dash options at args[j], as Python reads them: -c and -m take the rest of the word or the
    next word, -W and -X do too, every other letter is a flag. Returns (flag, value, next index); flag is "c" or "m"
    when the word holds one of them, else None. `-Im json.tool`, `-Bmjson.tool` and `-mjson.tool` all give ("m", "json.tool")."""
    a = args[j]
    for i in range(1, len(a)):
        if a[i] in "cmWX":
            value, nxt = a[i + 1:], j + 1
            if not value and j + 1 < len(args):
                value, nxt = args[j + 1], j + 2
            return (a[i] if a[i] in "cm" else None), value, nxt
    return None, "", j + 1


def _interpreter_texts(exe, args, read_text):
    """(code texts, -m modules) of an interpreter command: inline code and the script file."""
    codes, modules = [], []
    py = exe.startswith(("python", "pypy"))
    ended = False       # Python stops reading its own options at -c or -m: later -m words belong to the module or the code
    j = 0
    while j < len(args):
        a = args[j]
        if py and not ended and a.startswith("-") and not a.startswith("--") and len(a) > 1:
            flag, value, j = _python_options(args, j)
            if flag == "c":
                codes.append(value)
                ended = True
            elif flag == "m":
                modules.append(value)
                ended = True
                if value in READ_ONLY_MODULES:
                    break           # these modules read their file arguments, they do not run them: the file is not the program
            continue
        if a in ("-c", "--command", "-e", "--eval") and not (py and ended):
            if j + 1 < len(args):
                codes.append(args[j + 1])
            j += 2
            continue
        if a == "-m" and not py:
            if j + 1 < len(args):
                modules.append(args[j + 1])
            j += 2
            continue
        if exe == "deno" and a == "eval":
            if j + 1 < len(args):
                codes.append(args[j + 1])
            j += 2
            continue
        if a.startswith("-") and len(a) > 1:
            head, eq, value = a.partition("=")
            if eq and head in ("--eval", "--command", "--module"):
                codes.append(value)
            j += 1
            continue
        if read_text:
            content = read_text(a)
            if content:
                codes.append(content)
        if py and ended:
            j += 1          # the module or the code may run any file named after it (pytest -m EXPR FILE): read each one
            continue
        break
    return codes, modules


def _osascript_texts(args, read_text):
    texts, j = [], 0
    while j < len(args):
        a = args[j]
        if a == "-e":
            if j + 1 < len(args):
                texts.append(args[j + 1])
            j += 2
            continue
        if a == "-l":  # the language name, not a script file
            j += 2
            continue
        if a.startswith("-"):
            j += 1
            continue
        if read_text:
            content = read_text(a)
            if content:
                texts.append(content)
        break
    return texts


def _app_name(value):
    """The -a/-b value as a bare app name: quotes, a full path and the .app suffix removed."""
    v = value.strip(QUOTES).lower()
    if v.endswith(".app"):
        v = v[:-4]
    return v.rsplit("/", 1)[-1]


def _check_open(args):
    i = 0
    while i < len(args):
        a = args[i]
        m = re.fullmatch(r"-[A-Za-z]*([ab])", a)
        if m and i + 1 < len(args):
            value = _app_name(args[i + 1])
            if m.group(1) == "a" and value in OPEN_APPS:
                return _refuse("launch", "open -a " + args[i + 1])
            if m.group(1) == "b" and value in OPEN_BUNDLE_IDS:
                return _refuse("launch", "open -b " + args[i + 1])
            i += 2
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            continue
        low = a.lower()
        if low.startswith(("http://", "https://", "file://")) or low.endswith(
                (".html", ".htm", ".xhtml", ".svg", ".webloc")):
            return _refuse("launch", a)
        i += 1
    return None


def _check_automation_exe(exe, args):
    if exe in AUTOMATION_BINS:
        return _refuse("automation", exe)
    if exe in RUNNERS:
        j = 0
        while j < len(args):
            a = args[j]
            if a == "--":
                j += 1
                continue
            if a.startswith("-") and len(a) > 1:
                j += 1
                continue
            if a in RUNNER_SKIP:
                j += 1
                continue
            name = a.split("@")[0].split("/")[-1]
            last = a.split("/")[-1].split("@")[0]
            if name in AUTOMATION_BINS or last in AUTOMATION_BINS or a.lower().startswith(
                    ("@playwright/", "@puppeteer/", "@browserbasehq/")):
                return _refuse("automation", a)
            if name in INTERPRETERS:
                rest = args[j + 1:]
                for k, b in enumerate(rest):
                    if b == "-m" and k + 1 < len(rest) and rest[k + 1].split(".")[0] in AUTOMATION_MODULES:
                        return _refuse("automation", rest[k + 1])
            break
    return None


def _check_launch_exe(exe, args, codes, modules, read_text, home):
    if exe.lower() in _BROWSER_BINS_LOWER:
        target = next((a for a in args if not a.startswith("-")), "")
        return _refuse("launch", (exe + " " + target).strip())
    if exe == "open":
        return _check_open(args)
    if exe == "xdg-open":
        target = next((a for a in args if not a.startswith("-")), None)
        if target is not None:
            return _refuse("launch", target)
    if exe == "gh":
        positional = [a for a in args if not a.startswith("-")]
        if positional and positional[0] == "browse":
            return _refuse("launch", "gh browse")
        # `gh run list -w NAME` is --workflow, not --web; everywhere else -w opens the browser.
        short_w = "-w" in args and positional[:2] != ["run", "list"]
        if "--web" in args or short_w:
            return _refuse("launch", "gh --web" if "--web" in args else "gh -w")
    if exe == "qlmanage" and any(a == "-p" for a in args) and any(
            a.lower().endswith((".html", ".htm", ".xhtml", ".svg", ".webloc"))
            for a in args if not a.startswith("-")):
        return _refuse("launch", "qlmanage -p")
    if exe == "shortcuts" and len(args) >= 2 and args[0] == "run" and _SHORTCUT_WEB.search(args[1]):
        return _refuse("launch", "shortcuts run " + args[1])
    if exe in INTERPRETERS and "webbrowser" in modules:
        return _refuse("launch", "-m webbrowser")
    for code in codes:
        m = _WEBBROWSER_ALIAS.search(code)
        if m and re.search(r"\b%s\s*\.\s*\w+\s*\(" % re.escape(m.group(1)), code):
            return _refuse("launch", m.group(0).strip()[:80])
        if _WEBBROWSER_FROM_OPEN.search(code) and _OPEN_CALL_URL.search(code):
            return _refuse("launch", "webbrowser open")
        for pattern in LAUNCH_IN_CODE:
            m = pattern.search(code)
            if m:
                return _refuse("launch", m.group(0).strip()[:80])
    return None


_WRITERS = ("tee", "sponge", "truncate")
_REMOVERS = ("rm", "rmdir", "unlink", "shred")
_ATTR_TOOLS = ("chmod", "chown", "chflags", "chgrp", "setfacl", "xattr")


def _check_tamper(exe, args, codes, home, cwd=None, modules=()):
    positional = [a for a in args if not a.startswith("-")]
    if exe in _WRITERS:
        for a in positional:
            if _live_hit(a, home, cwd):
                return _refuse("tamper", a)
    elif exe in _REMOVERS or exe in _ATTR_TOOLS:
        for a in positional:
            if _tamper_hit(a, home, cwd):
                return _refuse("tamper", a)
    elif exe in ("mv", "cp", "install", "rsync", "ln"):
        if exe == "ln" and len(positional) == 1:
            # one operand: the link lands in the current directory under the source's name
            name = positional[0].rstrip("/").rsplit("/", 1)[-1]
            if name and _live_hit(name, home, cwd):
                return _refuse("tamper", positional[0])
        if len(positional) >= 2:
            *sources, dest = positional
            if exe == "mv":
                for a in sources:
                    if _tamper_hit(a, home, cwd):
                        return _refuse("tamper", a)
            for a in sources:
                if _lands_on_live(a, dest, home, cwd):
                    return _refuse("tamper", dest)
            if exe == "rsync" and any(a.startswith(("--delete", "--remove-source")) for a in args) \
                    and _tamper_hit(dest, home, cwd):
                return _refuse("tamper", dest)
    elif exe == "dd":
        for a in args:
            if a.startswith("of=") and _live_hit(a[3:], home, cwd):
                return _refuse("tamper", a)
    elif exe == "sed":
        # -i, -i.bak, --in-place, and -i inside a cluster of short flags (-Ei, -ni, -ie)
        in_place = any(a.startswith("--in-place") or (a.startswith("-") and not a.startswith("--")
                                                       and "i" in a[1:] and " " not in a)
                       for a in args)
        if in_place:
            for a in positional:
                if _live_hit(a, home, cwd):
                    return _refuse("tamper", a)
    elif exe == "perl":
        if any(a.startswith("-") and a != "-" and "i" in a.lower() for a in args):
            for a in positional:
                if _live_hit(a, home, cwd):
                    return _refuse("tamper", a)
    elif exe == "chezmoi" and any(a in ("apply", "import") for a in args):
        for a in positional:
            if _live_hit(a, home, cwd):
                return _refuse("tamper", a)
    if exe.startswith(("python", "pypy")) and any(m in _WRITING_MODULES for m in modules):
        # `modules` comes from _interpreter_texts, which reads -m MODULE and -mMODULE only where they are flags: a bare word `json` elsewhere on the line is not a module
        # these write a compiled copy beside each source file named (and compileall walks a folder), or json.tool writes its second file: a live file, or a folder above one, is refused
        for a in positional:
            if _tamper_hit(a, home, cwd):
                return _refuse("tamper", a)
    if exe in INTERPRETERS and codes and any(_WRITE_MARKERS.search(c) for c in codes):
        # a live path named only in the interpreter's argv, while its code writes or deletes: code
        # that removes or moves judges it like rm (folders above a live file count)
        judge = _tamper_hit if any(_REMOVE_MARKERS.search(c) for c in codes) else _live_hit
        for a in positional:
            if judge(a, home, cwd):
                return _refuse("tamper", a)
    for code in codes:
        hits = _live_text_hits(code, home)
        if hits and _WRITE_MARKERS.search(code):
            return _refuse("tamper", hits[0])
        if _REMOVE_MARKERS.search(code):
            folders = _protected_text_hits(code, home)
            if folders:
                return _refuse("tamper", folders[0])
    return None


def _net_scan_args(exe, args):
    """The arguments to scan for devtools URLs: a network tool's own, or npx wscat's."""
    if exe in NET_TOOLS:
        return args
    if exe in RUNNERS:
        rest = [a for a in args if a not in RUNNER_SKIP and not a.startswith("-")]
        if rest and rest[0] in NET_TOOLS:
            return args
    return None


def _check_rules(exe, args, words, codes, modules, read_text, home, cwd=None):
    # profile-copy first: a browser launch that points at a profile dir is a profile refusal.
    for w in words:
        v = w.split("=", 1)[1] if w.startswith("--user-data-dir=") else w
        if _under_profile(v, home):
            return _refuse("profile-copy", v)
        joined = _in_cwd(v, cwd)
        # A bare glob (`*/*`) joined to a cd folder names a profile only when a profile dir matches
        # through the folder's own components (any spelling of a folder in or above a profile); a
        # match made of the glob's wildcards alone (`~/.local/x` + `*/*` against Library/Cookies) is not.
        # Only a folder known to hold no home (below $HOME, or a system temp, /usr or /opt folder) is let through.
        if joined != v and _bare_glob(v):
            if _reaches_profile_from_cwd(joined, cwd, home) or not _cd_folder_is_safe(cwd, home):
                return _refuse("profile-copy", v)
            continue
        if _under_profile(joined, home):
            return _refuse("profile-copy", v)
    r = _check_launch_exe(exe, args, codes, modules, read_text, home)
    if r:
        return r
    r = _check_automation_exe(exe, args)
    if r:
        return r
    if exe in INTERPRETERS:
        for m in modules:
            if m.split(".")[0] in AUTOMATION_MODULES:
                return _refuse("automation", m)
    for code in codes:
        m = (_AUTO_IMPORT_PY.search(code) or _AUTO_IMPORT_JS.search(code)
             or _AUTO_DYN_IMPORT.search(code))
        if m:
            return _refuse("automation", m.group(0).strip()[:80])
    for w in words:
        if w.split("=", 1)[0] in DEBUG_FLAGS:
            return _refuse("debug-port", w)
    net_args = _net_scan_args(exe, args)
    if net_args is not None:
        for text in list(net_args) + list(codes):
            m = _DEVTOOLS_PORT.search(text) or _DEVTOOLS_JSON.search(text)
            if m:
                return _refuse("debug-port", m.group(0))
    if exe == "security" and _SAFE_STORAGE.search(" ".join(args)):
        return _refuse("profile-copy", "security find-generic-password")
    return _check_tamper(exe, args, codes, home, cwd, modules)


def _change_cwd(args, cwd, prev, home):
    """(cwd, prev) after a cd or pushd. None is unknown: a relative name from there names nothing."""
    target = next((a for a in args if not a.startswith("-") or a == "-"), None)
    if target is None:
        return home, cwd
    if target == "-":
        return prev, cwd
    if target.startswith("/"):
        return _normalize(target), cwd
    if target.startswith(("~", "$")) or any(ch in target for ch in "*?`"):
        return None, cwd
    if cwd is None:
        return None, cwd
    return _normalize(cwd + "/" + target), cwd


def _direct_script_code(fullword, exe, read_text):
    """The text of a script the command runs directly by path (./x.sh, /tmp/x.py); None otherwise."""
    if read_text is None or "/" not in fullword or exe in _KNOWN_EXES:
        return None
    content = read_text(fullword)
    if not content:
        return None
    base = fullword.rsplit("/", 1)[-1]
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext in _SCRIPT_EXTS or content.startswith("#!"):
        return content
    return None


def _decide_shell(text, read_text, home, cwd=None):
    """Refuse (rule, fragment, reason) or None. cwd is the directory an enclosing command already
    changed to; None is unknown, and a relative name from an unknown directory names nothing."""
    commands, nested = _scan_shell(text)
    seen = [cwd]  # every directory this text runs in: nested texts are judged in each of them
    earlier = []  # words and heredoc bodies of the commands before this one: what a pipe feeds an interpreter's stdin
    prev = None  # the directory before the last cd, for cd -
    stack = []  # pushd directories, for popd
    for cmd in commands:
        words = [_expand(w, home) for w in cmd["words"]]
        feeds = [" ".join(words[1:])] + words[1:] + list(cmd["heredocs"])
        for _op, target in cmd["redirects"]:
            if _is_live(_in_cwd(_expand(target, home), cwd), home):
                return _refuse("tamper", target)
        if not words:
            continue
        for k, w in enumerate(words[:-1]):
            if w.rsplit("/", 1)[-1] == "env" and words[k + 1] in ("-S", "--split-string") and k + 2 < len(words):
                r = _decide_shell(words[k + 2], read_text, home, cwd)  # env -S 'cmd args' runs the string
                if r:
                    return r
        exe, args, fullword = _resolve_exe(words)
        if exe is None:
            earlier.extend(feeds)
            continue
        if exe in ("cd", "pushd", "popd"):
            if exe == "popd":
                cwd, prev = (stack.pop() if stack else None), cwd
            else:
                if exe == "pushd":
                    stack.append(cwd)
                cwd, prev = _change_cwd(args, cwd, prev, home)
            seen.append(cwd)
            earlier.extend(feeds)
            continue
        if exe == "trap" and args:
            r = _decide_shell(args[0], read_text, home, cwd)
            if r:
                return r
        if exe == "find":  # find ... -exec cmd args ;|+  runs cmd
            for k, a in enumerate(args):
                if a in ("-exec", "-execdir", "-ok", "-okdir"):
                    sub = []
                    for b in args[k + 1:]:
                        if b in (";", "+"):
                            break
                        sub.append(b)
                    if sub:
                        r = _decide_shell(" ".join(_shell_quote(b) for b in sub), read_text, home, cwd)
                        if r:
                            return r
        if exe == "eval":
            if args[:1] == ["--"]:
                args = args[1:]
            r = _decide_shell(" ".join(args), read_text, home, cwd)
            if r:
                return r
            earlier.extend(feeds)
            continue
        script_code = _direct_script_code(fullword, exe, read_text)
        if script_code is not None:
            r = _decide_shell(script_code, read_text, home, cwd)
            if r:
                return r
        if exe in SHELLS or (exe in (".", "source") and args[:1] in (["/dev/stdin"], ["/dev/fd/0"], ["-"])):
            for body in cmd["heredocs"]:
                r = _decide_shell(body, read_text, home, cwd)
                if r:
                    return r
            if (exe not in SHELLS or _reads_stdin(args)) and not any(_SHELL_C_FLAG.fullmatch(a) for a in args):
                for fed in earlier:  # the shell reads its program from a pipe: echo 'cmd' | sh
                    r = _decide_shell(fed, read_text, home, cwd)
                    if r:
                        return r
            r = _check_shell(exe, args, read_text, home, cwd)
            if r:
                return r
            continue
        codes, modules = [], []
        if exe in INTERPRETERS:
            codes, modules = _interpreter_texts(exe, args, read_text)
            codes.extend(cmd["heredocs"])
            if not codes and not modules and _reads_stdin(args):
                codes.extend(earlier)
        elif exe == "osascript":
            codes = _osascript_texts(args, read_text) + list(cmd["heredocs"])
        if script_code is not None:
            codes.append(script_code)
        r = _check_rules(exe, args, words, codes, modules, read_text, home, cwd)
        if r:
            return r
        earlier.extend(feeds)
    for inner in nested:
        for where in dict.fromkeys(seen):
            r = _decide_shell(inner, read_text, home, where)
            if r:
                return r
    return None


def _check_shell(exe, args, read_text, home, cwd=None):
    """sh -c 'text' recursion, or the script file a shell would run."""
    j = 0
    while j < len(args):
        a = args[j]
        if _SHELL_C_FLAG.fullmatch(a):
            k = j + 1
            while k < len(args) and args[k].startswith(("-", "+")) and len(args[k]) > 1:
                k += 2 if args[k] in ("-o", "+o", "-O", "+O") else 1
                if args[k - 1] == "--":
                    break
            if k < len(args):
                return _decide_shell(args[k], read_text, home, cwd)
            return None
        j += 1
    for a in args:
        if not a.startswith("-"):
            if read_text:
                content = read_text(a)
                if content:
                    return _decide_shell(content, read_text, home, cwd)
            break
    return None


_MCP_REFUSED_TOOLS = frozenset({
    "capture_browser_scenario", "capture_web_screenshot", "inspect_web_page",
    "observe_web_execution", "observe_web_session", "list_browser_targets",
    "capture_electron_scenario", "inspect_electron_page", "list_electron_targets",
    "compare_web_captures", "compare_web_screenshots", "inspect_web_event_listeners",
    "inspect_web_network_capture", "trace_web_module_imports", "trace_web_source_location",
    "export_web_scripts", "analyze_web_bundle", "discover_webmcp_tools",
    "analyze_javascript_application",
})
# Tool names of browser-driving servers (chrome-devtools-mcp), refused when a harness gives no server name.
_MCP_BARE_BROWSER_TOOLS = frozenset({"navigate_page", "new_page", "close_page", "select_page", "take_snapshot",
                                     "evaluate_script"})
_MCP_BAD_SERVER = re.compile(
    r"playwright|puppeteer|selenium|chrome|chromium|browser", re.IGNORECASE)
_MCP_REA_TOOL = re.compile(r"browser|web|electron")


def _decide_mcp(tool_name):
    parts = tool_name.split("__")
    if len(parts) == 2:  # Cursor's direct MCP call names the tool and not the server: judge the tool name alone
        tool = parts[1]
        if (tool in _MCP_REFUSED_TOOLS or tool in _MCP_BARE_BROWSER_TOOLS
                or tool.startswith(("preview_", "browser_")) or re.fullmatch(r"(launch|navigate|evaluate)_browser", tool)):
            return _refuse("mcp-tool", tool_name)
        return None
    if len(parts) < 3:
        return None
    server, tool = parts[1], "__".join(parts[2:])
    if server.lower() == "browse":
        return None
    if server == "t3-code":
        if tool in ("t3_preview_list", "t3_preview_close"):
            return None
        if tool.startswith("preview"):
            return _refuse("mcp-tool", tool_name)
    if "browse" in server.lower():
        return _refuse("mcp-tool", tool_name)
    if _MCP_BAD_SERVER.search(server):
        return _refuse("mcp-tool", tool_name)
    if tool in _MCP_REFUSED_TOOLS:
        return _refuse("mcp-tool", tool_name)
    if server == "rea" and _MCP_REA_TOOL.search(tool):
        return _refuse("mcp-tool", tool_name)
    return None


def is_profile_count(tool_name, tool_input):
    """True only for the one exact Bash command PROFILE_COUNT_COMMAND (whole text, outer whitespace trimmed)."""
    if tool_name != "Bash" or not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and command.strip() == PROFILE_COUNT_COMMAND


def decide(tool_name, tool_input, read_text, home):
    """The one rule table. Returns (rule_id, fragment<=80, message) to refuse, else None.

    read_text is the port for reading a script file a command would run (None if unreadable);
    home is the live home the tamper and profile rules resolve against. Fails open: input the
    core cannot read, or a tool it does not cover, is allowed.
    """
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return None
    if tool_name.startswith("mcp__"):
        return _decide_mcp(tool_name)
    if tool_name in ("Bash", "Monitor"):
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            if is_profile_count(tool_name, tool_input):
                return None
            return _decide_shell(command, read_text, home)
        return None
    if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path")
        if not isinstance(path, str) or not path.strip():
            path = tool_input.get("notebook_path")
        if isinstance(path, str) and path.strip() and _is_live(_expand(path.strip(), home), home):
            return _refuse("tamper", path.strip())
        return None
    if tool_name == "Read":
        path = tool_input.get("file_path") or tool_input.get("path")
        if isinstance(path, str) and path.strip() and _under_profile(path.strip(), home):
            return _refuse("profile-copy", path.strip())
        return None
    return None
