#!/usr/bin/env python3
"""Build dot_local/share/agent-harness/seats/codex-seat-skills.json (AGENT-41 run 4, Slice 2): the reviewed inventory of every skill a
dedicated Codex seat keeps (seats.json skills.keep of lead and builder).

Each skill stores only what a reader cannot derive: its directories (empty ones too), its files with the digest of each external file
(null for a canonical file, which chezmoi digests when the manifest renders), the executable files, and the source path of a canonical
file whose source name differs from its installed name (an executable_ or .tmpl source). Everything else is derived: a directory is
0700, a file is 0555 when listed as executable and 0444 otherwise, and a canonical file's source is
dot_local/share/agent-harness/canonical/skills/<skill>/<path>.

Canonical skills come from dot_local/share/agent-harness/canonical/skills: each source name maps to its installed name here, at build time
only. A chezmoi source name is `executable_` (mode 0555), `.tmpl` (rendered by chezmoi), or plain (mode 0444); a directory is 0700. The
rendered bytes of a `.tmpl` are never read here: the manifest digests them when chezmoi renders it.

External skills (statechart, omarchy) are digested from their installed trees here, and each tree must match the reviewed pin in EXTERNAL.
A keep name with neither a canonical directory nor an approved external source fails the build.

    python3 scripts/codex-seat-skills-build.py            # write the inventory
    python3 scripts/codex-seat-skills-build.py --check    # fail if the committed inventory is stale
"""
import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CANONICAL_REL = "dot_local/share/agent-harness/canonical/skills"
CANONICAL_ROOT = ".local/share/agent-harness/canonical/skills"
SEATS_JSON = REPO / "dot_local" / "share" / "agent-harness" / "seats" / "seats.json"
INVENTORY = REPO / "dot_local" / "share" / "agent-harness" / "seats" / "codex-seat-skills.json"
ROLES = ("lead", "builder")
CHEZMOI_PREFIXES = ("dot_", "private_", "readonly_", "empty_", "create_", "modify_", "remove_", "exact_", "encrypted_", "symlink_",
                    "run_", "literal_")
DESCRIPTION = ("Installed skill inventory of the dedicated Codex seats (AGENT-41 run 4). Built by scripts/codex-seat-skills-build.py; "
               "the copy script and the static manifest read it. Canonical files are digested by chezmoi when the manifest renders; "
               "external files carry the digest of each file as the reviewed tree has it. A directory is 0700; a file is 0555 when "
               "listed in executable, else 0444.")

# The approved external sources. `root` is home-relative (.local/...) or absolute. `tree_sha256` is the reviewed digest of the whole tree:
# sha256 over the sorted lines "<sha256>  <relative path>\n" of its files (launcher-evidence/verify-external-skills.py, the same rule).
EXTERNAL = {
    "statechart": {
        "root": ".local/share/agent-harness/external-skills/pstack/statechart",
        "pin": "cursor/plugins archive 7a583913eb1b8d1a0ee76753d1a2cf072e7b54f9 (.chezmoiexternal.toml), skills/statechart",
        "tree_sha256": "fdf78b4fd0e834faa723f81588b11801bd83fbc270ce273242dfb024c5b965e2",
    },
    "omarchy": {
        "root": "/usr/share/omarchy/default/agents/skills/omarchy",
        "pin": "omarchy-settings 4.5.0-3 (pacman package)",
        "tree_sha256": "90919b227cc18c58847318a7a8ec057f1f225e943d795a0977f860eafd944176",
    },
}
EXTERNAL_PINS = {name: spec["tree_sha256"] for name, spec in EXTERNAL.items()}


class BuildError(Exception):
    pass


def check_name(name, where):
    if not name or any(c.isspace() for c in name):
        raise BuildError("%s: a name with whitespace cannot be written to a seat script: %r" % (where, name))
    if any(name.startswith(p) for p in CHEZMOI_PREFIXES):
        raise BuildError("%s: chezmoi attribute prefix not supported in a skill: %r" % (where, name))


def canonical_skill(repo, name):
    """The stored form of one canonical skill, read from its source directory."""
    base = Path(repo) / CANONICAL_REL / name
    if not base.is_dir():
        raise BuildError("no canonical directory for skill %s under %s" % (name, base.parent))
    dirs, files, executable, sources = [], {}, [], {}
    for path in sorted(base.rglob("*")):
        parts = path.relative_to(base).parts
        where = "canonical skill %s/%s" % (name, "/".join(parts))
        if path.is_symlink():
            raise BuildError("%s is a symlink" % where)
        if path.is_dir():
            for part in parts:
                check_name(part, where)
            dirs.append("/".join(parts))
        elif path.is_file():
            *dir_parts, leaf = parts
            for part in dir_parts:
                check_name(part, where)
            is_executable = leaf.startswith("executable_")
            name_part = leaf[len("executable_"):] if is_executable else leaf
            if name_part.endswith(".tmpl"):
                name_part = name_part[:-len(".tmpl")]
            else:
                try:
                    path.read_bytes().decode("utf-8")
                except UnicodeDecodeError:
                    raise BuildError("%s is not UTF-8 text, so chezmoi's include cannot digest it" % where)
            check_name(name_part, where)
            installed = "/".join(dir_parts + [name_part])
            if installed in files:
                raise BuildError("%s: two source files install as %s" % (where, installed))
            files[installed] = None
            if is_executable:
                executable.append(installed)
            source = "/".join([CANONICAL_REL, name, *parts])
            if source != "/".join([CANONICAL_REL, name, installed]):
                sources[installed] = source
        else:
            raise BuildError("%s is neither a file nor a directory" % where)
    return {"source": "canonical", "root": CANONICAL_ROOT + "/" + name, "tree_sha256": None,
            "dirs": sorted(dirs), "files": dict(sorted(files.items())), "executable": sorted(executable),
            "sources": dict(sorted(sources.items()))}


def external_root(name):
    root = EXTERNAL[name]["root"]
    return Path(root) if root.startswith("/") else Path.home() / root


def walk_tree(root):
    """(dirs, files): relative posix paths of the directories, and of the files with their absolute paths. A symlink is refused."""
    dirs, files = [], {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise BuildError("symlink in external skill tree %s: %s" % (root, rel))
        if path.is_dir():
            dirs.append(rel)
        elif path.is_file():
            files[rel] = path
        else:
            raise BuildError("not a regular file or directory in %s: %s" % (root, rel))
    return dirs, files


def tree_digest(file_entries):
    lines = "".join("%s  %s\n" % (e["sha256"], e["path"]) for e in sorted(file_entries, key=lambda e: e["path"]))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def external_skill(name):
    root = external_root(name)
    if not root.is_dir():
        raise BuildError("external skill %s: no tree at %s" % (name, root))
    dirs, files = walk_tree(root)
    for rel in files:
        if any(c.isspace() for c in rel):
            raise BuildError("external skill %s: a path with whitespace cannot be written to a seat script: %r" % (name, rel))
    digests = {rel: hashlib.sha256(files[rel].read_bytes()).hexdigest() for rel in sorted(files)}
    executable = [rel for rel in sorted(files) if files[rel].stat().st_mode & 0o111]
    digest = tree_digest([{"path": rel, "sha256": digests[rel]} for rel in digests])
    if digest != EXTERNAL[name]["tree_sha256"]:
        raise BuildError("external skill %s: tree digest %s is not the reviewed %s" % (name, digest, EXTERNAL[name]["tree_sha256"]))
    return {"source": "external", "root": EXTERNAL[name]["root"], "tree_sha256": digest,
            "dirs": sorted(dirs), "files": digests, "executable": executable}


def inventory(repo, names):
    """One entry per keep name. Raises BuildError for a name with no canonical directory and no approved external source."""
    out = {}
    for name in sorted(set(names)):
        canonical = (Path(repo) / CANONICAL_REL / name).is_dir()
        if name in EXTERNAL:
            if canonical:
                raise BuildError("skill %s is both canonical and external: choose one" % name)
            out[name] = external_skill(name)
        elif canonical:
            out[name] = canonical_skill(repo, name)
        else:
            raise BuildError("keep-list skill %s has no canonical directory under %s and no approved external source" % (name, CANONICAL_REL))
    return out


def keep_names(repo):
    seats = json.loads((Path(repo) / "dot_local/share/agent-harness/seats/seats.json").read_text())["seats"]
    names = set()
    for role in ROLES:
        names.update(seats[role]["skills"]["keep"])
    return sorted(names)


def document(repo):
    return {
        "version": 2,
        "description": DESCRIPTION,
        "external_pins": EXTERNAL_PINS,
        "skills": inventory(repo, keep_names(repo)),
    }


def main(argv):
    text = json.dumps(document(REPO), indent=2, sort_keys=True) + "\n"
    if "--check" in argv:
        committed = INVENTORY.read_text() if INVENTORY.exists() else ""
        if committed != text:
            print("codex-seat-skills-build: %s is stale; run scripts/codex-seat-skills-build.py" % INVENTORY, file=sys.stderr)
            return 1
        print("codex-seat-skills-build: inventory is current")
        return 0
    INVENTORY.write_text(text)
    print("codex-seat-skills-build: wrote %s" % INVENTORY)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BuildError as err:
        print("codex-seat-skills-build: refused: %s" % err, file=sys.stderr)
        sys.exit(1)
