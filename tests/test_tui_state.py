"""TUI and CLI state bugs: acting on the wrong row, crashes on user text, output shape."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from textual.widgets import DataTable

from asm.services import codex_data
from tests.test_cli import _run
from tests.test_codex_data import _write_rollout_real_layout
from tests.test_e2e_tui import _run_app, _tree_node
from tests.test_feature_smoke import _setup_fake_claude

USAGE = {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1, "total_tokens": 11}


async def _settle(pilot, seconds=0.5):
    await pilot.pause()
    await asyncio.sleep(seconds)
    await pilot.pause()


def _toasts(app) -> list[str]:
    return [n.message for n in app._notifications]


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    return _setup_fake_claude(monkeypatch, tmp_path)


@pytest.fixture
def codex(monkeypatch, tmp_path, env):
    root = tmp_path / "codex-sessions"
    root.mkdir()
    monkeypatch.setattr(codex_data, "CODEX_SESSIONS_DIR", root)
    codex_data.refresh()

    def add(n: int, cwd: str) -> str:
        sid = f"00000000-0000-4000-8000-{n:012d}"
        _write_rollout_real_layout(
            root / "2026" / "07" / "01" / f"rollout-2026-07-01T09-00-00-{sid}.jsonl", sid, cwd, ["gpt-5.5"], USAGE)
        return sid

    return add


async def _open_projects(app, pilot, path: str):
    await pilot.press("f2")
    await _settle(pilot)
    tree = app.query_one("#project-tree")
    tree.focus()
    node = _tree_node(tree, ("project", path))
    parent = node.parent
    while parent is not None:
        parent.expand()
        parent = parent.parent
    node.expand()
    await _settle(pilot)
    return app.query_one("ProjectsPane"), tree, _tree_node(tree, ("project", path))


def test_d_offers_the_row_under_the_cursor_not_the_last_opened_one(monkeypatch, tmp_path, codex):
    codex(1, "/w/two")
    codex(2, "/w/two")

    async def body(app, pilot):
        pane, tree, node = await _open_projects(app, pilot, "/w/two")
        first, second = node.children
        tree.move_cursor(first)
        await pilot.press("enter")
        await _settle(pilot)
        assert pane._preview_target[0] == first.data[1]
        await pilot.press("down", "d")
        await pilot.pause()
        assert second.data[1][:16] in app.screen.message
        await pilot.press("y")
        await _settle(pilot, 1)
        assert [n.data[1] for n in node.children] == [first.data[1]]
        assert [s.session_id for s, _ in pane._loaded_rows["/w/two"]] == [first.data[1]]

    _run_app(body)


def test_refresh_keeps_open_nodes_and_large_nodes_page_their_rows(monkeypatch, tmp_path, codex):
    monkeypatch.setattr("asm.screens.projects._ROWS", 2)
    for n in range(5):
        codex(n, "/w/big")

    async def body(app, pilot):
        pane, tree, node = await _open_projects(app, pilot, "/w/big")
        assert [c.data[0] for c in node.children] == ["session", "session", "more"]
        tree.move_cursor(node.children[-1])
        await pilot.press("enter")
        await _settle(pilot)
        assert [c.data[0] for c in node.children] == ["session"] * 4 + ["more"]
        tree.move_cursor(node.children[1])
        pane._set_project_costs({"/w/big": 3.0})  # lands after the tree is shown
        await _settle(pilot)
        rebuilt = _tree_node(tree, ("project", "/w/big"))
        assert rebuilt is not node and rebuilt.is_expanded and "$3.00" in rebuilt.label.plain
        assert tree.cursor_node.data == node.children[1].data
        await pilot.press("r")
        await _settle(pilot, 1)
        assert _tree_node(tree, ("project", "/w/big")).is_expanded

    _run_app(body)


def test_config_removal_is_refused_while_sessions_remain(monkeypatch, tmp_path, env):

    async def body(app, pilot):
        pane = app.query_one("ProjectsPane")
        pane._selected_project_path = env["project_a"]
        pane.action_remove_config()
        await pilot.pause()
        assert len(app.screen_stack) == 1

    _run_app(body)


def test_a_failed_background_read_becomes_a_toast(monkeypatch, tmp_path, codex):
    monkeypatch.setattr("asm.screens.artifacts.list_artifacts", lambda: (_ for _ in ()).throw(OSError("bad [/x] file")))

    async def body(app, pilot):
        await pilot.press("f7")
        await _settle(pilot)
        assert app.is_running and "bad [/x] file" in _toasts(app)

    _run_app(body)


def test_dashboard_without_the_requested_source_shows_the_rest(monkeypatch, tmp_path):
    from asm.app import CCTuiApp

    monkeypatch.setattr(codex_data, "CODEX_SESSIONS_DIR", tmp_path / "absent")

    async def run():
        app = CCTuiApp(source="codex")
        async with app.run_test(size=(140, 45)) as pilot:
            await _settle(pilot, 1)
            assert app.query_one("DashboardPane")._source == "all"
            assert "rates:" in str(app.query_one("#dash-header").render())

    asyncio.run(run())


def test_markup_in_titles_and_folder_names_is_shown_literally(monkeypatch, tmp_path, codex, env):
    from asm.services.artifacts import ArtifactInfo

    codex(1, "/w/[slug]")
    monkeypatch.setattr("asm.screens.artifacts.list_artifacts", lambda: [ArtifactInfo(url="u", title="notes [/v2] plan")])

    async def body(app, pilot):
        _pane, _tree, node = await _open_projects(app, pilot, "/w/[slug]")
        assert "[slug]" in node.label.plain
        await pilot.press("f7")
        await _settle(pilot)
        migrate = app.query_one("MigratePane")
        migrate._source_hint = env["project_a"]
        migrate._populate_session_table(env["project_a"], [("s1", "", "fix [/api] route", "")])
        await _settle(pilot)
        assert app.is_running

    _run_app(body)


def test_import_rows_do_not_survive_a_direction_change(monkeypatch, tmp_path):

    async def body(app, pilot):
        pane = app.query_one("AgentImportPane")
        monkeypatch.setattr(pane, "refresh_data", lambda: None)  # the new list has not landed yet
        pane._rows = [("a", "", True, object()), ("b", "", True, object()), ("c", "", True, object())]
        pane._refresh_view()
        table = pane.query_one("#import-table", DataTable)
        table.move_cursor(row=2)
        pane.action_toggle()
        assert table.cursor_row == 2 and pane._selected == {"c"} and table.get_row_at(2)[0] == "*"
        pane.action_pick(3)
        pane.action_run_import()
        await pilot.pause()
        assert len(app.screen_stack) == 1 and pane._rows == []

    _run_app(body)


def test_a_slow_source_does_not_replace_the_newer_one(monkeypatch, tmp_path):

    async def body(app, pilot):
        pane = app.query_one("MigratePane")
        pane._source_encoded, pane._source_hint = "-new", "/new"
        pane._on_sessions_loaded("-new", "/new", [("n1", "", "", "")])
        pane._on_sessions_loaded("-old", "/old", [("o1", "", "", "")])
        assert list(pane._session_rows) == ["n1"]

    _run_app(body)


def test_codex_move_expands_a_home_relative_destination(monkeypatch, tmp_path, codex):
    monkeypatch.setenv("HOME", str(tmp_path))
    sid = codex(1, "/w/a")
    assert codex_data.move_session(codex_data.find_session(sid).project_dir, "~/proj")
    assert codex_data.find_session(sid).cwd == str(tmp_path / "proj")


def test_trash_json_is_one_document_and_a_bad_id_does_not_stop_the_rest(monkeypatch, capsys, tmp_path, codex, env):
    a, b = codex(1, "/w/a"), codex(2, "/w/a")
    code, out = _run(monkeypatch, capsys, "trash", "00000000", a, env["session_id"], b, "--yes", "--json")
    rows = json.loads(out)
    assert code == 1
    assert "matches several" in rows[0]["error"]
    assert [r.get("trashed") for r in rows[1:]] == [True, True, True]


@pytest.mark.parametrize("argv", [
    ("preview", "nope", "--json"), ("import", "session", "nope", "--json"), ("import", "session", "--json"),
    ("backup", "restore", "--json"), ("clean", "todos", "--yes", "--json"),
])
def test_json_output_is_always_one_object(monkeypatch, capsys, tmp_path, argv):
    _code, out = _run(monkeypatch, capsys, *argv)
    assert isinstance(json.loads(out), dict)


def test_source_before_the_subcommand_is_honoured(monkeypatch, capsys, tmp_path, codex):
    codex(1, "/w/a")
    _code, out = _run(monkeypatch, capsys, "--source", "codex", "find", "--json")
    assert {row["source"] for row in json.loads(out)} == {"codex"}


def test_projects_sharing_a_session_folder_do_not_break_the_listing(monkeypatch, capsys, tmp_path, env):
    from asm.services import claude_data

    data = json.loads(Path(claude_data.CLAUDE_JSON).read_text())
    data["projects"] |= {"/w/x-y": {}, "/w/x/y": {}}
    Path(claude_data.CLAUDE_JSON).write_text(json.dumps(data))
    code, out = _run(monkeypatch, capsys, "find", "--json")
    assert code == 0 and env["session_id"] in {row["session_id"] for row in json.loads(out)}
