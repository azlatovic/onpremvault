#!/usr/bin/env python3
"""Write requirements.lock: the exact packages of an installation, each with its hash.

    python tools/lock_requirements.py

Run it after changing the dependencies in pyproject.toml, and from time to time to get newer
versions; then read the difference, run the tests and commit it. It asks PyPI with pip, installs
nothing, and needs the platform of the servers: Python 3.13 on x86_64 Linux.

requirements.lock      what a server gets: the dependencies, the extra "web", and the build tool
requirements-dev.lock  the additional packages for tests
"""

import json
import platform
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = "# Written by tools/lock_requirements.py; do not edit.\n"


def resolve(requirements: list[str], constraints: str = "") -> dict[str, tuple[str, str]]:
    """Return version and SHA-256 of everything that pip would install, by name."""
    with tempfile.TemporaryDirectory() as folder:
        report, limits = Path(folder, "report.json"), Path(folder, "constraints.txt")
        limits.write_text(constraints)
        subprocess.run(
            [
                *(sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"),
                *("--dry-run", "--ignore-installed", "--only-binary", ":all:"),
                *("--report", report, "--constraint", limits, *requirements),
            ],
            check=True,
        )
        found = {}
        for package in json.loads(report.read_text())["install"]:
            meta = package["metadata"]
            digest = package["download_info"]["archive_info"]["hashes"]["sha256"]
            found[meta["name"].lower().replace("_", "-")] = (meta["version"], digest)
    return found


def write(path: Path, packages: dict[str, tuple[str, str]]) -> None:
    lines = [
        f"{name}=={version} \\\n    --hash=sha256:{digest}\n"
        for name, (version, digest) in sorted(packages.items())
    ]
    path.write_text(HEADER + "".join(lines))
    print(f"{path.name}: {len(packages)} packages")


def main() -> int:
    if sys.version_info[:2] != (3, 13) or (sys.platform, platform.machine()) != ("linux", "x86_64"):
        print("ERROR: run this with Python 3.13 on x86_64 Linux", file=sys.stderr)
        return 2
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    extras = project["project"]["optional-dependencies"]
    needed = [
        *(
            *project["project"]["dependencies"],
            *extras["web"],
            *project["build-system"]["requires"],
        ),
    ]
    server = resolve(needed)
    same = "".join(f"{name}=={version}\n" for name, (version, _) in server.items())
    tests = resolve(extras["dev"], same)
    write(ROOT / "requirements.lock", server)
    write(ROOT / "requirements-dev.lock", {k: v for k, v in tests.items() if k not in server})
    return 0


if __name__ == "__main__":
    sys.exit(main())
