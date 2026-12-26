"""Personal launcher adapter. Share archive handling with Blood without changing the work script."""
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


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


def fallback():
    sys.path.insert(0, str(Path(__file__).parent))
    import repo_facts as report

    def extract(repo, sha, tmp):
        archive = Path(tmp) / "archive.tar"
        tree = Path(tmp) / "tree"
        try:
            subprocess.run(["git", "-C", repo, "archive", "--format=tar", "--output=" + str(archive), sha],
                           check=True)
            unpack(archive, tree)
        except (ValueError, OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
            raise RuntimeError(str(error)) from error
        return str(tree)

    write = report.publish

    def publish(out, text, force):
        if force:
            return write(out, text, True)
        try:
            with tempfile.TemporaryDirectory(dir=Path(out).absolute().parent) as directory:
                saved = Path(directory) / "facts"
                result = write(saved, text, False)
                if isinstance(result, report.Written):
                    os.link(saved, out)
                return result
        except FileExistsError:
            return report.Refused(report.already_exists(out))
        except OSError as exc:
            return report.Failed(f"cannot write --out: {exc.strerror or exc}")

    report.extract = extract
    report.publish = publish
    sys.argv[0] = report.__file__
    return report.main()


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--fallback"]:
            del sys.argv[1]
            sys.exit(fallback())
        unpack(Path(sys.argv[1]), Path(sys.argv[2]))
    except (ValueError, OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
        sys.exit(f"repo_facts: {error}")
