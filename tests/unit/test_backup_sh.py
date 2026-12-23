"""Backup copy stays restorable under setgid sources and RestrictSUIDSGID."""

from __future__ import annotations

import os
import pwd
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKUP_SH = ROOT / "scripts" / "backup.sh"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _run(src: Path, dest: Path, command: str) -> subprocess.CompletedProcess[str]:
    env = os.environ | {"LITREVIEW_RUNS_DIR": str(src), "LITREVIEW_BACKUP_DIR": str(dest)}
    return subprocess.run(["bash", str(BACKUP_SH), command], capture_output=True, text=True, env=env)


def test_backup_run_copies_setgid_tree_and_sqlite_snapshot(tmp_path: Path) -> None:
    src, dest = tmp_path / "runs", tmp_path / "backup"
    day = src / "2026-12-22"
    (day / "nested").mkdir(parents=True)
    dest.mkdir()
    dest.chmod(0o2770)
    (day / "note.json").write_text('{"ok": true}\n', encoding="utf-8")
    (day / "nested" / "x.txt").write_text("nested\n", encoding="utf-8")
    conn = sqlite3.connect(day / "runtime.db")
    conn.execute("create table t(x integer)")
    conn.execute("insert into t values (1)")
    conn.commit()
    conn.close()
    (day / "runtime.db-wal").write_bytes(b"wal")
    for folder in (src, day, day / "nested"):
        folder.chmod(0o2770)

    text = BACKUP_SH.read_text(encoding="utf-8")
    run_fn = text.split("cmd_run() {", 1)[1].split("cmd_repair_modes() {", 1)[0]
    assert "copy_runs_tree" in run_fn and "rsync -a" not in run_fn
    assert "repair-modes" in (ROOT / "docs" / "SCRIPTS.md").read_text(encoding="utf-8")

    result = _run(src, dest, "run")
    assert result.returncode == 0, result.stderr + result.stdout
    copied = dest / "2026-12-22"
    assert (copied / "note.json").read_text(encoding="utf-8") == '{"ok": true}\n'
    assert (copied / "nested" / "x.txt").read_text(encoding="utf-8") == "nested\n"
    assert not (copied / "runtime.db-wal").exists()
    conn = sqlite3.connect(copied / "runtime.db")
    assert conn.execute("select x from t").fetchone() == (1,)
    conn.close()
    assert _mode(copied) & 0o050 == 0o050
    assert (dest / ".last_backup").is_file()


def test_repair_modes_makes_owner_only_backup_group_readable(tmp_path: Path) -> None:
    src, dest = tmp_path / "runs", tmp_path / "backup"
    src.mkdir()
    day = dest / "2026-12-22"
    day.mkdir(parents=True)
    note = day / "note.json"
    note.write_text("{}\n", encoding="utf-8")
    dest.chmod(0o2700)
    day.chmod(0o2700)
    note.chmod(0o600)
    result = _run(src, dest, "repair-modes")
    assert result.returncode == 0, result.stderr + result.stdout
    assert _mode(dest) & 0o050 == 0o050
    assert _mode(day) & 0o050 == 0o050
    assert _mode(note) & 0o040 == 0o040


def _hardening_available() -> bool:
    if not shutil.which("systemd-run") or not shutil.which("sudo"):
        return False
    try:
        pwd.getpwnam("apps")
    except KeyError:
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _hardening_available(), reason="needs sudo, systemd-run, and user apps")
def test_backup_run_succeeds_under_restrict_suidsgid() -> None:
    work = Path("/tmp") / f"litreview-backup-harden-{os.getpid()}"
    src, dest, script = work / "runs", work / "backup", work / "backup.sh"
    sudo = ["sudo", "-n"]
    try:
        subprocess.run([*sudo, "rm", "-rf", str(work)], check=False)
        subprocess.run([*sudo, "mkdir", "-p", str(src / "2026-12-22"), str(dest)], check=True)
        subprocess.run([*sudo, "cp", str(BACKUP_SH), str(script)], check=True)
        seed = (
            'day="$1/2026-12-22"; printf \'{"ok": true}\\n\' > "$day/note.json"; '
            'sqlite3 "$day/runtime.db" "create table t(x integer); insert into t values (1);"; '
            'chmod 2770 "$1" "$day" "$2"; chmod 0660 "$day/note.json" "$day/runtime.db"'
        )
        subprocess.run([*sudo, "bash", "-lc", seed, "seed", str(src), str(dest)], check=True)
        subprocess.run([*sudo, "chown", "-R", "apps:apps", str(work)], check=True)
        subprocess.run([*sudo, "chmod", "0755", str(work), str(script)], check=True)
        cmd = (
            f"systemd-run --wait --collect --pipe --uid=apps --gid=apps "
            f"-p RestrictSUIDSGID=yes -p NoNewPrivileges=yes -p UMask=0027 "
            f"-p ProtectSystem=strict -p ReadWritePaths={work} "
            f"/usr/bin/env LITREVIEW_RUNS_DIR={src} LITREVIEW_BACKUP_DIR={dest} "
            f"/bin/bash {script} run"
        )
        hardened = subprocess.run([*sudo, "bash", "-lc", cmd], capture_output=True, text=True)
        assert hardened.returncode == 0, hardened.stderr + hardened.stdout
        copied = dest / "2026-12-22"
        mode = int(subprocess.check_output([*sudo, "stat", "-c", "%a", str(copied)], text=True).strip(), 8)
        assert mode & 0o050 == 0o050, oct(mode)
        if "apps" in subprocess.check_output(["id", "-nG"], text=True).split():
            assert (copied / "note.json").read_text(encoding="utf-8") == '{"ok": true}\n'
            conn = sqlite3.connect(f"file:{copied / 'runtime.db'}?mode=ro", uri=True)
            assert conn.execute("select x from t").fetchone() == (1,)
            conn.close()
    finally:
        subprocess.run([*sudo, "rm", "-rf", str(work)], check=False)
