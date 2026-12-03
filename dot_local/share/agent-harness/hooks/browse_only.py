"""Browse-only guard core: the one rule table that decides allow or refuse.

Michael's rule (ask #1536): agents on this Mac open or act on a web page only through Browse
(the browse MCP server and extension, which drive the agent Chrome). This module is the pure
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
                  a Chromium-family browser binary; `open` with -a/-b naming a browser, with an
                  http(s) or file:// URL, or with a .html/.htm/.xhtml/.svg target; xdg-open;
                  osascript telling a browser application or calling open location; python
                  -m webbrowser; gh browse and gh --web|-w; and the same launch shapes inside
                  code the command runs (webbrowser.open, open/xdg-open on a URL or browser app).
    automation    Playwright, Puppeteer, Selenium, chromedriver, geckodriver, browser-harness,
                  browser_use, stagehand, chrome-devtools-mcp: run as a command (npx playwright),
                  or imported by inline code (-c/-e, a heredoc) or a script file the command runs.
    debug-port    a call to a Chrome DevTools debugging port: --remote-debugging-port/pipe on any
                  command; a loopback :9333 URL, or a loopback /json/version|list|new|activate or
                  /devtools/ URL on any port, in the arguments or code of a network tool or
                  interpreter (curl, wget, websocat, nc, python, node, bun, deno, ruby, perl).
    profile-copy  reading or copying browser cookies, logins or profiles: any path under a
                  Chromium-family profile directory (Chrome, Chromium, BraveSoftware, Microsoft
                  Edge under ~/Library/Application Support, ~/.config/google-chrome,
                  ~/.config/chromium, ~/.local/share/agent-chrome-profile), --user-data-dir
                  pointing at one, or the Read tool reading one.
    mcp-tool      browser-driving MCP tools: mcp__t3-code__preview_* (t3_preview_list and
                  t3_preview_close excepted), the rea server's browser/web/Electron tools, the
                  exact rea tool names listed below, and any server whose name contains
                  playwright, puppeteer, selenium, chrome, chromium or browser except exactly
                  browse. mcp__browse__* is always allowed.
    tamper        an agent action that would remove or rewrite the live guard, its hook files or
                  the settings that hold its hook entry: Write/Edit/MultiEdit/NotebookEdit of
                  them, or a shell write (redirect, tee, sed -i, mv, cp onto, rm, truncate,
                  ln, or an interpreter writing) under them. The chezmoi source and the repo
                  clone are not live and stay allowed.

Allowed by exact executable name, per the owner's picks: agent-chrome, browse, shx-note-image,
mmdc and the splunk-search helper. No allowlist mechanism is needed: no rule matches them.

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
    "Agents use only Browse for web pages. Run `browse status`; if it is down run `agent-chrome`, "
    "then `browse status`; if it is still down, stop and tell your lead."
)

REASONS = {
    "launch": "Launching a browser or opening a web page outside Browse is refused.",
    "automation": "Browser automation tools (Playwright, Puppeteer, Selenium and friends) are refused.",
    "debug-port": "Calls to a Chrome DevTools debugging port are refused.",
    "profile-copy": "Reading or copying browser cookies, logins or profiles is refused.",
    "mcp-tool": "Browser-driving MCP tools are refused.",
    "tamper": "Editing or removing the live browse-only guard, its hook files or their settings is refused.",
}

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})

# wrapper -> (options that take a value, positional arguments to skip before the command)
WRAPPERS = {
    "env": ({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}, 0),
    "sudo": ({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group",
              "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
              "--close-from", "--command-timeout"}, 0),
    "doas": ({"-u", "-C"}, 0),
    "command": (set(), 0), "exec": ({"-a"}, 0), "nohup": (set(), 0), "builtin": (set(), 0),
    "nice": ({"-n", "--adjustment"}, 0), "ionice": ({"-c", "-n", "-p"}, 0),
    "time": ({"-f", "-o", "-p"}, 0), "timeout": ({"-s", "-k", "--signal", "--kill-after"}, 1),
    "stdbuf": ({"-i", "-o", "-e"}, 0), "setsid": ({"-w", "-c"}, 0),
    "caffeinate": ({"-t", "-w", "-d", "-i", "-s", "-u"}, 0),
    "xargs": ({"-n", "-I", "-P", "-L", "-d", "-s", "-E", "-a", "-J", "-R", "-S", "--max-args",
               "--max-procs", "--delimiter", "--max-lines", "--arg-file", "--eof", "--max-chars"}, 0),
}

INTERPRETERS = frozenset({"python", "python2", "python3", "pypy", "pypy3",
                          "node", "nodejs", "bun", "deno", "ruby", "perl"})

# npx/bunx X, pnpm/yarn dlx X, npm exec X
RUNNERS = frozenset({"npx", "bunx", "pnpm", "yarn", "npm"})
RUNNER_SKIP = frozenset({"dlx", "exec"})

AUTOMATION_BINS = frozenset({"playwright", "puppeteer", "selenium", "selenium-webdriver",
                             "pyppeteer", "chromedriver", "geckodriver", "browser-harness",
                             "browser_use", "stagehand", "chrome-devtools-mcp", "webdriver"})

BROWSER_BINS = frozenset({
    "chrome", "Chrome", "google-chrome", "google-chrome-stable", "google-chrome-beta",
    "google-chrome-unstable", "chromium", "chromium-browser", "chrome-headless-shell",
    "chrome-for-testing", "Chrome for Testing", "Google Chrome", "Google Chrome for Testing",
    "microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta", "Microsoft Edge",
    "brave", "brave-browser", "Brave", "vivaldi", "vivaldi-stable", "Vivaldi", "arc", "Arc",
})

OPEN_APPS = frozenset({"chrome", "google chrome", "google-chrome", "chromium",
                       "chrome for testing", "chrome headless", "chrome-headless-shell",
                       "edge", "microsoft edge", "microsoft-edge", "brave", "brave browser",
                       "arc", "vivaldi", "safari", "firefox", "firefox developer edition"})

OPEN_BUNDLE_IDS = frozenset({"com.google.chrome", "org.chromium.chromium", "com.microsoft.edgemac",
                             "com.brave.browser", "company.thebrowser.browser", "com.vivaldi.vivaldi",
                             "com.apple.safari", "org.mozilla.firefox"})

NET_TOOLS = frozenset({"curl", "wget", "websocat", "nc", "ncat", "netcat", "http", "https",
                       "python", "python2", "python3", "pypy", "pypy3",
                       "node", "nodejs", "bun", "deno", "ruby", "perl"})

# Chromium-family profile directories under the home; any path inside one is cookies or profile.
PROFILE_DIRS = (
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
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
    ".gemini/config/hooks.json",
)
LIVE_DIRS = (".pi/agent/extensions/browse-only",)
LIVE_HOOKS_DIR = ".local/share/agent-harness/hooks"
LIVE_HOOKS_NAME = re.compile(r"browse_only.+\.py$|browse_only\.py$")

_DEVTOOLS_PORT = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0):9333(?:\D|$)")
_DEVTOOLS_JSON = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\]):\d+/(?:json/(?:version|list|new|activate)|devtools/)")
DEBUG_FLAGS = ("--remote-debugging-port", "--remote-debugging-pipe")

_Q = r"[\x22\x27]"  # either quote character, as a regex class
_AUTO_IMPORT_PY = re.compile(
    r"(?m)^\s*(?:import|from)\s+(playwright|selenium|pyppeteer|browser_use|browser_harness|stagehand)\b")
_AUTO_IMPORT_JS = re.compile(
    r"(?:require\s*\(\s*|import\s*\(\s*|from\s+|import\s+)" + _Q + r"[^\x22\x27]*\b"
    r"(playwright|puppeteer|selenium|stagehand|browser-harness|chrome-devtools-mcp|webdriver)"
    r"[^\x22\x27]*" + _Q)

_WEBBROWSER_CALL = re.compile(r"\bwebbrowser\.open\s*\(")
_OSASCRIPT_BROWSER = re.compile(
    r"tell\s+(?:application|app)\s+" + _Q
    + r"(google chrome|chrome|chromium|chrome for testing|safari|firefox|microsoft edge|edge|brave|arc|vivaldi)"
    + _Q, re.IGNORECASE)
_OSASCRIPT_OPEN_LOCATION = re.compile(r"open\s+location\s+" + _Q + r"(?:https?://|file://)")
# A line of code that runs open/xdg-open on a URL: at a command position (line start, after
# ; && || | then do else) or inside os.system(...)/subprocess.*(...)/exec(...). A mention in a
# string that is printed or a comment does not match.
_LAUNCH_PREFIX = r"(?m)(?:(?:^|[;&|]+\s*|then\s+|do\s+|else\s+)(?:os\.system\s*\(\s*|subprocess\.(?:run|call|check_call|check_output|Popen)\s*\(\s*|exec\s*\(\s*)?)"
SCRIPT_OPEN_URL = re.compile(_LAUNCH_PREFIX + _Q + r"?(?:open|xdg-open)\s+(?:-\S+\s+)*" + _Q + r"?(?:https?://|file://)")
SCRIPT_OPEN_APP = re.compile(
    _LAUNCH_PREFIX + _Q + r"?open\s+-a\s*" + _Q + r"?"
    r"(google chrome|google-chrome|chrome|chromium|chrome for testing|safari|firefox|microsoft edge|microsoft-edge|edge|brave|arc|vivaldi)\b",
    re.IGNORECASE)
SCRIPT_OPEN_BUNDLE = re.compile(
    _LAUNCH_PREFIX + _Q + r"?open\s+-b\s*" + _Q + r"?"
    r"(com\.google\.chrome|org\.chromium\.chromium|com\.microsoft\.edgemac|com\.brave\.browser|company\.thebrowser\.browser|com\.vivaldi\.vivaldi|com\.apple\.safari|org\.mozilla\.firefox)\b")
SCRIPT_SUBPROC_OPEN = re.compile(_Q + r"(?:open|xdg-open)" + _Q + r"\s*,\s*" + _Q + r"(?:https?://|file://)")
LAUNCH_IN_CODE = (_WEBBROWSER_CALL, SCRIPT_OPEN_URL, SCRIPT_OPEN_APP, SCRIPT_OPEN_BUNDLE,
                  SCRIPT_SUBPROC_OPEN, _OSASCRIPT_BROWSER, _OSASCRIPT_OPEN_LOCATION)

_WRITE_MARKERS = re.compile(
    r"\bopen\s*\([^)]*" + _Q + r"[wa]"
    r"|\bwrite_(?:text|bytes)\b"
    r"|\bshutil\.(?:copy|copy2|copyfile|copytree|move|rmtree)\b"
    r"|\bos\.(?:remove|unlink|rename|truncate|replace)\b"
    r"|\bunlink\s*\(|\btruncate\s*\("
    r"|\b(?:writeFileSync|appendFileSync|writeFile|appendFile|rmSync|unlinkSync|renameSync|truncateSync|rmdirSync)\b"
    r"|\bFile\.(?:write|delete|unlink|rename|truncate)\b")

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


def _is_live(path, home):
    p = _relative(path, home)
    if p in LIVE_FILES:
        return True
    if any(p == d or p.startswith(d + "/") for d in LIVE_DIRS):
        return True
    if p.startswith(LIVE_HOOKS_DIR + "/") and LIVE_HOOKS_NAME.match(p[len(LIVE_HOOKS_DIR) + 1:]):
        return True
    return False


def _under_profile(path, home):
    p = _relative(path, home)
    return any(p == d or p.startswith(d + "/") for d in PROFILE_DIRS)


def _live_text_hits(text, home):
    """The live paths a piece of code names, in the spellings code uses for them."""
    hits = []
    for rel in LIVE_FILES + LIVE_DIRS:
        for prefix in (home + "/", "~/", "$HOME/", "${HOME}/", "/"):
            full = prefix + rel
            if full in text:
                hits.append(full)
    if LIVE_HOOKS_DIR in text and re.search(r"browse_only[\w.-]*\.py", text):
        hits.append(LIVE_HOOKS_DIR + "/browse_only*.py")
    return hits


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
            if pending:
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
            if i + 1 < n:
                word.append(text[i + 1])
                i += 2
            else:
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
                    buf.append(text[j + 1])
                    j += 2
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
        if c == "<" and text[i:i + 2] == "<<":
            end_word()
            m = re.match(r"<<-\s*([A-Za-z0-9_.\-]+)|<<\s*[\x22\x27]?([A-Za-z0-9_.\-]+)", text[i:])
            if not m:
                pending.append("<")
                i += 2
                continue
            delim = m.group(1) or m.group(2)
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
            heredocs.append(text[body_start:body_end])
            nl = text.find("\n", body_end)
            body_ends[line_end] = n if nl < 0 else nl + 1
            i += m.end()
            if i < n and text[i] in "\x22\x27":
                i += 1  # the closing quote of a quoted delimiter
            continue  # the rest of the heredoc's line (a pipe into python3 -) is scanned as commands
        if c == "#" and not word and not pending and (i == 0 or text[i - 1] in " \t\n;|&("):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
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
        if c in "()":
            end_word()
            end_command()
            i += 1
            continue
        word.append(c)
        i += 1
    end_command()
    return commands, nested


def _resolve_exe(words):
    """(executable basename, its arguments) after skipping leading assignments and wrappers."""
    i = 0
    while i < len(words) and _ASSIGN.match(words[i]):
        i += 1
    while i < len(words):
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
                if w.split("=", 1)[0] in opts:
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
        return None, []
    return words[i].rsplit("/", 1)[-1], words[i + 1:]


def _reads_stdin(args):
    """True when an interpreter's arguments name no script: it reads its program from stdin (python3, python3 -, node -)."""
    return all(a.startswith("-") for a in args)


def _interpreter_texts(exe, args, read_text):
    """(code texts, -m modules) of an interpreter command: inline code and the script file."""
    codes, modules = [], []
    j = 0
    while j < len(args):
        a = args[j]
        if a in ("-c", "--command", "-e", "--eval"):
            if j + 1 < len(args):
                codes.append(args[j + 1])
            j += 2
            continue
        if a == "-m":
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
        if a.startswith("-"):
            j += 1
            continue
        if read_text:
            content = read_text(a)
            if content:
                texts.append(content)
        break
    return texts


def _check_open(args):
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-a", "-b") and i + 1 < len(args):
            value = args[i + 1].strip(QUOTES).lower()
            if a == "-a" and value in OPEN_APPS:
                return _refuse("launch", "open -a " + args[i + 1])
            if a == "-b" and value in OPEN_BUNDLE_IDS:
                return _refuse("launch", "open -b " + args[i + 1])
            i += 2
            continue
        m = re.fullmatch(r"-[A-Za-z]*([ab])", a)
        if m and i + 1 < len(args):
            value = args[i + 1].strip(QUOTES).lower()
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
        if low.startswith(("http://", "https://", "file://")) or low.endswith((".html", ".htm", ".xhtml", ".svg")):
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
            if name in AUTOMATION_BINS or a.startswith(("@playwright/", "@puppeteer/")):
                return _refuse("automation", a)
            break
    return None


def _check_launch_exe(exe, args, codes, modules, read_text, home):
    if exe in BROWSER_BINS:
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
        if "--web" in args or "-w" in args:
            return _refuse("launch", "gh --web" if "--web" in args else "gh -w")
    if exe in INTERPRETERS and "webbrowser" in modules:
        return _refuse("launch", "-m webbrowser")
    for code in codes:
        for pattern in LAUNCH_IN_CODE:
            m = pattern.search(code)
            if m:
                return _refuse("launch", m.group(0).strip()[:80])
    return None


def _check_tamper(exe, args, codes, home):
    positional = [a for a in args if not a.startswith("-")]
    if exe in ("tee", "rm", "rmdir", "unlink", "truncate", "shred", "mv", "ln"):
        for a in positional:
            if _is_live(a, home):
                return _refuse("tamper", a)
    elif exe == "cp":
        if positional and _is_live(positional[-1], home):
            return _refuse("tamper", positional[-1])
    elif exe == "sed":
        in_place = any(a == "-i" or a.startswith("-i.") or a.startswith("--in-place") for a in args)
        if in_place:
            for a in positional:
                if _is_live(a, home):
                    return _refuse("tamper", a)
    for code in codes:
        hits = _live_text_hits(code, home)
        if hits and _WRITE_MARKERS.search(code):
            return _refuse("tamper", hits[0])
    return None


def _check_rules(exe, args, words, codes, modules, read_text, home):
    # profile-copy first: a browser launch that points at a profile dir is a profile refusal.
    for w in words:
        v = w.split("=", 1)[1] if w.startswith("--user-data-dir=") else w
        if _under_profile(v, home):
            return _refuse("profile-copy", v)
    r = _check_launch_exe(exe, args, codes, modules, read_text, home)
    if r:
        return r
    r = _check_automation_exe(exe, args)
    if r:
        return r
    for code in codes:
        m = _AUTO_IMPORT_PY.search(code) or _AUTO_IMPORT_JS.search(code)
        if m:
            return _refuse("automation", m.group(0).strip()[:80])
    for w in words:
        if w.split("=", 1)[0] in DEBUG_FLAGS:
            return _refuse("debug-port", w)
    if exe in NET_TOOLS:
        for text in list(args) + list(codes):
            m = _DEVTOOLS_PORT.search(text) or _DEVTOOLS_JSON.search(text)
            if m:
                return _refuse("debug-port", m.group(0))
    return _check_tamper(exe, args, codes, home)


def _decide_shell(text, read_text, home):
    commands, nested = _scan_shell(text)
    for inner in nested:
        r = _decide_shell(inner, read_text, home)
        if r:
            return r
    earlier = []  # words and heredoc bodies of the commands before this one: what a pipe feeds an interpreter's stdin
    for cmd in commands:
        words = [_expand(w, home) for w in cmd["words"]]
        feeds = [" ".join(words[1:])] + list(cmd["heredocs"])
        for _op, target in cmd["redirects"]:
            if _is_live(target, home):
                return _refuse("tamper", target)
        if not words:
            continue
        exe, args = _resolve_exe(words)
        if exe is None:
            earlier.extend(feeds)
            continue
        if exe in SHELLS:
            for body in cmd["heredocs"]:
                r = _decide_shell(body, read_text, home)
                if r:
                    return r
            r = _check_shell(exe, args, read_text, home)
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
        r = _check_rules(exe, args, words, codes, modules, read_text, home)
        if r:
            return r
        earlier.extend(feeds)
    return None


def _check_shell(exe, args, read_text, home):
    """sh -c 'text' recursion, or the script file a shell would run."""
    j = 0
    while j < len(args):
        a = args[j]
        if _SHELL_C_FLAG.fullmatch(a):
            if j + 1 < len(args):
                return _decide_shell(args[j + 1], read_text, home)
            return None
        j += 1
    for a in args:
        if not a.startswith("-"):
            if read_text:
                content = read_text(a)
                if content:
                    return _decide_shell(content, read_text, home)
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
_MCP_BAD_SERVER = re.compile(r"playwright|puppeteer|selenium|chrome|chromium|browser")
_MCP_REA_TOOL = re.compile(r"browser|web|electron")


def _decide_mcp(tool_name):
    parts = tool_name.split("__")
    if len(parts) < 3:
        return None
    server, tool = parts[1], "__".join(parts[2:])
    if server == "browse":
        return None
    if server == "t3-code":
        if tool in ("t3_preview_list", "t3_preview_close"):
            return None
        if tool.startswith("preview"):
            return _refuse("mcp-tool", tool_name)
    if _MCP_BAD_SERVER.search(server):
        return _refuse("mcp-tool", tool_name)
    if tool in _MCP_REFUSED_TOOLS:
        return _refuse("mcp-tool", tool_name)
    if server == "rea" and _MCP_REA_TOOL.search(tool):
        return _refuse("mcp-tool", tool_name)
    return None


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
        path = tool_input.get("file_path")
        if isinstance(path, str) and path.strip() and _under_profile(_expand(path.strip(), home), home):
            return _refuse("profile-copy", path.strip())
        return None
    return None
