"""Give a disposable checkout the compiled selector through its normal archive cache."""
import os
import runpy
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def seed(root, binary, cache):
    name = "test-changed"
    blood = runpy.run_path(str(ROOT / "scripts/blood.py"))
    if root != ROOT:
        shutil.copy(ROOT / "scripts/blood.py", root / "scripts")
        shutil.copytree(ROOT / "blood" / name, root / "blood" / name, ignore=shutil.ignore_patterns(".blood"))
    plat = blood["host_platform"]()
    stamp = blood["expected_source_hashes"](root)[name]
    directory = cache / "blood" / name
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / "fixture.tar.gz"
    blood["_write_deterministic_tar_gz"](archive, name, Path(binary))
    digest = blood["sha256_file"](archive)
    archive.replace(directory / f"{digest}.tar.gz")
    with (root / "scripts/ci-tool-pins.txt").open("a") as pins:
        pins.write(f"{name} fixture {plat} fixture/repo {name}-{stamp[:12]}-{plat}.tar.gz {digest} {name}\n")


def install_fixture(root):
    if binary := os.environ.get("TEST_CHANGED_FIXTURE"):
        seed(root, binary, Path(os.environ["XDG_CACHE_HOME"]))
    else:
        shutil.copy(ROOT / "scripts/blood.py", root / "scripts")
