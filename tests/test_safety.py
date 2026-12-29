"""Data-safety regressions: retention, live sessions, restores, moves."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from asm import models
from asm.services import backup, claude_data, cleaner, codex_data, ledger, live, migrate, recovery, relocate
from tests.test_codex_data import _write_rollout_real_layout


def _rollout(sessions: Path, n: int, cwd: str = "/w/a") -> tuple[str, Path]:
    sid = f"00000000-0000-4000-8000-{n:012d}"
    f = sessions / "2026" / "06" / "01" / f"rollout-2026-06-01T09-00-00-{sid}.jsonl"
    _write_rollout_real_layout(f, sid, cwd, ["gpt-5.5"], None)
    return sid, f


@pytest.fixture
def codex_home(monkeypatch, tmp_path):
    sessions = tmp_path / ".codex" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setattr(codex_data, "CODEX_SESSIONS_DIR", sessions)
    monkeypatch.setattr(cleaner, "send2trash", lambda p: Path(p).unlink())
    monkeypatch.setattr(recovery, "send2trash", lambda p: Path(p).unlink())
    codex_data.refresh()
    return sessions


@pytest.fixture
def claude_home(monkeypatch, tmp_path):
    root = tmp_path / ".claude"
    projects = root / "projects"
    projects.mkdir(parents=True)
    monkeypatch.setattr(models, "CLAUDE_DIR", root)
    for mod in (cleaner, migrate, claude_data, backup):
        monkeypatch.setattr(mod, "PROJECTS_DIR", projects)
    monkeypatch.setattr(cleaner, "SESSION_ENV_DIR", root / "session-env")
    monkeypatch.setattr(cleaner, "TASKS_DIR", root / "tasks")
    monkeypatch.setattr(backup, "CLAUDE_DIR", root)
    monkeypatch.setattr(backup, "CLAUDE_JSON", tmp_path / ".claude.json")
    monkeypatch.setattr(backup, "BACKUP_BASE_DIR", tmp_path / "backups")
    return root


def _claude_session(projects: Path, cwd: str, sid: str) -> Path:
    f = projects / models.encode_path(cwd) / f"{sid}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"type": "user", "cwd": cwd, "sessionId": sid}) + "\n")
    return f


def _live(monkeypatch, sid: str) -> None:
    monkeypatch.setattr(live, "live_claude_sessions", lambda: {sid: {"pid": "1", "cwd": None}})


def test_bulk_trash_keeps_every_new_snapshot(monkeypatch, codex_home):
    monkeypatch.setattr(recovery, "_MAX_ITEMS", 3)
    monkeypatch.setattr(recovery, "_MAX_TOTAL_BYTES", 10)
    old = models.APP_DATA_DIR / "recovery" / "20200101-000000-000000-old"
    (old / "payload").mkdir(parents=True)
    paths = [_rollout(codex_home, n)[1] for n in range(8)]
    assert cleaner.trash_codex_sessions([str(p) for p in paths]) == [True] * 8
    assert {i.original_path for i in recovery.list_recovery_items()} == {str(p) for p in paths}
    assert not old.exists()  # only aged snapshots make room


def test_bulk_trash_skips_a_rollout_that_is_being_written(codex_home):
    busy, idle = _rollout(codex_home, 1)[1], _rollout(codex_home, 2)[1]
    with busy.open("a"):
        assert cleaner.trash_codex_sessions([busy, idle]) == [False, True]
    assert busy.exists()


def test_trashing_a_project_dir_refuses_a_live_session(monkeypatch, claude_home):
    f = _claude_session(claude_home / "projects", "/gone/wt", "live-1")
    _live(monkeypatch, "live-1")
    assert cleaner.trash_session(f.parent.name) is False
    assert f.exists()


def test_empty_task_dir_of_a_live_session_is_kept(monkeypatch, claude_home):
    (claude_home / "tasks" / "live-1").mkdir(parents=True)
    _live(monkeypatch, "live-1")
    assert cleaner.prune_empty_todo_files() == (0, 0)
    assert (claude_home / "tasks" / "live-1").exists()


def test_restores_refuse_while_sessions_are_live(monkeypatch, claude_home, codex_home):
    monkeypatch.setattr(backup, "CODEX_SESSIONS_DIR", codex_home)
    monkeypatch.setattr(backup, "CODEX_DIR", codex_home.parent)
    _claude_session(claude_home / "projects", "/w/a", "s1")
    sid, rollout = _rollout(codex_home, 1)
    sessions, full, codex = backup.create_sessions_backup(), backup.create_full_backup(), backup.create_codex_backup()
    item = recovery.create_recovery_snapshot(rollout, "codex-session")
    with rollout.open("a"):
        with pytest.raises(live.LiveSessionError):
            backup.restore_codex_backup(codex)
        assert recovery.restore_recovery_item(item, overwrite=True)[0] is False
    _live(monkeypatch, "s1")
    for restore, path in ((backup.restore_sessions_backup, sessions), (backup.restore_full_backup, full)):
        with pytest.raises(live.LiveSessionError):
            restore(path)


def test_full_backup_keeps_dangling_symlinks(claude_home):
    (claude_home / "debug").mkdir()
    (claude_home / "debug" / "latest").symlink_to(claude_home / "debug" / "gone.txt")
    path = backup.create_full_backup()
    assert path and (Path(path) / ".claude" / "debug" / "latest").is_symlink()


def test_interrupted_sessions_restore_leaves_the_live_dir_whole(monkeypatch, claude_home):
    projects = claude_home / "projects"
    for n in range(3):
        _claude_session(projects, f"/w/p{n}", f"s{n}")
    path = backup.create_sessions_backup()
    real = backup._copytree

    def interrupted(source, destination):
        if "backups" not in str(destination):
            destination.mkdir()
            raise KeyboardInterrupt
        real(source, destination)

    monkeypatch.setattr(backup, "_copytree", interrupted)
    with pytest.raises(KeyboardInterrupt):
        backup.restore_sessions_backup(path)
    assert len(list(projects.glob("*/*.jsonl"))) == 3


def test_settings_restore_writes_through_a_symlink(claude_home, tmp_path, monkeypatch):
    dotfile = tmp_path / "dotfiles" / "settings.json"
    dotfile.parent.mkdir()
    dotfile.write_text('{"v": 1}')
    link = claude_home / "settings.json"
    link.symlink_to(dotfile)
    monkeypatch.setattr(backup, "SETTINGS_FILES", [link])
    path = backup.create_settings_backup()
    dotfile.write_text('{"v": 2}')
    assert backup.restore_settings_backup(path)
    assert link.is_symlink() and json.loads(dotfile.read_text()) == {"v": 1}


def test_undoing_a_codex_move_restores_the_thread_cwd(codex_home):
    import sqlite3

    sid, rollout = _rollout(codex_home, 1)
    db = codex_home.parent / "state_5.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT)")
        conn.execute("INSERT INTO threads VALUES (?,?,?)", (sid, str(rollout), "/w/a"))
    assert codex_data.move_session(str(rollout), "/w/b")
    item = recovery.list_recovery_items()[0]
    assert recovery.restore_recovery_item(item.id, overwrite=True)[0]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT cwd FROM threads").fetchone() == ("/w/a",)


def test_moves_keep_the_session_time_and_the_ledger_follows(codex_home):
    _sid, rollout = _rollout(codex_home, 1)
    os.utime(rollout, (1_700_000_000, 1_700_000_000))
    ledger.update_codex()
    assert codex_data.move_session(str(rollout), "/w/b")  # same length: the file size does not change
    assert int(rollout.stat().st_mtime) == 1_700_000_000
    assert [r["cwd"] for r in codex_data._scanned_sessions()] == ["/w/b"]


def test_claude_moves_keep_the_session_time(monkeypatch, claude_home):
    f = _claude_session(claude_home / "projects", "/w/a", "s1")
    os.utime(f, (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr(cleaner, "send2trash", lambda p: Path(p).unlink())
    assert migrate.migrate_sessions("/w/a", "/w/b").success
    moved = claude_home / "projects" / models.encode_path("/w/b") / "s1.jsonl"
    assert int(moved.stat().st_mtime) == 1_700_000_000


def test_available_projects_show_the_recorded_path(claude_home):
    _claude_session(claude_home / "projects", "/w/my-app", "s1")
    assert migrate.get_available_projects() == [("-w-my-app", "/w/my-app")]


def test_relocate_leaves_a_colliding_projects_sessions(monkeypatch, claude_home, codex_home, tmp_path):
    projects = claude_home / "projects"
    old = tmp_path / "my-app"
    old.mkdir()
    _claude_session(projects, str(old), "mine")
    _claude_session(projects, str(tmp_path / "my_app"), "other")
    monkeypatch.setattr(claude_data, "CLAUDE_JSON", tmp_path / ".claude.json")
    (tmp_path / ".claude.json").write_text(json.dumps({"projects": {str(old): {}}}))
    p = relocate.plan(str(old), str(tmp_path / "moved"))
    assert [ids for _o, _n, ids in p.claude_projects] == [["mine"]]


def test_relocate_checks_transcripts_before_moving_the_folder(monkeypatch, claude_home, codex_home, tmp_path):
    projects = claude_home / "projects"
    old = tmp_path / "app"
    old.mkdir()
    f = _claude_session(projects, str(old), "torn")
    f.write_text(f.read_text() + '{"type": "assist')
    monkeypatch.setattr(claude_data, "CLAUDE_JSON", tmp_path / ".claude.json")
    (tmp_path / ".claude.json").write_text(json.dumps({"projects": {str(old): {}}}))
    with pytest.raises(ValueError):
        relocate.apply(relocate.plan(str(old), str(tmp_path / "moved")))
    assert old.is_dir()


def test_moving_a_rollout_with_a_lone_surrogate_fails_cleanly(codex_home):
    _sid, rollout = _rollout(codex_home, 1)
    rollout.write_text(rollout.read_text() + '{"type": "event_msg", "payload": {"m": "\\ud83d"}}\n')
    before = rollout.read_bytes()
    codex_data.move_session(str(rollout), "/w/b")
    assert not list(rollout.parent.glob("*.tmp"))
    assert rollout.exists() and (rollout.read_bytes() == before or b"/w/b" in rollout.read_bytes())
