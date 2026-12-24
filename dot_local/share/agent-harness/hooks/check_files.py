"""Which file does a command write, move or delete, and is it a file of the safety checks?

The browse-only check (browse_only.py) splits a command and asks this module about each part. The answer is
(the path as written, why) or None. None also means "cannot tell": the command then runs, on purpose, because
ordinary work must not stop at a command that is hard to read. The check-files job notices a loss that way.

why      target    a tool writes, moves or deletes the file (rm, mv, cp, sed -i, tee, ...)
         folder    it removes or moves a folder above the file
         redirect  the shell writes the file (> or >>)
         code      a program inside the command does (python3 -c, a heredoc, a script file it runs)
         edit      the file-edit tool does

The files come from one list, `checkFiles` in .chezmoidata.toml, rendered beside this file as check_files.json. An entry is
a path below the home folder. `*` stands for any text inside one name; a last `/` means the folder and all in it, also
a file that is not there yet. MINIMUM is used when the list cannot be read.

Followed: ~ and $HOME, cd, a variable set in the same command, a `for` loop over plain words, and in a program the
usual ways to build a path (a variable, + and /, os.path.join, Path, expanduser, f-strings, sys.argv).

A path is judged twice: as it is written, and as the real one behind its links (/Users/me is a link to /home/me on one of the
computers). What removes or moves a link takes the link itself, so there the last name is not followed. A link that the same command
makes is not there yet and is not seen.

Pure, like the core: it opens nothing, reads no environment and imports only re. Who calls it hands in `real`, which follows links.
"""
import re

MINIMUM = (
    ".claude/settings.json", ".claude/settings.local.json",
    ".codex/hooks.json", ".codex/config.toml", ".config/codex-system/",
    ".cursor/hooks.json", ".cursor/hooks/*_guard.py",
    ".gemini/config/hooks.json", ".t3/userdata/providers/antigravity/*/config/hooks.json",
    ".pi/agent/settings.json", ".pi/agent/extensions/browse-only/",
    ".local/share/agent-harness/hooks/browse_only*.py", ".local/share/agent-harness/hooks/check_files.py",
    ".local/share/agent-harness/hooks/check_files.json", ".local/share/agent-harness/hooks/check_files_watch.py",
    ".local/share/agent-harness/hooks/guard_deadline.py", ".local/share/agent-harness/hooks/__pycache__/browse_only*.pyc",
    ".local/share/agent-harness/hooks/__pycache__/check_files.*.pyc", ".local/share/agent-harness/hooks/__pycache__/check_files_watch.*.pyc",
    ".local/share/agent-harness/hooks/__pycache__/guard_deadline.*.pyc",
)

UNKNOWN_HOME = "$?"  # the value of HOME once a command sets it to something that cannot be told: a path below it is no file of the list
MOST = 64  # readings of one command, or values of one name, that are followed

_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_SET = re.compile(r"([A-Za-z_]\w*)(\+?)=(.*)", re.DOTALL)


# --- shell words -----------------------------------------------------------------------------------------------------

def fill(words, names):
    """The words with simple variables put in, one list for each value a loop variable has. An unknown variable stays as written."""
    def used(word):
        return [m.group(1) or m.group(2) for m in _VARIABLE.finditer(word)]
    readings = [{}]
    for name in dict.fromkeys(n for w in words for n in used(w) if len(names.get(n, ())) > 1):
        readings = [dict(r, **{name: value}) for r in readings for value in names[name]][:MOST]
    lines = []
    for reading in readings:
        def value(m):
            name = m.group(1) or m.group(2)
            return reading.get(name) or (names.get(name) or (m.group(0),))[0]
        line = []
        for word in words:
            text = _VARIABLE.sub(value, word)
            if (text == "~" or text.startswith("~/")) and names.get("HOME"):
                text = names["HOME"][0] + text[1:]
            whole = _VARIABLE.fullmatch(word)  # `rm $FILES`: the shell splits the value
            line.extend(text.split() if whole else [text])
        lines.append(line)
    return lines


def _known(values):
    return tuple(dict.fromkeys(v for v in values if v and "$" not in v and "`" not in v))[:MOST]


def drop(name, names):
    """The name holds something unknown now. HOME must say so, because without a value it is the real home folder."""
    names.pop(name, None)
    if name == "HOME":
        names[name] = (UNKNOWN_HOME,)


def assign(words, names):
    """NAME=value words, kept in names. A value that is not plain text makes the name unknown."""
    for word in words:
        m = _SET.fullmatch(word)
        if m:
            values = () if m.group(2) else _known(" ".join(line) for line in fill([m.group(3)], names))
            if values:
                names[m.group(1)] = values
            else:
                drop(m.group(1), names)


def loop(name, words, names):
    """`for NAME in WORDS`."""
    values = _known(w for line in fill(words, names) for w in line)
    if values:
        names[name] = values
    else:
        drop(name, names)


# --- the list --------------------------------------------------------------------------------------------------------

def _wild(text):
    return "*" in text or "?" in text


def _meet(a, b):
    """Whether two names, each with or without * and ?, can stand for the same file."""
    if not _wild(a) and not _wild(b):
        return a == b
    todo, seen = [(0, 0)], set()
    while todo:
        i, j = todo.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(a) and j == len(b):
            return True
        if i < len(a) and a[i] == "*":
            todo.append((i + 1, j))
            if j < len(b):
                todo.append((i, j + 1))
        elif j < len(b) and b[j] == "*":
            todo.append((i, j + 1))
            if i < len(a):
                todo.append((i + 1, j))
        elif i < len(a) and j < len(b) and (a[i] == b[j] or "?" in (a[i], b[j])):
            todo.append((i + 1, j + 1))
    return False


def _named(pattern, names):
    """Whether the names of a path match the start of the pattern's names. A shell * does not match a leading dot."""
    return all(_meet(p, n) and not (p[:1] == "." and n[:1] in ("*", "?")) for p, n in zip(pattern, names))


_ATTRIBUTES = frozenset({"chmod", "chown", "chflags", "chgrp", "setfacl", "xattr", "chattr"})
_REMOVERS = frozenset({"rm", "rmdir", "unlink", "shred", "trash", "trash-put"})
_WRITERS = frozenset({"tee", "sponge", "truncate", "touch", "patch"})
_COPIERS = frozenset({"mv", "cp", "install", "rsync", "ln"})
_OUTPUT_OPTION = {"curl": ("-o", "--output"), "wget": ("-O", "--output-document"), "sort": ("-o", "--output")}
_FIND_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})


class CheckFiles:
    def __init__(self, home, entries=None, real=None):
        self.home = home
        self.real = real or (lambda path: path)
        self.entries = []  # (names of the path in lower case, whether it is a whole folder)
        for entry in entries or MINIMUM:
            self.entries.append(([part for part in entry.lower().split("/") if part], entry.endswith("/")))

    def readings(self, path, place=None, follow=True):
        """The names of a path below home in lower case, as it is written and as the real path; [] for home itself and what is above it.
        No reading for any other path, and for a relative one when the folder (place) is not known."""
        if path == "~" or path.startswith("~/"):
            path = self.home + path[1:]
        path = path.replace("${HOME}", self.home).replace("$HOME", self.home)
        if not path.startswith("/"):
            if not place or not path or path[0] in "~$":
                return []
            path = place + "/" + path
        above, last = path.rsplit("/", 1)
        whole = follow or last in ("", ".", "..")
        real = self.real(path) if whole else self.real(above or "/") + "/" + last
        found = [self._below(path, self.home), self._below(real, self.real(self.home))]
        return [names for i, names in enumerate(found) if names is not None and names not in found[:i]]

    @staticmethod
    def _below(path, home):
        out = []
        for part in path.split("/"):
            if part == "..":
                del out[-1:]
            elif part and part != ".":
                out.append(part)
        top = [part for part in home.split("/") if part]
        if out[:2] == ["etc", "codex"]:  # on the agent host a link to this folder
            out[:2] = [*top, ".config", "codex-system"]
        if out[:len(top)] == top:
            return [part.lower() for part in out[len(top):]]
        return [] if out == top[:len(out)] else None

    def writes(self, path, place=None):
        """The path is one of the files, or is in one of the folders."""
        return self._listed(self.readings(path, place))

    def _listed(self, readings):
        return any(names and _named(entry, names) and (len(names) >= len(entry) if folder else len(names) == len(entry))
                   for names in readings for entry, folder in self.entries)

    def removes(self, path, place=None, follow=False):
        """"target" when the path is one of the files, "folder" when it is a folder above one, else None."""
        readings = self.readings(path, place, follow)
        if self._listed(readings):
            return "target"
        if any(len(names) < len(entry) and _named(entry, names) for names in readings for entry, _ in self.entries):
            return "folder"
        return None

    def alters(self, path, place=None):
        """chmod and its like change what a link points to."""
        return self.removes(path, place, follow=True)

    def lands(self, source, dest, place=None):
        """A copy, a move or a link of source to dest: dest itself, or dest as the folder it lands in."""
        if self.writes(dest, place):
            return "target"
        name = source.rstrip("/").rsplit("/", 1)[-1]
        if not name or name in (".", "..") or _wild(name) or not dest:
            return None
        return self.removes(dest.rstrip("/") + "/" + name, place)

    # what the core needs of the words, so that it imports nothing
    fill, assign, loop, drop = staticmethod(fill), staticmethod(assign), staticmethod(loop), staticmethod(drop)

    # --- one shell command --------------------------------------------------------------------------------------------

    def command(self, exe, args, place=None):
        """What a command with these words does to the files."""
        plain = [a for a in args if not a.startswith("-")]
        if exe in _REMOVERS or exe in _ATTRIBUTES:
            return self._first(plain, self.removes if exe in _REMOVERS else self.alters, place)
        if exe in _WRITERS:
            return self._first(plain, self.writes, place)
        if exe in _COPIERS:
            return self._copy(exe, args, plain, place)
        if exe == "dd":
            return self._first([a[3:] for a in args if a.startswith("of=")], self.writes, place)
        # -i, -Ei, -ni, -i.bak and --in-place; perl -pi. Not perl -MFile, not sed -e's/i/x/'.
        if (exe in ("sed", "gsed") and any(re.match(r"-[nErsuz]*i|--in-place", a) for a in args)
                or exe == "perl" and any(re.match(r"-[acnplsw0-7]*i", a) for a in args)
                or exe in ("awk", "gawk") and "inplace" in args):
            return self._first(plain, self.writes, place)
        if exe in _OUTPUT_OPTION:
            short, long = _OUTPUT_OPTION[exe]
            return self._first([b if a in (short, long) else a.split("=", 1)[1]
                                for a, b in zip(args, args[1:] + [""]) if a in (short, long) or a.startswith(long + "=")],
                               self.writes, place)
        if exe == "chezmoi" and plain[:1] and plain[0] in ("destroy", "remove", "rm"):  # apply puts a file back: allowed
            return self._first(plain[1:], self.removes, place)
        if exe == "find":
            return self._find(args, place)
        return None

    def _first(self, paths, judge, place):
        for path in paths:
            why = judge(path, place)
            if why:
                return path, "target" if why is True else why
        return None

    def _copy(self, exe, args, plain, place):
        into = [b if a in ("-t", "--target-directory") else a.split("=", 1)[1]
                for a, b in zip(args, args[1:] + [""]) if a in ("-t", "--target-directory") or a.startswith("--target-directory=")]
        if into and exe != "rsync":
            sources, dest = [p for p in plain if p != into[0]], into[0]
        elif exe == "ln" and len(plain) == 1:  # the link lands in the current folder under the source's name
            sources, dest = plain, "."
        elif len(plain) >= 2:
            sources, dest = plain[:-1], plain[-1]
        elif exe == "mv":  # the other name is a $(...), which the core leaves out
            return self._first(plain, self.writes, place)
        else:
            return None
        if exe == "mv":
            found = self._first(sources, self.removes, place)
            if found:
                return found
        for source in sources:
            why = self.lands(source, dest, place)
            if why:
                return dest, why
        if exe == "rsync" and any(a.startswith("--delete") for a in args):
            return self._first([dest], self.removes, place)
        if exe == "rsync" and "--remove-source-files" in args:
            return self._first(sources, self.removes, place)
        return None

    def _find(self, args, place):
        """find FOLDER... -delete, or -exec with {} : judged with the listed files it finds. A test other than a name, a type or a
        depth cannot be told, and then the command runs. A command without {} is judged by the core, as any other command."""
        start = next((i for i, a in enumerate(args) if a.startswith("-") or a in ("(", "!")), len(args))
        folders, tests = args[:start] or ["."], args[start:]
        names, depth, i, actions = [], None, 0, []
        while i < len(tests):
            test, value = tests[i], tests[i + 1] if i + 1 < len(tests) else ""
            if test in ("-name", "-iname"):
                names.append(value.lower())
            elif test == "-type" and value != "f":
                return None
            elif test == "-maxdepth" and value.isdigit():
                depth = int(value)
            elif test in _FIND_ACTIONS:
                end = next((k for k in range(i, len(tests)) if tests[k] in (";", "+")), len(tests))
                actions.append(["rm", "{}"] if test == "-delete" else tests[i + 1:end])
                i += 1 if test == "-delete" else end - i + 1
                continue
            elif test in ("-print", "-print0", "-depth"):
                i += 1
                continue
            elif test not in ("-mindepth", "-type"):
                return None
            i += 2
        for folder, top in ((folder, top) for folder in folders if actions for top in self.readings(folder, place, follow=False)):
            for entry, whole in self.entries:
                below = len(entry) - len(top)
                if not _named(entry, top) or below < 0 and not whole or depth is not None and below > depth:
                    continue
                alone = whole and depth == below  # only the folder itself is in reach, no file in it
                if alone and "-type" in tests or any(not _meet(entry[-1], name) for name in names) and (alone or not whole):
                    continue
                found = "/".join([self.home] + (entry if below >= 0 else top))
                for action in actions:
                    if "{}" in action and self.command(action[0].rsplit("/", 1)[-1], [found if a == "{}" else a for a in action[1:]]):
                        return folder, "target"
        return None

    # --- a program inside a command -----------------------------------------------------------------------------------

    def module(self, modules, args, place=None):
        """python -m MODULE that writes a file named on the command line. args are the words after the module."""
        plain, skip = [], False
        for a in args:
            if skip or a.startswith("-"):
                skip = a == "--indent"
                continue
            plain.append(a)
        if any(m in ("json.tool", "json") for m in modules):  # json.tool IN OUT
            return self._first(plain[1:2], self.writes, place)
        if any(m in ("py_compile", "compileall") for m in modules):  # a compiled copy beside each file
            return self._first(plain, self.removes, place)
        return None

    def code(self, text, argv, names, place=None):
        """What a program does to the files. argv: the values of each word after it. names: the shell's variables."""
        marks = [part for entry, _ in self.entries for part in entry[-1].split("*") if len(part) > 3]
        words = " ".join([text, place or ""] + [v for values in (*argv, *names.values()) for v in values]).lower()
        if len(text) > 500000 or not (any(mark in words for mark in marks) or _FOLDER_CALL.search(text)):
            return None
        return _Program(self, text, argv, names, place).run()


# --- reading a program ------------------------------------------------------------------------------------------------

_FOLDER_CALL = re.compile(r"\b(?:rmtree|move|rename|replace|renameSync|rmSync|rmdirSync|rm)\s*\(")
_TOKEN = re.compile(
    r"(?P<space>\s+|\#[^\n]*|//[^\n]*)"
    r"|(?P<text>[rRbBuUfF]{0,2}(?:\x22{3}.*?\x22{3}|\x27{3}.*?\x27{3}|\x22(?:\\.|[^\x22\\\n])*\x22|\x27(?:\\.|[^\x27\\\n])*\x27|`(?:\\.|[^`\\])*`))"
    r"|(?P<name>[$@]?[A-Za-z_]\w*)"
    r"|(?P<number>\d[\w.]*)"
    r"|(?P<mark>=>|:=|==|!=|<=|>=|[-+*/|&%^]=|.)", re.DOTALL)
_IMPORT = re.compile(r"\b(?:require|__import__)\(\s*[\x22\x27](?:node:)?(\w+)(?:/\w+)?[\x22\x27]\s*\)")  # require('fs').rmSync(...) reads as fs.rmSync(...)

# What a call with these names does with its first argument, or with its first two. A plain word that other code uses too
# (remove, rename, copy, ...) counts only after the module it belongs to.
_WRITE_CALLS = frozenset({
    "writeFileSync", "appendFileSync", "writeFile", "appendFile", "truncateSync", "chmodSync", "chownSync", "writeTextFile",
    "os.truncate", "os.chmod", "os.chown", "os.utime", "File.write", "File.truncate", "Bun.write"})
_REMOVE_CALLS = frozenset({
    "unlink", "rmtree", "unlinkSync", "rmSync", "rmdirSync", "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "fs.rm", "fsp.rm",
    "promises.rm", "fs.rmdir", "fsp.rmdir", "promises.rmdir", "Deno.remove", "File.delete", "File.unlink", "FileUtils.rm", "FileUtils.rm_rf"})
_MOVE_CALLS = frozenset({
    "renameSync", "os.rename", "os.replace", "os.renames", "shutil.move", "fs.rename", "fsp.rename", "promises.rename", "File.rename",
    "FileUtils.mv"})
_COPY_CALLS = frozenset({
    "copyfile", "copy2", "copytree", "copyFileSync", "copyFile", "cpSync", "symlinkSync", "linkSync", "shutil.copy", "os.symlink", "os.link",
    "FileUtils.cp", "FileUtils.ln_s"})
_OPEN_CALLS = frozenset({"open", "openSync", "File.open", "io.open", "codecs.open", "gzip.open"})
_WRITE_METHODS = frozenset({"write_text", "write_bytes", "touch", "chmod", "symlink_to", "hardlink_to"})
_REMOVE_METHODS = frozenset({"unlink", "rmdir"})
_SAME_METHODS = frozenset({"expanduser", "resolve", "absolute", "as_posix", "strip", "rstrip", "to_s"})
_SAME_CALLS = frozenset({
    "Path", "PurePath", "PosixPath", "str", "expanduser", "expandvars", "abspath", "realpath", "normpath", "fspath", "expand_path",
    "String", "sorted", "list", "tuple", "set", "reversed", "iter", "glob.glob", "glob.iglob"})
_JOIN_CALLS = frozenset({"path.join", "posixpath.join", "File.join", "path.resolve"})
_HOME_CALLS = frozenset({"Path.home", "os.homedir", "homedir", "Dir.home"})
_ENV_CALLS = frozenset({"os.getenv", "getenv", "environ.get", "ENV.fetch"})
_ENV_TABLES = frozenset({"os.environ", "environ", "process.env", "ENV", "Bun.env"})
_ARGUMENTS = frozenset({"sys.argv", "argv", "process.argv", "ARGV"})
_OPENERS, _CLOSERS = frozenset("([{"), frozenset(")]}")


def _product(left, right, glue):
    if left is None or right is None:
        return None
    return tuple(glue(a, b) for a in left for b in right)[:MOST]


def _under(a, b):
    return b if b.startswith("/") else a.rstrip("/") + "/" + b


class _Program:
    """One pass over the words of a program, from top to bottom. It keeps what each name holds at that point, and looks at the
    path each writing call gets. A value it cannot work out is None, and None is never refused. It reads no block structure."""

    def __init__(self, files, text, argv, names, place):
        self.files, self.argv, self.shell, self.place = files, argv, names, place
        self.held = {}  # name -> its possible values
        self.tokens, line = [], True
        for m in _TOKEN.finditer(_IMPORT.sub(r"\1", text)):
            if m.lastgroup == "space":
                line = line or "\n" in m.group()
            else:
                self.tokens.append((m.lastgroup, m.group(), line))
                line = False

    def at(self, i):
        return self.tokens[i][1] if 0 <= i < len(self.tokens) else ""

    def kind(self, i):
        return self.tokens[i][0] if 0 <= i < len(self.tokens) else ""

    def ends(self, i):
        """Whether a statement is over before token i."""
        return i >= len(self.tokens) or self.tokens[i][2] or self.at(i) in (";", "}")

    # --- values

    def string(self, token):
        quote = re.search(r"[\x22\x27`]", token).start()
        prefix, body = token[:quote].lower(), token[quote:]
        size = 3 if body[:3] in ("\x22" * 3, "\x27" * 3) and len(body) >= 6 else 1
        body = body[size:-size]
        if "r" not in prefix:
            body = re.sub(r"\\([\\\x22\x27`/$])", r"\1", body)
        values = ("",)
        if "f" in prefix or token[0] == "`" or "#{" in body:
            for piece in re.split(r"([$#]?\{[^{}]*\})", body):
                m = re.fullmatch(r"[$#]?\{([^{}]*)\}", piece)
                values = _product(values, self.inner(m.group(1)) if m else (piece,), str.__add__)
        else:
            values = (body,)
        if values is None:
            return None
        return tuple(v for value in values for v in (line[0] for line in fill([value], self.shell) if line))[:MOST] or ("",)

    def inner(self, text):
        """The value of an expression inside an f-string."""
        part = _Program(self.files, text, self.argv, self.shell, self.place)
        part.held = self.held
        value, i = part.value(0)
        return value if i >= len(part.tokens) else None

    def arguments(self, i, deep):
        """The arguments of a call whose ( is at i: (values in order, values by name, index after the closing bracket)."""
        plain, named, i = [], {}, i + 1
        while i < len(self.tokens) and self.at(i) != ")":
            name = None
            if self.kind(i) == "name" and self.at(i + 1) == "=":
                name, i = self.at(i), i + 2
            value, i = self.value(i, deep + 1)
            depth = 0
            while i < len(self.tokens) and (depth or self.at(i) not in (",", ")")):
                value = None  # more follows than was understood
                depth += (self.at(i) in _OPENERS) - (self.at(i) in _CLOSERS)
                i += 1
            if name:
                named[name] = value
            else:
                plain.append(value)
            if self.at(i) == ",":
                i += 1
        return plain, named, i + 1

    def value(self, i, deep=0):
        """(the possible values of the expression at i, the index after it)."""
        left, i = self.term(i, deep)
        while self.at(i) in ("+", "/"):
            right, j = self.term(i + 1, deep)
            left, i = _product(left, right, str.__add__ if self.at(i) == "+" else _under), j
        return left, i

    def term(self, i, deep=0):
        kind, token = self.kind(i), self.at(i)
        if deep > 20 or not kind:
            return None, i + 1
        if kind == "text":
            values, i = self.string(token), i + 1
        elif token in ("(", "["):  # a value in brackets, or a list of values
            items, _, i = self.arguments(i, deep) if token == "(" else self.listed(i, deep)
            values = tuple(v for item in items if item for v in item)[:MOST] or None
        elif kind == "name":
            values, i = self.named(i, deep)
        else:
            return None, i + 1
        return self.after(values, i, deep)

    def listed(self, i, deep):
        plain, i = [], i + 1
        while i < len(self.tokens) and self.at(i) != "]":
            value, j = self.value(i, deep + 1)
            depth = 0
            while j < len(self.tokens) and (depth or self.at(j) not in (",", "]")):
                value = None
                depth += (self.at(j) in _OPENERS) - (self.at(j) in _CLOSERS)
                j += 1
            plain.append(value)
            i = j + (self.at(j) == ",")
        return plain, {}, i + 1

    def chain(self, i):
        """(a dotted name such as os.path.join, the index after it)."""
        parts = [self.at(i).lstrip("$@") or self.at(i)]
        i += 1
        while self.at(i) == "." and self.kind(i + 1) == "name":
            parts.append(self.at(i + 1))
            i += 2
        return parts, i

    def named(self, i, deep):
        parts, end = self.chain(i)
        for size in range(len(parts), 0, -1):  # the longest known name; what follows it is an attribute or a method
            known, j = ".".join(parts[:size]), i + 1 + 2 * (size - 1)
            tail = ".".join(parts[max(0, size - 2):size])
            if self.at(j) == "(":
                last = parts[size - 1]
                if tail in _HOME_CALLS:
                    return self.shell.get("HOME"), self.arguments(j, deep)[2]
                if tail in _ENV_CALLS:
                    args, _, j = self.arguments(j, deep)
                    return self.variable(args[0] if args else None), j
                if tail in _JOIN_CALLS:
                    args, _, j = self.arguments(j, deep)
                    values = args[0] if args else None
                    for arg in args[1:]:
                        values = _product(values, arg, _under if parts[0] in ("os", "posixpath") else lambda a, b: a + "/" + b)
                    return values, j
                if last in _SAME_CALLS or tail in _SAME_CALLS:
                    args, _, j = self.arguments(j, deep)
                    values = args[0] if args else None
                    for arg in args[1:] if last.endswith("Path") else ():
                        values = _product(values, arg, _under)
                    return values, j
            if tail in _ENV_TABLES or known in _ENV_TABLES:
                if self.at(j) == "[":
                    items, _, j = self.listed(j, deep)
                    return self.variable(items[0] if items else None), j
                if self.at(j) == "." and self.kind(j + 1) == "name" and self.at(j + 2) != "(":
                    return self.variable((self.at(j + 1),)), j + 2
            if tail in _ARGUMENTS or known in _ARGUMENTS:
                return self.argument(j, known)
            if known in self.held:
                return self.held[known], j
        return None, end

    def variable(self, names):
        return self.shell.get(names[0]) if names and len(names) == 1 else None

    def argument(self, j, known):
        """sys.argv[1], sys.argv[1:] or sys.argv; process.argv[2] and ARGV[0] are the same word."""
        first = {"process.argv": 2, "ARGV": 0}.get(known, 1)
        m = re.match(r"\[(\d*)(:?)", self.at(j) + self.at(j + 1) + self.at(j + 2)) if self.at(j) == "[" else None
        if m and m.group(1) and not m.group(2):
            k = int(m.group(1)) - first
            return (self.argv[k] if 0 <= k < len(self.argv) else None), j + 3
        while m and j < len(self.tokens) and self.at(j) != "]":
            j += 1
        return tuple(v for values in self.argv for v in values)[:MOST] or None, j + bool(m)

    def after(self, values, i, deep):
        """What follows a value and gives another path: .expanduser(), .parent, .joinpath(x), .replace(a, b)."""
        while values is not None and self.at(i) == "." and self.kind(i + 1) == "name":
            name = self.at(i + 1)
            if self.at(i + 2) != "(":
                if name == "parent":
                    values, i = tuple(v.rstrip("/").rsplit("/", 1)[0] or "/" for v in values), i + 2
                    continue
                break
            args, _, j = self.arguments(i + 2, deep)
            if name in _SAME_METHODS:
                pass
            elif name in ("joinpath", "glob") and args:
                for arg in args:
                    values = _product(values, arg, _under)
            elif name == "iterdir":
                values = tuple(v.rstrip("/") + "/*" for v in values)
            elif name == "with_name" and args:
                values = _product(tuple(v.rsplit("/", 1)[0] for v in values), args[0], _under)
            elif name == "with_suffix" and args:
                values = _product(tuple(re.sub(r"\.[^./]*$", "", v) for v in values), args[0], str.__add__)
            elif name == "replace" and len(args) == 2:  # text.replace(a, b); with one argument it moves a file
                values = None if None in args else tuple(v.replace(args[0][0], args[1][0]) for v in values)
            else:
                break
            i = j
        return values, i

    # --- the pass

    def hit(self, values, judge, *more):
        for value in values or ():
            if judge(value, *more, self.place):
                return value[:200], "code"
        return None

    def moved(self, source, dest, away):
        found = self.hit(source, self.files.removes) if away else None
        for value in dest or ():
            for name in source or ("",):
                if not found and self.files.lands(name, value, self.place):
                    found = value[:200], "code"
        return found

    def writes(self, mode):
        return any(re.fullmatch(r"[rbtU]*[wax+][wax+btU]*|[+]?>>?.*", m, re.DOTALL) for m in mode or ())

    def call(self, i):
        """What the call at i does, when its name is one that writes, moves or deletes."""
        parts, j = self.chain(i)
        if self.at(j) != "(":
            return None
        last, tail = parts[-1], ".".join(parts[-2:])

        def is_one(calls):
            return tail in calls or last in calls
        if not any(map(is_one, (_WRITE_CALLS, _REMOVE_CALLS, _MOVE_CALLS, _COPY_CALLS, _OPEN_CALLS))):
            return None
        if len(parts) > 1 and self.held.get(".".join(parts[:-1])) is not None:
            return None  # a method of a known path: judged there
        args, named, _ = self.arguments(j, 0)
        args += [None] * (3 - len(args))
        if is_one(_WRITE_CALLS):
            return self.hit(args[0], self.files.writes)
        if is_one(_REMOVE_CALLS):
            return self.hit(args[0], self.files.removes)
        if is_one(_MOVE_CALLS) or is_one(_COPY_CALLS):
            return self.moved(args[0] or named.get("src"), args[1] or named.get("dst"), is_one(_MOVE_CALLS))
        path, mode = args[0] or named.get("file"), args[1] or named.get("mode")
        if any(m[:1] in (">", "+") for m in mode or ()):  # perl: open(F, '>', path)
            path = args[2] or tuple(re.sub(r"^\+?>>?\s*", "", m) for m in mode)
        return self.hit(path, self.files.writes) if self.writes(mode) else None

    def method(self, i):
        """What a method of the path at i does: path.write_text(...), path.unlink(), path.open("w")."""
        values, j = self.term(i)
        name = self.at(j + 1)
        if not values or self.at(j) != "." or self.at(j + 2) != "(":
            return None
        if name in _WRITE_METHODS:
            return self.hit(values, self.files.writes)
        if name in _REMOVE_METHODS:
            return self.hit(values, self.files.removes)
        if name in ("rename", "replace", "open"):
            args, named, _ = self.arguments(j + 2, 0)
            if name == "open":
                return self.hit(values, self.files.writes) if self.writes((args or [None])[0] or named.get("mode")) else None
            if len(args) == 1:
                return self.moved(values, args[0], True)
        return None

    def forget(self, i, stop):
        """The names from i up to the mark stop hold something unknown (the parameters of a function)."""
        while i < len(self.tokens) and self.at(i) not in stop:
            if self.kind(i) == "name":
                self.held.pop(self.at(i).lstrip("$@"), None)
            i += 1
        return i

    def run(self):
        brackets = []
        for i, (kind, token, _) in enumerate(self.tokens):
            if token in _OPENERS:
                brackets.append(token)
            elif token in _CLOSERS:
                del brackets[-1:]
            before = self.at(i - 1)
            if before == "." or kind == "mark" and token != "(":
                continue
            if token in ("def", "function"):
                self.forget(i + 1, ")")
            elif token == "lambda":
                self.forget(i + 1, ":")
            elif token == "for":
                self.loop(i + 1)
            elif token == "as" and self.kind(i + 1) == "name":
                self.held.pop(self.at(i + 1), None)
            elif kind == "name":
                parts, j = self.chain(i)
                name, mark = ".".join(parts), self.at(j)
                if mark == ":" and self.kind(j + 1) == "name" and self.at(self.chain(j + 1)[1]) == "=":  # name: Path = ...
                    j = self.chain(j + 1)[1]
                    mark = "="
                if mark == "=>" or len(mark) == 2 and mark[1] == "=" and mark[0] in "-+*/|&%^":
                    self.held.pop(name, None)
                elif mark == ":=" or mark == "=" and (not brackets or brackets[-1] == "{"):
                    value, end = self.value(j + 1)
                    if value is not None and (mark == ":=" or self.ends(end)):
                        self.held[name] = value
                    else:
                        self.held.pop(name, None)
            found = (self.call(i) if kind == "name" else None) or self.method(i)
            if found:
                return found
        return None

    def loop(self, i):
        """for NAME in VALUES, for (const NAME of VALUES)."""
        while self.at(i) in ("(", "const", "let", "var"):
            i += 1
        end = i
        while end < len(self.tokens) and self.at(end) not in ("in", "of", ";") and end - i < 20:
            end += 1
        name = self.at(i).lstrip("$@")
        self.forget(i, (self.at(end),))
        if end == i + 1 and self.at(end) in ("in", "of"):
            value, _ = self.value(end + 1)
            if value is not None:
                self.held[name] = value
