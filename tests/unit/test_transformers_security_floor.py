"""Guard the transformers security floor that closes CVE-2026-145808."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
UV_LOCK_PATH = REPO_ROOT / "uv.lock"
MIN_TRANSFORMERS = (5, 25, 0)


def _version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in raw.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def test_pyproject_requires_patched_transformers() -> None:
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    constraints = pyproject["tool"]["uv"]["constraint-dependencies"]
    assert "transformers>=5.25.0" in constraints


def test_lockfile_pins_patched_transformers() -> None:
    lock = tomllib.loads(UV_LOCK_PATH.read_text(encoding="utf-8"))
    versions = [pkg["version"] for pkg in lock["package"] if pkg["name"] == "transformers"]
    assert versions, "transformers missing from uv.lock"
    assert all(_version_tuple(version) >= MIN_TRANSFORMERS for version in versions)


def test_installed_transformers_meets_security_floor() -> None:
    from importlib.metadata import version

    assert _version_tuple(version("transformers")) >= MIN_TRANSFORMERS
