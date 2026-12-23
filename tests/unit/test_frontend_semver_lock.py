"""Guard the frontend lockfile against the semver range-parser ReDoS."""

from __future__ import annotations

import re
from pathlib import Path

LOCK_PATH = Path(__file__).resolve().parents[2] / "frontend" / "pnpm-lock.yaml"
_SEMVER_KEY = re.compile(r"^  semver@(\d+)\.(\d+)\.(\d+):", re.MULTILINE)

# CVE-2026-137201 is fixed in 6.3.2 and 7.8.6.
_MIN_BY_MAJOR = {6: (3, 2), 7: (8, 6)}


def test_frontend_lock_semver_is_past_range_parser_redos() -> None:
    versions = {
        (int(major), int(minor), int(patch))
        for major, minor, patch in _SEMVER_KEY.findall(LOCK_PATH.read_text(encoding="utf-8"))
    }
    assert versions, "expected semver packages in the frontend lockfile"
    assert (6, 3, 1) not in versions
    assert (7, 7, 4) not in versions
    for major, minor, patch in versions:
        floor = _MIN_BY_MAJOR.get(major)
        assert floor is not None, f"unexpected semver {major}.{minor}.{patch}"
        assert (minor, patch) >= floor, f"semver {major}.{minor}.{patch} is still vulnerable"
