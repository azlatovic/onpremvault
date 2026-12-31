"""The locked packages fit pyproject.toml, and every one of them has a hash."""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement  # comes with pytest

ROOT = Path(__file__).parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
EXTRAS = PROJECT["project"]["optional-dependencies"]
HOW = "run: python tools/lock_requirements.py"


def locked(name: str) -> dict[str, str]:
    lines = (ROOT / name).read_text().replace("\\\n", "").splitlines()
    found = {}
    for line in lines:
        if not line.startswith("#"):
            match = re.fullmatch(r"([a-z0-9.-]+)==(\S+) +--hash=sha256:[0-9a-f]{64}", line)
            assert match, line
            found[match[1]] = match[2]
    return found


@pytest.mark.parametrize(
    ("file", "needed"),
    [
        (
            "requirements.lock",
            [
                *PROJECT["project"]["dependencies"],
                *EXTRAS["web"],
                *PROJECT["build-system"]["requires"],
            ],
        ),
        ("requirements-dev.lock", EXTRAS["dev"]),
    ],
)
def test_lock_fits_the_project(file: str, needed: list[str]) -> None:
    versions = locked(file)
    for text in needed:
        requirement = Requirement(text)
        assert requirement.name.lower() in versions, f"{requirement.name} is missing; {HOW}"
        assert versions[requirement.name.lower()] in requirement.specifier, f"{text}; {HOW}"


def test_one_version_of_everything() -> None:
    assert not locked("requirements.lock").keys() & locked("requirements-dev.lock").keys()


def test_installers_use_only_the_lock() -> None:
    for path in ("deploy/proxmox/setup.sh", "deploy/systemd-user/install.sh"):
        text = (ROOT / path).read_text().replace("\\\n", " ")
        installs = [line for line in text.splitlines() if " -m pip install " in line]
        assert len(installs) == 2, path
        packages, program = installs
        assert "--require-hashes" in packages and "requirements.lock" in packages
        assert "--only-binary :all:" in packages
        assert {"--no-index", "--no-deps", "--no-build-isolation"} <= set(program.split())
