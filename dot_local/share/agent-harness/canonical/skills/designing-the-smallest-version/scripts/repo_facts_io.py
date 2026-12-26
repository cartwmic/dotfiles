"""Extract the selected revision for either repository report."""
import os
from pathlib import Path
import sys
import tarfile


def unpack(archive, tree):
    """Git archives contain files, directories and links. Never extract a symlink."""
    tree.mkdir()
    tree = tree.resolve()
    links = {}
    with tarfile.open(archive) as bundle:
        for member in bundle:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("archive path outside revision")
            if member.issym():
                target = Path(member.linkname)
                resolved = (tree / path.parent / target).resolve()
                if target.is_absolute() or not resolved.is_relative_to(tree):
                    raise ValueError("link outside revision")
                links[tree / path] = resolved
                continue
            if not (member.isfile() or member.isdir()):
                raise ValueError("unexpected archive entry")
            # Only plain paths under a newly created directory reach old versions of tarfile.
            bundle.extract(member, tree, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))

    # A tracked script may have several command names. Only link to regular
    # files already extracted inside this new tree, never to a host path.
    for alias, target in links.items():
        seen = set()
        while target in links and target not in seen:
            seen.add(target)
            target = links[target]
        if target.is_file():
            os.link(target, alias)


if __name__ == "__main__":
    try:
        unpack(Path(sys.argv[1]), Path(sys.argv[2]))
    except (ValueError, OSError, tarfile.TarError) as error:
        sys.exit(f"repo_facts: {error}")
