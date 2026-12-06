"""Guard the react-router lockfile pin for CVE-2026-139995 and CVE-2026-139996."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PNPM_LOCK_PATH = REPO_ROOT / "frontend" / "pnpm-lock.yaml"
FIXED_VERSION = (7, 18, 5)


def _version_tuple(spec: str) -> tuple[int, ...]:
    version = spec.split("(", 1)[0].split("@")[-1]
    return tuple(int(part) for part in version.split("."))


def test_react_router_lock_is_at_least_advisory_fix() -> None:
    lock = yaml.safe_load(PNPM_LOCK_PATH.read_text(encoding="utf-8"))
    importer = lock["importers"]["."]["dependencies"]["react-router-dom"]
    assert _version_tuple(importer["version"]) >= FIXED_VERSION

    router_packages = [
        name for name in lock["packages"] if name.startswith("react-router@")
    ]
    assert router_packages
    assert min(_version_tuple(name) for name in router_packages) >= FIXED_VERSION

    router_dom = next(
        entry
        for name, entry in lock["snapshots"].items()
        if name.startswith("react-router-dom@")
    )
    assert _version_tuple(router_dom["dependencies"]["react-router"]) >= FIXED_VERSION
