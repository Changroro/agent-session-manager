"""Costs and session reads that real data proved wrong."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from asm.services import artifacts, claude_data, codex_data, ledger, pricing, search

M = 1_000_000


@pytest.fixture
def sessions(monkeypatch, tmp_path):
    root = tmp_path / ".codex" / "sessions"
    root.mkdir(parents=True)
    monkeypatch.setattr(codex_data, "CODEX_SESSIONS_DIR", root)
    monkeypatch.setattr(pricing, "_openai_rates_for", lambda model: {"cheap": (1.0, 0.0, 0.0)}.get(model, (10.0, 0.0, 0.0)))
    codex_data.refresh()
    return root


def _write(root: Path, n: int, events: list[tuple], start="T0", **meta) -> Path:
    """``events``: ("model", name) or (timestamp, total input tokens, last input tokens)."""
    sid = f"00000000-0000-4000-8000-{n:012d}"
    lines = [{"timestamp": start, "type": "session_meta",
              "payload": {"id": sid, "timestamp": "2026-06-01T09:00:00Z", "cwd": "/w/a", **meta}}]
    for e in events:
        if e[0] == "model":
            lines.append({"timestamp": "T", "type": "turn_context", "payload": {"model": e[1]}})
        else:
            lines.append({"timestamp": e[0], "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": e[1]}, "last_token_usage": {"input_tokens": e[2]}}}})
    f = root / "2026" / "06" / "01" / f"rollout-2026-06-01T09-00-00-{sid}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return f


def _cost() -> float:
    codex_data.refresh()
    return round(codex_data.get_usage_data()["total_cost"], 4)


def test_resumed_thread_does_not_recount_the_inherited_total(sessions):
    _write(sessions, 1, [("model", "big"), ("T1", 101 * M, 1 * M), ("T2", 103 * M, 2 * M)])
    assert _cost() == 30.0


def test_fork_does_not_recount_copied_history(sessions):
    _write(sessions, 1, [("model", "big"), ("T0", 1 * M, 1 * M), ("T0", 5 * M, 4 * M), ("T9", 6 * M, 1 * M)],
           forked_from_id="parent")
    assert _cost() == 10.0


def test_each_model_is_priced_for_its_own_turns(sessions):
    _write(sessions, 1, [("model", "big"), ("T1", 1 * M, 1 * M), ("model", "cheap"), ("T2", 3 * M, 2 * M)])
    assert _cost() == 12.0


def test_archived_rollouts_are_priced_once(sessions):
    f = _write(sessions, 1, [("model", "big"), ("T1", 1 * M, 1 * M)])
    assert _cost() == 10.0
    archive = sessions.parent / "archived_sessions"
    archive.mkdir()
    f.rename(archive / f.name)
    assert _cost() == 10.0
    _write(sessions, 2, [("model", "big"), ("T1", 1 * M, 1 * M)]).rename(archive / f.name.replace("1.jsonl", "2.jsonl"))
    assert _cost() == 20.0


def test_a_damaged_codex_session_is_skipped_until_it_is_readable(sessions):
    _write(sessions, 1, [("model", "big"), ("T1", 1 * M, 1 * M)])
    f = _write(sessions, 2, [("model", "big"), ("T1", 1 * M, 1 * M)])
    whole = f.read_text()
    f.write_text(whole.replace('"session_meta"', '"session', 1))
    assert _cost() == 10.0 and str(f) in ledger.skipped
    f.write_text(whole)
    assert _cost() == 20.0 and not ledger.skipped


def _claude(path: Path, *messages: tuple[str, int, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({
        "type": "assistant", "timestamp": "2026-07-01T10:00:00Z",
        "message": {"id": mid, "model": "claude-opus-4-6", "usage": {"input_tokens": tokens, "output_tokens": 0, **extra}},
    }) + "\n" for mid, tokens, extra in messages))


def test_a_line_still_being_written_does_not_hide_the_session(sessions):
    f = _write(sessions, 1, [("model", "big"), ("T1", 1 * M, 1 * M)])
    with f.open("a") as fh:
        fh.write('{"timestamp": "T2", "type": "event_m')
    assert _cost() == 10.0 and not ledger.skipped
    assert codex_data.get_session_messages("00000000-0000-4000-8000-000000000001", str(f)) == []


def test_a_damaged_claude_transcript_does_not_hide_the_others(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_data, "PROJECTS_DIR", tmp_path)
    _claude(tmp_path / "-p" / "ok.jsonl", ("m1", M, {}))
    (tmp_path / "-p" / "torn.jsonl").write_text('{"type": "assist\n')
    ledger.update_claude()
    assert set(ledger.claude_records()) == {"m1"}
    assert list(ledger.skipped) == [str(tmp_path / "-p" / "torn.jsonl")]


def test_claude_cost_follows_the_message_not_the_file(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_data, "PROJECTS_DIR", tmp_path)
    rates = {"now": 10.0}
    monkeypatch.setattr(pricing, "_rates_for", lambda model: (rates["now"], 0.0, 0.0, 0.0))
    _claude(tmp_path / "-a" / "s.jsonl", ("m1", M, {}), ("streaming", 1, {}))
    ledger.update_claude()
    rates["now"] = 30.0
    (tmp_path / "-a" / "s.jsonl").unlink()
    _claude(tmp_path / "-b" / "s.jsonl", ("m1", M, {}), ("streaming", M, {}))
    ledger.update_claude()
    records = ledger.claude_records()
    assert round(records["m1"]["cost"], 2) == 10.0
    assert round(records["streaming"]["cost"], 2) == 30.0


def test_one_hour_cache_writes_cost_twice_the_input_rate():
    usage = {"cache_creation_input_tokens": 3 * M,
             "cache_creation": {"ephemeral_1h_input_tokens": 2 * M, "ephemeral_5m_input_tokens": M}}
    assert pricing.calc_cost(usage, "claude-opus-4-6") == pytest.approx(2 * 10.0 + 6.25)


@pytest.mark.parametrize(("model", "rate"), [
    ("claude-opus-4-20250514", 15.0), ("claude-3-opus-20240229", 15.0), ("claude-3-5-sonnet-20241022", 3.0),
])
def test_older_claude_models_have_their_own_rate(model, rate):
    assert pricing.calc_cost({"input_tokens": M}, model) == pytest.approx(rate)


@pytest.mark.parametrize(("model", "rate"), [("team/gpt-5.5", 5.0), ("o3", 2.0), ("o4-mini", 1.1)])
def test_routed_and_o_series_models_have_their_own_rate(model, rate):
    assert pricing.calc_openai_cost({"input_tokens": M}, model) == pytest.approx(rate)


@pytest.mark.parametrize("ripgrep", [True, False])
@pytest.mark.parametrize("query", ['say "hello', "first second", "C:\\temp"])
def test_body_search_sees_through_json_escapes(monkeypatch, tmp_path, ripgrep, query):
    monkeypatch.setattr(search, "PROJECTS_DIR", tmp_path)
    if not ripgrep:
        monkeypatch.setattr(search.shutil, "which", lambda name: None)
    (tmp_path / ".gitignore").write_text("*\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / "-p").mkdir()
    (tmp_path / "-p" / "s1.jsonl").write_text(json.dumps({"text": 'say "hello" first\nsecond C:\\temp'}) + "\n")
    assert [sid for sid, _ in search.iter_claude_hits(query)] == ["s1"]


def test_a_replayed_artifact_call_does_not_break_the_list(monkeypatch, tmp_path):
    monkeypatch.setattr(artifacts, "PROJECTS_DIR", tmp_path)
    call = {"type": "assistant", "timestamp": "2026-07-01T10:00:00Z", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Artifact", "input": {"title": "x"}}]}}
    (tmp_path / "-p").mkdir()
    (tmp_path / "-p" / "s.jsonl").write_text((json.dumps(call, separators=(",", ":")) + "\n") * 2)
    assert artifacts.list_artifacts() == []


def test_trashing_a_codex_session_removes_its_cost_and_restoring_brings_it_back(sessions):
    from asm.services import cleaner, recovery

    f = _write(sessions, 1, [("model", "big"), ("T1", 1 * M, 1 * M)])
    _write(sessions, 2, [("model", "big"), ("T1", 2 * M, 2 * M)])
    assert _cost() == 30.0
    assert cleaner.trash_codex_session(f)
    assert _cost() == 20.0
    assert recovery.restore_recovery_item(recovery.list_recovery_items()[0].id)[0]
    assert _cost() == 30.0


@pytest.fixture
def claude_projects(monkeypatch, tmp_path):
    from asm import models
    from asm.services import cleaner, migrate

    root = tmp_path / ".claude" / "projects"
    root.mkdir(parents=True)
    monkeypatch.setattr(models, "CLAUDE_DIR", root.parent)
    for module in (claude_data, cleaner, migrate):
        monkeypatch.setattr(module, "PROJECTS_DIR", root)
    monkeypatch.setattr(claude_data, "CLAUDE_JSON", tmp_path / "none.json")
    return root


def _recorded() -> set[str]:
    claude_data.refresh_usage_cache()
    return set(claude_data._collect_msg_usage())


def test_trashing_a_claude_session_removes_its_cost_only(claude_projects):
    from asm.services import cleaner

    _claude(claude_projects / "-p" / "s1.jsonl", ("m1", M, {}))
    _claude(claude_projects / "-p" / "s1" / "subagents" / "a.jsonl", ("sub1", M, {}))
    _claude(claude_projects / "-p" / "s10.jsonl", ("m10", M, {}))
    assert _recorded() == {"m1", "sub1", "m10"}
    assert cleaner.trash_single_session_file("-p", "s1")
    assert _recorded() == {"m10"}


def test_trashing_one_duplicate_keeps_the_cost_of_the_other(claude_projects):
    from asm.services import cleaner

    for project in ("-a", "-b"):
        _claude(claude_projects / project / "s1.jsonl", ("m1", M, {}))
    assert _recorded() == {"m1"}
    owner = ledger.claude_records()["m1"]["project_dir"]
    assert cleaner.trash_single_session_file(owner, "s1")
    assert _recorded() == {"m1"}


def test_moving_a_claude_session_keeps_its_recorded_cost(claude_projects, monkeypatch):
    from asm.services import migrate

    rates = {"now": 10.0}
    monkeypatch.setattr(pricing, "_rates_for", lambda model: (rates["now"], 0.0, 0.0, 0.0))
    _claude(claude_projects / "-w-a" / "s1.jsonl", ("m1", M, {}))
    assert _recorded() == {"m1"}
    rates["now"] = 99.0
    assert migrate.migrate_sessions(source_path="/w/a", target_path="/w/b", session_ids=["s1"]).success
    assert _recorded() == {"m1"}
    record = ledger.claude_records()["m1"]
    assert (record["project_dir"], round(record["cost"], 2)) == ("-w-b", 10.0)
