"""Headless CLI subcommands for asm.

Bare ``asm`` opens the TUI; these subcommands expose the same service layer
for scripts and agents. Destructive commands confirm first (skip with --yes)
and go through the same trash/recovery-snapshot paths as the TUI.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from asm.utils import TOP_PROJECT_CHART_ROWS, format_bytes

_TITLE_WIDTH = 60


class AmbiguousSessionError(ValueError):
    pass


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


# ── helpers ─────────────────────────────────────────────────────────────


def _out_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _result(args, payload: dict, message: str, *, error: bool = False) -> None:
    if getattr(args, "json", False):
        _out_json(payload)
    else:
        print(message, file=sys.stderr if error else sys.stdout)


def _cancelled(args) -> int:
    _result(args, {"error": "cancelled"}, "cancelled", error=True)
    return 1


def _confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        print(f"{prompt} [y/N] ", end="", file=sys.stderr, flush=True)
        return input().strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _fmt_ts(ts: float) -> str:
    if not ts:
        return "?"
    if ts > 1e12:
        ts /= 1000
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _role(m: dict) -> str:
    return m.get("type") or m.get("role") or "?"


def _find_claude_project_dir(session_id: str, project: str | None = None) -> str | None:
    """Encoded project dir name owning this session's JSONL, if any."""
    from asm.models import PROJECTS_DIR, encode_path

    from asm.utils import validate_identifier

    validate_identifier(session_id, "session id")
    matches = []
    if PROJECTS_DIR.exists():
        for d in PROJECTS_DIR.iterdir():
            if d.is_dir() and (d / f"{session_id}.jsonl").exists():
                matches.append(d.name)
    if project is not None:
        matches = [name for name in matches if name == project or name == encode_path(project)]
    if len(matches) > 1:
        raise AmbiguousSessionError(
            f"session id is present in multiple projects: {session_id} ({', '.join(sorted(matches))})"
        )
    if matches:
        return matches[0]
    return None


def _print_table(title: str | None, columns: list[str], rows: list[tuple], justify: tuple = ()) -> None:
    """Render a rich table (used when stdout is a terminal).

    Plain-str cells are wrapped in Text so user data (session titles, paths)
    is never parsed as rich markup; pass a Text object for styled cells.
    """
    from rich import box
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    table = Table(title=title, box=box.SIMPLE_HEAVY, header_style="bold cyan", title_justify="left")
    for i, name in enumerate(columns):
        table.add_column(name, justify=justify[i] if i < len(justify) else "left", overflow="fold")
    for row in rows:
        table.add_row(*(c if isinstance(c, Text) else Text(str(c)) for c in row))
    Console().print(table)


def _src_cell(src: str):
    from rich.text import Text

    # Same source colors as the TUI (Claude orange / Codex teal).
    return Text("claude", style="#D97757") if src == "claude" else Text("codex", style="#10A37F")


def _sources(source: str) -> list[str]:
    from asm.services import codex_data

    srcs = []
    if source in ("all", "claude"):
        srcs.append("claude")
    if source == "codex" and not codex_data.is_available():
        raise RuntimeError("Codex source is unavailable")
    if source == "all" and codex_data.is_available():
        srcs.append("codex")
    elif source == "codex":
        srcs.append("codex")
    return srcs


def _tagged_sessions(source: str, project: str | None) -> list[tuple]:
    """(SessionDetail, source, project_path) for the requested scope."""
    from asm.models import encode_path
    from asm.services import claude_data, codex_data

    rows: list[tuple] = []
    if "claude" in _sources(source):
        paths = [project] if project else [p.path for p in claude_data.get_projects()]
        for path in paths:
            if not project and len(claude_data.project_paths_for_encoded(encode_path(path))) > 1:
                print(f"skipped {path}: another project shares its session folder", file=sys.stderr)
                continue
            for s in claude_data.get_project_sessions(path):
                rows.append((s, "claude", path))
    if "codex" in _sources(source):
        cwds = [project] if project else [p.path for p in codex_data.get_projects()]
        for cwd in cwds:
            for s in codex_data.get_project_sessions(cwd):
                rows.append((s, "codex", cwd))
    rows.sort(key=lambda r: r[0].last_modified, reverse=True)
    return rows


# ── cost ────────────────────────────────────────────────────────────────


def _prewarm_ledger() -> None:
    """Run the incremental ledger update with stderr progress (first backfill
    over a large ~/.codex takes minutes and must not look like a hang)."""
    from asm.services import claude_data, codex_data

    show = sys.stderr.isatty()
    shown = False

    def _progress(source: str, done: int, total: int) -> None:
        nonlocal shown
        if show:
            shown = True
            print(f"\r  indexing {source} history {done:,}/{total:,} (one-time)",
                  end="", file=sys.stderr, flush=True)

    claude_data._collect_msg_usage(_progress)
    codex_data._scanned_sessions(_progress)
    if shown:
        print(file=sys.stderr)


def cmd_cost(args) -> int:
    from asm.services import claude_data, codex_data, pricing

    rates_note = pricing.load_live_rates()
    _prewarm_ledger()
    mods = {"claude": claude_data, "codex": codex_data}
    result = {}
    for src in _sources(args.source):
        mod = mods[src]
        usage = mod.get_usage_data()
        periods = mod.get_period_usage(args.period)
        result[src] = {
            "total_cost": usage["total_cost"],
            "first_use": usage.get("first_use", ""),
            "model_totals": usage["model_totals"],
            "top_projects": usage["project_costs"][:TOP_PROJECT_CHART_ROWS],
            args.period: periods[: args.limit] if args.limit else periods,
        }

    if args.json:
        _out_json({"rates_source": rates_note, **result})
        return 0

    if sys.stdout.isatty():
        from rich.console import Console

        console = Console()
        console.print(f"[dim]rates: {rates_note}[/]")
        num = ("left", "right", "right", "right", "right")
        for src, data in result.items():
            since = f"  [dim]since {data['first_use'][:10]}[/]" if data["first_use"] else ""
            console.print(f"\n[bold]{src}[/] — [bold green]${data['total_cost']:,.2f}[/]{since}")
            _print_table(
                None, ["model", "cost", "input", "output"],
                [(m, f"${mt['costUSD']:,.2f}", f"{mt['inputTokens']:,}", f"{mt['outputTokens']:,}")
                 for m, mt in sorted(data["model_totals"].items(), key=lambda x: -x[1]["costUSD"])],
                justify=num,
            )
            if codex_data.UNKNOWN_MODEL in data["model_totals"]:
                console.print(
                    f"[dim]{codex_data.UNKNOWN_MODEL} = session file records no model id; "
                    f"priced at the default GPT tier[/]"
                )
            _print_table(
                args.period, ["period", "cost", "input", "output", "msgs"],
                [(r["period"], f"${r['total_cost']:,.2f}", f"{r['total_input']:,}",
                  f"{r['total_output']:,}", f"{r['total_messages']:,}") for r in data[args.period]],
                justify=num,
            )
        return 0

    print(f"rates: {rates_note}")
    for src, data in result.items():
        print(f"[{src}] total ${data['total_cost']:.2f}"
              + (f"  (since {data['first_use'][:10]})" if data["first_use"] else ""))
        for model, mt in sorted(data["model_totals"].items(), key=lambda x: -x[1]["costUSD"]):
            print(f"  {model:<40} ${mt['costUSD']:>9.2f}  in {mt['inputTokens']:>12,}  out {mt['outputTokens']:>10,}")
        print(f"  -- {args.period} --")
        for row in data[args.period]:
            print(f"  {row['period']:<10} ${row['total_cost']:>9.2f}  in {row['total_input']:>12,}  out {row['total_output']:>10,}  msgs {row['total_messages']}")
        print()
    return 0


# ── projects / sessions / preview ───────────────────────────────────────


def cmd_projects(args) -> int:
    from asm.models import PROJECTS_DIR, encode_path
    from asm.services import claude_data, codex_data

    srcs = _sources(args.source)
    merged: dict[str, dict] = {}
    if "claude" in srcs:
        for p in claude_data.get_projects():
            d = PROJECTS_DIR / encode_path(p.path)
            count = len(list(d.glob("*.jsonl"))) if d.exists() else 0
            merged[p.path] = {"path": p.path, "exists": p.exists, "claude_sessions": count, "codex": False}
    if "codex" in srcs:
        for p in codex_data.get_projects():
            entry = merged.setdefault(
                p.path, {"path": p.path, "exists": p.exists, "claude_sessions": 0, "codex": False}
            )
            entry["codex"] = True

    rows = sorted(merged.values(), key=lambda r: r["path"].casefold())
    if args.json:
        _out_json(rows)
        return 0
    if sys.stdout.isatty():
        from rich.text import Text

        _print_table(
            f"{len(rows)} projects", ["", "project", "src", "sessions"],
            [(
                Text("●", style="green") if r["exists"] else Text("✗", style="red"),
                r["path"],
                Text("C", style="#D97757") + Text("X", style="#10A37F") if r["claude_sessions"] and r["codex"]
                else _src_cell("claude") if r["claude_sessions"] else _src_cell("codex") if r["codex"] else Text("-"),
                str(r["claude_sessions"] or ""),
            ) for r in rows],
            justify=("center", "left", "left", "right"),
        )
        return 0

    for r in rows:
        mark = ("C" if r["claude_sessions"] else "") + ("X" if r["codex"] else "")
        status = "O" if r["exists"] else "X"
        print(f"{status} {r['path']}  [{mark or '-'}]  {r['claude_sessions']} sessions")
    print(f"\n{len(rows)} projects")
    return 0


def _short_ids(ids) -> dict[str, str]:
    """Shortest prefix (at least 8 chars) that is unique among ``ids``."""
    ordered = sorted(set(ids))
    out: dict[str, str] = {}
    for i, sid in enumerate(ordered):
        common = 0
        for other in (ordered[i - 1] if i else "", ordered[i + 1] if i + 1 < len(ordered) else ""):
            n = 0
            while n < min(len(sid), len(other)) and sid[n] == other[n]:
                n += 1
            common = max(common, n)
        out[sid] = sid[: max(8, common + 1)]
    return out


def _resolve_session_id(sid: str) -> str:
    """Full Claude/Codex session id for a full id or a unique prefix of one."""
    import glob

    from asm.models import PROJECTS_DIR
    from asm.services import codex_data
    from asm.utils import validate_identifier

    validate_identifier(sid, "session id")
    if len(sid) >= 36:
        return sid
    found: set[str] = set()
    if PROJECTS_DIR.exists():
        for d in PROJECTS_DIR.iterdir():
            if d.is_dir():
                found.update(f.stem for f in d.glob(f"{glob.escape(sid)}*.jsonl"))
    if codex_data.is_available():
        for f in codex_data._rollout_files():
            full = codex_data.rollout_session_id(f)
            if full.startswith(sid):
                found.add(full)
    if len(found) > 1:
        raise AmbiguousSessionError(
            f"id prefix {sid} matches several sessions: {', '.join(sorted(found)[:5])}"
        )
    return found.pop() if found else sid


def cmd_find(args) -> int:
    """List sessions, optionally matching a query in titles and/or conversation bodies."""
    from asm.services import search

    query = (args.query or "").strip()
    rows = _tagged_sessions(args.source, args.project)
    short = _short_ids(s.session_id for s, _src, _path in rows)
    matched: list[tuple] = []
    if query:
        nq = search.normalize(query)
        main: set[str] = set()
        sub: set[str] = set()
        codex_paths: set[str] = set()
        if not args.only_title:
            srcs = _sources(args.source)
            if "claude" in srcs:
                for sid, via_sub in search.iter_claude_hits(query):
                    (sub if via_sub else main).add(sid)
            if "codex" in srcs:
                codex_paths = set(search.iter_codex_rollout_paths(query))
        for s, src, path in rows:
            if not args.only_content and nq in search.normalize(s.summary or ""):
                where = "title"
            elif src == "claude" and s.session_id in main:
                where = "content"
            elif src == "claude" and s.session_id in sub:
                where = "sub-agent"
            elif src == "codex" and s.project_dir in codex_paths:
                where = "content"
            else:
                continue
            matched.append((s, src, path, where))
    else:
        matched = [(s, src, path, "") for s, src, path in rows]
    if args.limit:
        matched = matched[: args.limit]

    if args.json:
        _out_json([
            {
                "session_id": s.session_id,
                "source": src,
                "project": path,
                "title": s.summary,
                "match": where,
                "modified": _fmt_ts(s.last_modified),
                "size_bytes": s.file_size,
            }
            for s, src, path, where in matched
        ])
        return 0
    if sys.stdout.isatty():
        # project before title: a long title would otherwise fold and push the
        # project column (needed to resume) off-screen.
        _print_table(
            f"{len(matched)} sessions", ["src", "modified", "id", "match", "project", "title"],
            [(
                _src_cell(src), _fmt_ts(s.last_modified), short[s.session_id], where, path,
                (s.summary or "").replace("\n", " ")[:_TITLE_WIDTH],
            ) for s, src, path, where in matched],
        )
        from rich.console import Console
        Console().print(
            "[dim]Use the id with: [/][cyan]asm resume <id>[/][dim] · [/][cyan]asm preview <id>[/]"
            "[dim] · [/][cyan]asm move <from> <to> --sessions <id>[/]"
        )
        return 0

    for s, src, path, where in matched:
        title = (s.summary or "").replace("\n", " ")[:_TITLE_WIDTH]
        tag = f" [{where}]" if where else ""
        print(f"{src:<6} {_fmt_ts(s.last_modified)}  {short[s.session_id]}{tag}  {title}  ({path})")
    print(f"\n{len(matched)} sessions")
    return 0


def cmd_preview(args) -> int:
    from asm.services import claude_data, codex_data

    args.session_id = _resolve_session_id(args.session_id)
    # Resolve the owning project dir up front so the direct JSONL path is used
    # (the SDK lookup returns [] for ids it can't find instead of raising).
    project = args.project or _find_claude_project_dir(args.session_id, args.project)

    messages = claude_data.get_session_messages(args.session_id, project, args.limit)
    if not messages and codex_data.is_available():
        messages = codex_data.get_session_messages(args.session_id, limit=args.limit)
    if not messages:
        _result(args, {"error": f"session not found: {args.session_id}"}, f"session not found: {args.session_id}", error=True)
        return 1
    if args.json:
        _out_json(messages)
        return 0
    if sys.stdout.isatty():
        from rich.console import Console

        console = Console()
        styles = {"user": "bold cyan", "assistant": "bold magenta"}
        for m in messages:
            role = _role(m)
            console.rule(f"[{styles.get(role, 'dim')}]{role}[/]", align="left", style="dim")
            console.print(m.get("content", ""), markup=False, highlight=False)
        return 0
    for m in messages:
        role = _role(m)
        print(f"--- {role} ---")
        print(m.get("content", ""))
    return 0


# ── artifacts ───────────────────────────────────────────────────────────


def cmd_artifacts(args) -> int:
    from asm.models import decode_path_hint
    from asm.services.artifacts import list_artifacts

    items = list_artifacts()
    if args.limit:
        items = items[: args.limit]
    if args.json:
        _out_json([vars(a) for a in items])
        return 0
    if sys.stdout.isatty():
        _print_table(
            f"{len(items)} artifacts", ["published", "title", "project", "url"],
            [(
                _fmt_ts(a.published),
                f"{a.favicon} {a.title}".strip(),
                decode_path_hint(a.project_dir) if a.project_dir else "",
                a.url,
            ) for a in items],
        )
        return 0
    for a in items:
        print(f"{_fmt_ts(a.published)}  {a.url}  {a.title}")
    print(f"\n{len(items)} artifacts")
    return 0


# ── resume ──────────────────────────────────────────────────────────────


def _read_claude_session_cwd(jsonl: Path) -> str | None:
    """The working dir recorded inside a Claude session JSONL, if any."""
    try:
        with open(jsonl) as f:
            for line in f:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(o, dict) and o.get("cwd"):
                    return o["cwd"]
    except OSError:
        pass
    return None


def _exec_resume(argv: list[str], cwd: str | None, dry_run: bool) -> int:
    """chdir into ``cwd`` and replace this process with ``argv`` (resume)."""
    import os
    import shutil

    if shutil.which(argv[0]) is None:
        print(f"{argv[0]} not found in PATH", file=sys.stderr)
        return 1
    if cwd:
        if not os.path.isdir(cwd):
            print(f"project dir not found: {cwd}", file=sys.stderr)
            return 1
        try:
            os.chdir(cwd)
        except OSError as exc:
            print(f"failed to enter project dir {cwd}: {exc}", file=sys.stderr)
            return 1
    print(f"↻ (cwd: {cwd or os.getcwd()})  {' '.join(argv)}", file=sys.stderr)
    if dry_run:
        return 0
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        print(f"failed to execute {argv[0]}: {exc}", file=sys.stderr)
        return 1
    return 1


def cmd_resume(args) -> int:
    """Find a session by id, cd into its project, and resume Claude/Codex.

    `claude -r <id>` only finds a session in its own project dir, so we resolve
    the recorded cwd first. Codex resumes by id (cwd restored from its meta).
    """
    from asm.models import PROJECTS_DIR, decode_path_hint

    sid = args.session_id = _resolve_session_id(args.session_id)

    enc = _find_claude_project_dir(sid, args.project)
    if enc:
        from asm.services import claude_data

        cwd = (
            _read_claude_session_cwd(PROJECTS_DIR / enc / f"{sid}.jsonl")
            or (args.project if args.project and args.project.startswith("/") else None)
            or next(iter(claude_data.project_paths_for_encoded(enc)), None)
            or decode_path_hint(enc)  # lossy: last resort only
        )
        return _exec_resume(["claude", "-r", sid], cwd, args.dry_run)

    from asm.services import codex_data
    if codex_data.is_available():
        s = codex_data.find_session(sid)
        if s:
            return _exec_resume(["codex", "resume", sid], s.cwd or None, args.dry_run)

    print(f"session not found: {sid}", file=sys.stderr)
    return 1


# ── clean ───────────────────────────────────────────────────────────────


def cmd_clean(args) -> int:
    from asm.services import claude_data, cleaner

    if args.target == "empty":
        items = claude_data.find_empty_sessions()
        if args.dry_run or not items:
            _print_clean_plan(items, "empty session(s)", args)
            return 0
        if not _confirm(f"Trash {len(items)} empty session(s)?", args.yes):
            return _cancelled(args)
        ok = fail = 0
        for e in items:
            if cleaner.trash_single_session_file(e["project_dir"], e["session_id"]):
                ok += 1
            else:
                fail += 1
        _result(args, {"target": args.target, "trashed": ok, "failed": fail}, f"trashed {ok}, failed {fail}")
        return 0 if fail == 0 else 1

    if args.target == "orphaned":
        names = [s.dir_name for s in claude_data.get_sessions() if s.is_orphaned]
        if args.dry_run or not names:
            _print_clean_plan(names, "orphaned session dir(s)", args)
            return 0
        if not _confirm(f"Trash {len(names)} orphaned session dir(s)?", args.yes):
            return _cancelled(args)
        ok, fail = cleaner.trash_sessions(names)
        _result(args, {"target": args.target, "trashed": ok, "failed": fail}, f"trashed {ok}, failed {fail}")
        return 0 if fail == 0 else 1

    if args.target in ("debug", "todos"):
        if args.target == "debug":
            names = cleaner.list_empty_debug_files()
            label, prune = "empty debug file(s)", cleaner.prune_empty_debug_files
        else:
            names = cleaner.list_empty_todo_entries()
            label, prune = "empty todo entry(ies)", cleaner.prune_empty_todo_files
        if args.dry_run or not names:
            _print_clean_plan(names, label, args)
            return 0
        if not _confirm(f"Trash {len(names)} {label}?", args.yes):
            return _cancelled(args)
        ok, fail = prune()
        _result(args, {"target": args.target, "trashed": ok, "failed": fail}, f"trashed {ok}, failed {fail}")
        return 0 if fail == 0 else 1
    return 1


def _print_clean_plan(items, label: str, args) -> None:
    if args.json:
        # Without --dry-run this is the "nothing to clean" result.
        _out_json(items if args.dry_run else {"target": args.target, "trashed": 0, "failed": 0})
        return
    for it in items:
        print(it if isinstance(it, str) else f"{it['session_id']}  ({it['project_dir']})  {it.get('title', '')}")
    print(f"{len(items)} {label}" + (" — dry run, nothing deleted" if args.dry_run else ""))


# ── backup / recovery ───────────────────────────────────────────────────

_BACKUP_CREATORS = {
    "config": "create_config_backup",
    "full": "create_full_backup",
    "settings": "create_settings_backup",
    "plugins": "create_plugins_backup",
    "sessions": "create_sessions_backup",
    "codex": "create_codex_backup",
}

def _backup_source_dirs_full():
    from asm.models import CLAUDE_DIR
    return [CLAUDE_DIR]


def _backup_source_dirs_sessions():
    from asm.models import PROJECTS_DIR
    return [PROJECTS_DIR]


def _backup_source_dirs_plugins():
    from asm.models import PLUGINS_DIR, SKILLS_DIR
    return [PLUGINS_DIR, SKILLS_DIR]


def _backup_source_dirs_codex():
    from asm.models import CODEX_DIR, CODEX_SESSIONS_DIR
    return [CODEX_SESSIONS_DIR, *(CODEX_DIR / name for name in ("session_index.jsonl", "history.jsonl", "config.toml"))]


# Directory-based backup types copy whole trees (possibly GBs) — the create
# path sizes the source up front and confirms. config/settings copy tiny files.
_BACKUP_SOURCE_DIRS = {
    "full": _backup_source_dirs_full,
    "sessions": _backup_source_dirs_sessions,
    "plugins": _backup_source_dirs_plugins,
    "codex": _backup_source_dirs_codex,
}

_BACKUP_RESTORERS = {
    "config": "restore_config_backup",
    "full": "restore_full_backup",
    "settings": "restore_settings_backup",
    "plugins": "restore_plugins_backup",
    "sessions": "restore_sessions_backup",
    "codex": "restore_codex_backup",
}


def cmd_backup(args) -> int:
    from asm.services import backup

    if args.action == "list":
        items = backup.list_backups()
        if args.json:
            _out_json([vars(b) for b in items])
            return 0
        if sys.stdout.isatty():
            _print_table(
                f"{len(items)} backups", ["created", "type", "size", "path"],
                [(_fmt_ts(b.created), b.backup_type, format_bytes(b.size_bytes), b.path) for b in items],
                justify=("left", "left", "right", "left"),
            )
            return 0
        for b in items:
            print(f"{_fmt_ts(b.created)}  {b.backup_type:<9} {format_bytes(b.size_bytes):>10}  {b.path}")
        print(f"\n{len(items)} backups")
        return 0

    if args.action == "create":
        source_dirs = _BACKUP_SOURCE_DIRS.get(args.type)
        if source_dirs:
            from asm.utils import dir_size

            total = sum(dir_size(d) for d in source_dirs() if d.exists())
            if not _confirm(
                f"Create {args.type} backup (~{format_bytes(total)} will be copied)?", args.yes
            ):
                return _cancelled(args)
        path = getattr(backup, _BACKUP_CREATORS[args.type])()
        if path:
            _result(args, {"action": "create", "type": args.type, "path": path}, path)
            return 0
        _result(args, {"action": "create", "type": args.type, "error": "backup failed"}, "backup failed", error=True)
        return 1

    if args.action == "restore":
        info = next((b for b in backup.list_backups() if b.path == args.path or b.name == args.path), None)
        if not info:
            _result(args, {"error": f"backup not found: {args.path}"}, f"backup not found: {args.path}", error=True)
            return 1
        if not _confirm(f"Restore {info.backup_type} backup '{info.name}'? Current data is replaced (rollback-safe)", args.yes):
            return _cancelled(args)
        result = getattr(backup, _BACKUP_RESTORERS[info.backup_type])(info.path)
        ok = result[0] if isinstance(result, tuple) else result
        _result(args, {"action": "restore", "path": info.path, "restored": bool(ok)}, "restored" if ok else "restore failed", error=not ok)
        return 0 if ok else 1

    if args.action == "delete":
        info = next((b for b in backup.list_backups() if b.path == args.path or b.name == args.path), None)
        if not info:
            _result(args, {"error": f"backup not found: {args.path}"}, f"backup not found: {args.path}", error=True)
            return 1
        if not _confirm(f"Delete backup {args.path}?", args.yes):
            return _cancelled(args)
        ok = backup.delete_backup(info.path)
        _result(args, {"action": "delete", "path": info.path, "deleted": bool(ok)}, "deleted" if ok else "delete failed", error=not ok)
        return 0 if ok else 1

    if args.action == "export":
        info = next((b for b in backup.list_backups() if b.path == args.path or b.name == args.path), None)
        out = backup.export_backup(info.path if info else args.path, dest_dir=args.dest)
        _result(args, {"action": "export", "path": out} if out else {"action": "export", "error": "export failed"}, out or "export failed", error=not bool(out))
        return 0 if out else 1

    if args.action == "import":
        out = backup.import_backup(args.path)
        _result(args, {"action": "import", "path": out} if out else {"action": "import", "error": "import failed"}, out or "import failed", error=not bool(out))
        return 0 if out else 1
    return 1


def cmd_recovery(args) -> int:
    from asm.services import recovery

    if args.action == "list":
        items = recovery.list_recovery_items()
        if args.json:
            _out_json([vars(r) for r in items])
            return 0
        if sys.stdout.isatty():
            _print_table(
                f"{len(items)} recovery snapshots", ["created", "id", "category", "original path"],
                [(_fmt_ts(r.created), r.id, r.category, r.original_path) for r in items],
            )
            return 0
        for r in items:
            print(f"{_fmt_ts(r.created)}  {r.id}  [{r.category}]  {r.name}  -> {r.original_path}")
        print(f"\n{len(items)} recovery snapshots")
        return 0

    if args.action == "restore":
        if not _confirm(f"Restore snapshot {args.id}?", args.yes):
            return _cancelled(args)
        ok, msg = recovery.restore_recovery_item(args.id, overwrite=args.overwrite)
        _result(args, {"action": "restore", "id": args.id, "restored": bool(ok), "message": msg}, msg, error=not ok)
        return 0 if ok else 1

    if args.action == "delete":
        if not _confirm(f"Delete snapshot {args.id}?", args.yes):
            return _cancelled(args)
        ok = recovery.delete_recovery_item(args.id)
        _result(args, {"action": "delete", "id": args.id, "deleted": bool(ok)}, "deleted" if ok else "delete failed", error=not ok)
        return 0 if ok else 1
    return 1


# ── trash / move ─────────────────────────────────────────────────────


def cmd_trash(args) -> int:
    """Trash each given session; exits 1 if any of them could not be trashed."""
    from asm.services import cleaner
    from asm.services.live import ensure_codex_not_live, open_writers

    results: list[dict] = []
    codex: list[tuple[dict, str]] = []  # (result, rollout), trashed together below
    for session_id in args.session_ids:
        row: dict = {"session_id": session_id}
        results.append(row)
        try:
            row["source"], row["session_id"], where = _locate_session(session_id, args.project)
            in_dir = f" ({where})" if row["source"] == "claude" else ""
            if not _confirm(f"Trash {row['source'].title()} session {row['session_id']}{in_dir} and its cost record?", args.yes):
                row["error"] = "cancelled"
            elif row["source"] == "codex":
                codex.append((row, where))
            else:
                row["trashed"] = cleaner.trash_single_session_file(where, row["session_id"])
        except (OSError, RuntimeError, ValueError) as exc:
            row["error"] = str(exc)

    writers = open_writers([Path(where) for _row, where in codex]) if codex else {}
    ready = []
    for row, where in codex:
        try:
            ensure_codex_not_live([row["session_id"]], [Path(where)], writers)
            ready.append((row, where))
        except OSError as exc:
            row["error"] = str(exc)
    for (row, _where), ok in zip(ready, cleaner.trash_codex_sessions([where for _row, where in ready])):
        row["trashed"] = ok

    if args.json:
        _out_json(results[0] if len(results) == 1 else results)
    else:
        for row in results:
            ok = row.get("trashed")
            print(f"{row['session_id']}: {'trashed' if ok else row.get('error', 'trash failed')}",
                  file=sys.stdout if ok else sys.stderr)
    return 0 if all(row.get("trashed") for row in results) else 1


def _locate_session(session_id: str, project: str | None) -> tuple[str, str, str]:
    """(source, full id, Claude project dir or Codex rollout path) of one trashable session."""
    from asm.services import codex_data
    from asm.services.live import ensure_claude_not_live

    session_id = _resolve_session_id(session_id)
    encoded_dir = _find_claude_project_dir(session_id, project)
    if encoded_dir:
        ensure_claude_not_live([session_id])
        return "claude", session_id, encoded_dir
    found = codex_data.find_session(session_id) if codex_data.is_available() else None
    if found is None:
        raise ValueError(f"session not found: {session_id}")
    return "codex", session_id, found.project_dir


def cmd_move(args) -> int:
    """Move a project's Claude and Codex sessions (all, or --sessions) to another path."""
    return _move_or_copy(args, copy=False)


def cmd_relocate(args) -> int:
    """Move a whole project folder and re-point its Claude/Codex sessions and config."""
    from asm.services import relocate

    p = relocate.plan(args.src, args.dest)
    n_claude = sum(len(ids) for _o, _n, ids in p.claude_projects)
    summary = {
        "from": p.old, "to": p.new,
        "claude_sessions": n_claude, "claude_projects": [o for o, _n, _i in p.claude_projects],
        "codex_sessions": len(p.codex_sessions),
        "claude_config_keys": p.claude_config_keys, "codex_config_keys": p.codex_config_keys,
        "git": p.git,
    }
    lines = [
        f"  folder         {p.old}\n              -> {p.new}",
        f"  Claude         {n_claude} session(s) in {len(p.claude_projects)} project dir(s)",
        f"  Codex          {len(p.codex_sessions)} session(s)",
        f"  ~/.claude.json {len(p.claude_config_keys)} project key(s)",
        f"  Codex config   {len(p.codex_config_keys)} project key(s)",
    ] + (["  git            worktree repair"] if p.git else [])
    if args.dry_run:
        _result(args, {**summary, "dry_run": True}, "Plan (dry run):\n" + "\n".join(lines))
        return 0
    if not _confirm("Relocate project?\n" + "\n".join(lines) + "\n(originals of moved sessions go to trash with a recovery snapshot)?", args.yes):
        return _cancelled(args)

    r = relocate.apply(p)
    out = [f"moved folder; Claude {r.claude_moved}/{n_claude}, Codex {r.codex_moved}/{len(p.codex_sessions)} session(s)"]
    out += [f"  FAILED {f}" for f in r.failures]
    if r.failures:
        out.append(f"  retry sessions with: asm move {p.old} {p.new}")
    if r.git_repair:
        out.append(f"  git worktree repair: {r.git_repair}")
    if r.venv:
        out.append("  .venv has the old path baked in: recreate it (e.g. `uv sync`)")
    if r.references:
        out.append(f"  {len(r.references)} file(s) still mention the old path (not changed):")
        out += [f"    {f}" for f in r.references]
    payload = {
        **summary, "success": not r.failures, "claude_moved": r.claude_moved, "codex_moved": r.codex_moved,
        "failures": r.failures, "git_repair": r.git_repair, "venv": r.venv, "references": r.references,
    }
    _result(args, payload, "\n".join(out), error=bool(r.failures))
    return 1 if r.failures else 0


def cmd_copy(args) -> int:
    """Duplicate sessions into another path under new ids; originals stay."""
    return _move_or_copy(args, copy=True)


def _move_or_copy(args, copy: bool) -> int:
    import os

    from asm.models import PROJECTS_DIR, encode_path
    from asm.services import codex_data, migrate

    src, dest = (os.path.abspath(os.path.expanduser(p)) for p in (args.src, args.dest))
    if src == dest:
        _result(args, {"error": "source and destination are the same"}, "source and destination are the same", error=True)
        return 1
    claude_dir = PROJECTS_DIR / encode_path(src)
    claude_all = {f.stem for f in claude_dir.glob("*.jsonl")} if claude_dir.is_dir() else set()
    codex_all = (
        {s.session_id: s.project_dir for s in codex_data.get_project_sessions(src)}
        if codex_data.is_available() else {}
    )
    if args.sessions:
        claude_sel: list[str] = []
        codex_sel: list[str] = []
        for raw in args.sessions:
            cands = {i for i in claude_all | set(codex_all) if i.startswith(raw)}
            if len(cands) != 1:
                why = "not found" if not cands else "ambiguous"
                msg = f"session {raw} {why} in {src}" + (f": {', '.join(sorted(cands)[:5])}" if cands else "")
                _result(args, {"error": msg}, msg, error=True)
                return 1
            sid = cands.pop()
            (claude_sel if sid in claude_all else codex_sel).append(sid)
    else:
        claude_sel, codex_sel = sorted(claude_all), sorted(codex_all)
    if not claude_sel and not codex_sel:
        _result(args, {"error": f"no sessions in {src}"}, f"no sessions in {src}", error=True)
        return 1

    if not copy:  # refuse before touching anything, so a move is never half done
        from asm.services.live import ensure_claude_not_live, ensure_codex_not_live

        ensure_claude_not_live(claude_sel, [claude_dir / f"{sid}.jsonl" for sid in claude_sel])
        ensure_codex_not_live(codex_sel, [Path(codex_all[sid]) for sid in codex_sel])
    verb = "Copy" if copy else "Move"
    note = "(copies get new session ids; originals stay)" if copy else "(originals go to trash with a recovery snapshot)"
    if not _confirm(
        f"{verb} {len(claude_sel)} Claude + {len(codex_sel)} Codex session(s)\n  {src}\n  -> {dest}\n{note}?",
        args.yes,
    ):
        return _cancelled(args)

    payload: dict = {"from": src, "to": dest}
    ok = True
    lines = []
    done = "copied" if copy else "moved"
    if claude_sel:
        r = migrate.migrate_sessions(source_path=src, target_path=dest, session_ids=claude_sel, copy=copy)
        ok = ok and r.success
        payload["claude"] = {
            "success": r.success, done: r.sessions_copied, "skipped": r.sessions_skipped,
            "ids": r.new_ids, "message": r.message,
        }
        lines.append(f"Claude: {'ok' if r.success else 'failed'} — {r.message}")
    if codex_sel:
        ids: dict[str, str] = {}
        failed = []
        for sid in codex_sel:
            if copy:
                new_id = codex_data.copy_session(codex_all[sid], dest)
            else:
                new_id = sid if codex_data.move_session(codex_all[sid], dest) else None
            if new_id:
                ids[sid] = new_id
            else:
                failed.append(sid)
        ok = ok and not failed
        payload["codex"] = {done: len(ids), "failed": failed, "ids": ids}
        shown = ", ".join(f"{a[:8]} -> {b[:8]}" for a, b in ids.items()) if copy else ""
        lines.append(f"Codex: {len(ids)} {done}" + (f" ({shown})" if shown else "") + (f", failed: {', '.join(failed)}" if failed else ""))
    payload["success"] = ok
    _result(args, payload, "\n".join(lines), error=not ok)
    return 0 if ok else 1


# ── parser wiring ───────────────────────────────────────────────────────



def _import_direction(to: str) -> str:
    return "claude-to-codex" if to == "codex" else "codex-to-claude"


def _resolve_import_source(session_id: str):
    """Locate a session by id and report which way it can travel."""
    from pathlib import Path as _Path

    from asm.models import PROJECTS_DIR
    from asm.services import agent_import, codex_data

    encoded = _find_claude_project_dir(session_id)
    if encoded:
        return "claude", _Path(PROJECTS_DIR) / encoded / f"{session_id}.jsonl"
    rollout = agent_import.find_codex_rollout(session_id)
    if rollout:
        return "codex", rollout
    if codex_data.is_available():
        found = codex_data.find_session(session_id)
        if found:
            return "codex", _Path(found.project_dir)
    return None, None


def cmd_import(args) -> int:
    from asm.services import agent_import

    if args.action == "home":
        from asm.models import CODEX_DIR, CODEX_SESSIONS_DIR

        count = sum(
            1 for f in CODEX_SESSIONS_DIR.rglob("rollout-*.jsonl*") if f.name.endswith((".jsonl", ".jsonl.zst"))
        ) if CODEX_SESSIONS_DIR.is_dir() else 0
        payload = {"path": str(CODEX_DIR), "exists": CODEX_DIR.is_dir(), "sessions": count}
        if args.json:
            print(json.dumps({"codex_home": payload}, ensure_ascii=False, indent=2))
        else:
            suffix = "" if payload["exists"] else "  (missing)"
            print(f"Codex home: {payload['path']}  {payload['sessions']} sessions{suffix}")
        return 0

    if args.action == "mcp":
        plan = agent_import.plan_mcp(_import_direction(args.to))
        plan_payload = {
            "source": plan.source,
            "target": plan.target,
            "new": [s.name for s in plan.new],
            "already_present": plan.already_present,
            "unsupported": [{"name": n, "reason": r} for n, r in plan.unsupported],
        }
        if args.dry_run or not plan.new:
            if args.json:
                _out_json(plan_payload)
            else:
                print(f"{plan.source} -> {plan.target}: {len(plan.new)} importable, "
                      f"{len(plan.already_present)} already there")
                for server in plan.new:
                    print(f"  + {server.name} ({server.transport})")
                for name, reason in plan.unsupported:
                    print(f"  - {name}: {reason}")
            return 0
        if not _confirm(f"Import {len(plan.new)} MCP server(s) into {plan.target}?", args.yes):
            return _cancelled(args)
        result = agent_import.apply_mcp(plan)
        if args.json:
            _out_json({**plan_payload, "imported": result.imported, "failed": result.failed, "backup_path": result.backup_path})
        else:
            print(f"imported {len(result.imported)}, failed {len(result.failed)}")
            for name, reason in result.failed:
                print(f"  ! {name}: {reason}", file=sys.stderr)
        return 1 if result.failed else 0

    if args.action == "list":
        plan = (agent_import.plan_sessions_to_codex() if args.to == "codex"
                else agent_import.plan_sessions_to_claude())
        rows = [{"path": c.path, "title": c.title, "turns": c.turns, "cwd": c.cwd,
                 "last_active": datetime.fromtimestamp(c.modified_at / 1e9).isoformat(" ", "minutes")}
                for c in plan.new][: args.limit or None]
        if args.json:
            print(json.dumps({"new": rows, "already_imported": len(plan.already_imported),
                              "truncated": plan.truncated}, ensure_ascii=False, indent=2))
            return 0
        print(f"{len(plan.new)} importable, {len(plan.already_imported)} already imported"
              + (f", {plan.truncated} older not listed" if plan.truncated else "")
              + "  (newest activity first)")
        for row in rows:
            print(f"  {_session_id_of(row['path'])}  {row['last_active']}  "
                  f"{row['turns']:>5} turns  {row['title'][:52]}")
        return 0

    args.session_id = _resolve_session_id(args.session_id)
    source, path = _resolve_import_source(args.session_id)
    if not source:
        _result(args, {"error": f"session not found: {args.session_id}"}, f"session not found: {args.session_id}", error=True)
        return 1

    if source == "claude":
        plan = agent_import.plan_sessions_to_codex([path])
        target = "codex"
    else:
        plan = agent_import.plan_sessions_to_claude([path])
        target = "claude"

    if plan.skipped:
        if args.json:
            _out_json({"error": "session skipped", "skipped": plan.skipped})
        else:
            for _p, reason in plan.skipped:
                print(f"skipped: {reason}", file=sys.stderr)
        return 1
    if plan.already_imported and not plan.new:
        _result(args, {"target": target, "already_imported": True}, f"already imported into {target}; nothing to do")
        return 0

    candidate = plan.new[0]
    origin = f"  [{path.parents[4].name}]" if source == "codex" and len(path.parents) > 4 else ""
    if not args.json:
        print(f"{source} -> {target}: {candidate.turns} turns  cwd={candidate.cwd}{origin}")
        print(f"  title: {candidate.title[:70]}")
    if args.dry_run:
        if args.json:
            _out_json({"source": source, "target": target, "candidate": vars(candidate), "dry_run": True})
        return 0
    if not _confirm(f"Import this session into {target}?", args.yes):
        return _cancelled(args)

    result = (agent_import.apply_sessions_to_codex(plan) if target == "codex"
              else agent_import.apply_sessions_to_claude(plan))
    if args.json:
        _out_json({"source": source, "target": target, "imported": result.imported, "failed": result.failed, "backup_path": result.backup_path})
    else:
        for _src, new_id in result.imported:
            print(f"imported as {new_id}")
        for name, reason in result.failed:
            print(f"  ! {name}: {reason}", file=sys.stderr)
        if result.backup_path:
            print(f"backup: {result.backup_path}")
    return 1 if result.failed else 0


_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _session_id_of(path: str) -> str:
    """Session id in a transcript filename (Claude `<uuid>`, Codex `rollout-<ts>-<uuid>`)."""
    stem = Path(path).stem
    found = _UUID_RE.search(stem)
    return found.group(0) if found else stem


def add_cli_subparsers(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="command", metavar="command")

    def _common(p, json_flag=True):
        if json_flag:
            p.add_argument("--json", action="store_true", help="machine-readable JSON output")

    p = sub.add_parser("cost", help="cost/token usage stats")
    p.add_argument("--period", choices=["daily", "weekly", "monthly"], default="daily")
    p.add_argument("--source", choices=["all", "claude", "codex"], default=argparse.SUPPRESS)
    p.add_argument("--limit", type=_non_negative_int, default=14, help="max period rows (default 14, 0 = all)")
    _common(p)
    p.set_defaults(func=cmd_cost)

    p = sub.add_parser("projects", help="list projects")
    p.add_argument("--source", choices=["all", "claude", "codex"], default=argparse.SUPPRESS)
    _common(p)
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser("find", help="find sessions by title and conversation content")
    p.add_argument("query", nargs="?", help="text to find (spaces/case ignored); omit to list recent sessions")
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("--only-title", action="store_true", help="match session titles only")
    scope.add_argument("--only-content", action="store_true", help="match conversation bodies only")
    p.add_argument("--project", help="limit to one project path")
    p.add_argument("--source", choices=["all", "claude", "codex"], default=argparse.SUPPRESS)
    p.add_argument("--limit", type=_non_negative_int, default=50, help="max rows (default 50, 0 = all)")
    _common(p)
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("preview", help="print a session's conversation")
    p.add_argument("session_id")
    p.add_argument("--project", help="project path hint (faster lookup)")
    p.add_argument("--limit", type=_non_negative_int, default=50)
    _common(p)
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser("artifacts", help="list artifacts published from Claude Code sessions")
    p.add_argument("--limit", type=_non_negative_int, default=50, help="max rows (default 50, 0 = all)")
    _common(p)
    p.set_defaults(func=cmd_artifacts)

    p = sub.add_parser("resume", help="cd into a session's project and resume it (Claude/Codex)")
    p.add_argument("session_id")
    p.add_argument("--project", help="project path or encoded dir, when the id exists in several projects")
    p.add_argument("--dry-run", action="store_true", help="print the command + cwd instead of running it")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("clean", help="clean up stale data (trash + recovery snapshot)")
    p.add_argument("target", choices=["empty", "orphaned", "debug", "todos"])
    p.add_argument("--dry-run", action="store_true", help="list only, delete nothing")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("backup", help="manage backups")
    p.add_argument("action", choices=["list", "create", "restore", "delete", "export", "import"])
    p.add_argument("path", nargs="?", help="backup path/name (restore/delete/export) or archive (import)")
    p.add_argument("--type", choices=sorted(_BACKUP_CREATORS), default="config", help="backup type for create")
    p.add_argument("--dest", help="destination dir for export")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("recovery", help="recovery snapshots (created before deletions)")
    p.add_argument("action", choices=["list", "restore", "delete"])
    p.add_argument("id", nargs="?", help="snapshot id (restore/delete)")
    p.add_argument("--overwrite", action="store_true", help="overwrite existing data on restore")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_recovery)

    p = sub.add_parser("trash", help="trash sessions by id (Claude or Codex)")
    p.add_argument("session_ids", nargs="+", metavar="session_id")
    p.add_argument("--project", help="Claude project path when a session id is duplicated")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_trash)

    p = sub.add_parser(
        "import",
        help="copy MCP servers or sessions between Claude Code and Codex",
        description=(
            "Copy MCP servers or sessions between Claude Code and Codex.\n"
            "\n"
            "Sessions are listed newest-first by LAST ACTIVITY (file mtime), which is not\n"
            "the timestamp in a Codex rollout filename -- that one is when the session\n"
            "started. A session begun 08-13 and continued until 08-19 therefore sorts\n"
            "above one that started 08-19. The `list` output prints that activity time so\n"
            "the ordering is visible.\n"
            "\n"
            "Only the newest 200 transcripts are examined per run (hashing every one of\n"
            "25k+ rollouts is slow); the count left out is reported, never hidden.\n"
            "\n"
            "Imported copies get a NEW id and are recorded so re-running skips them.\n"
            "They carry zero token usage, so a copied session is never priced twice.\n"
            "The destination folder is chosen from the session's own cwd.\n"
            "\n"
            "Codex App, CLI and companion agents share one CODEX_HOME (default ~/.codex).\n"
            "asm never auto-discovers sibling ~/.codex-* directories. To inspect legacy\n"
            "split-home data for one run, start asm with CODEX_HOME=/path/to/legacy-home.\n"
            "`asm import home` prints the active data home.\n"
            "\n"
            "Examples:\n"
            "  asm import home                        # active Codex data home\n"
            "  asm import list --to claude            # what could be copied Codex -> Claude\n"
            "  asm import session <id> --dry-run      # direction inferred from the id\n"
            "  asm import session <id> --yes\n"
            "  asm import mcp --to codex              # MCP servers Claude -> Codex\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("action", choices=["session", "mcp", "list", "home"],
                   help="session: copy one session by id; mcp: copy MCP servers; "
                        "list: importable sessions; home: active Codex data home")
    p.add_argument("session_id", nargs="?", help="session id (action=session)")
    p.add_argument("--to", choices=["codex", "claude"], default="claude",
                   help="destination agent for mcp/list (default: claude); session infers it from the id")
    p.add_argument("--limit", type=_non_negative_int, default=50, help="max rows for list (default 50, 0 = all)")
    p.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("move", help="move sessions from one project path to another (originals to trash)")
    p.add_argument("src", help="project path the sessions belong to now")
    p.add_argument("dest", help="project path to move them to")
    p.add_argument("--sessions", nargs="+", help="session ids or unique id prefixes (default: all in src)")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_move)

    p = sub.add_parser(
        "relocate",
        help="move a whole project folder plus its Claude/Codex sessions and config (no AI; leftovers are listed)",
    )
    p.add_argument("src", help="current project folder")
    p.add_argument("dest", help="new project folder (must not exist; same filesystem)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_relocate)

    p = sub.add_parser("copy", help="copy sessions to another project path under new session ids (originals stay)")
    p.add_argument("src", help="project path the sessions belong to")
    p.add_argument("dest", help="project path to copy them to")
    p.add_argument("--sessions", nargs="+", help="session ids or unique id prefixes (default: all in src)")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    _common(p)
    p.set_defaults(func=cmd_copy)


def run_cli(args) -> int:
    """Dispatch a parsed subcommand; returns the process exit code."""
    # Positional combos argparse can't express.
    action = getattr(args, "action", None)
    problem = ""
    if args.command == "backup" and action in ("list", "create") and args.path:
        problem = f"backup {action} does not accept a path"
    elif args.command == "backup" and action in ("restore", "delete", "export", "import") and not args.path:
        problem = f"backup {action} requires a path"
    elif args.command == "recovery" and action == "list" and args.id:
        problem = "recovery list does not accept an id"
    elif args.command == "recovery" and action in ("restore", "delete") and not args.id:
        problem = f"recovery {action} requires an id"
    elif args.command == "import" and action == "session" and not args.session_id:
        problem = "import session requires a session id"
    elif args.command == "import" and action != "session" and args.session_id:
        problem = f"import {action} does not accept a session id"
    if problem:
        _result(args, {"error": problem}, problem, error=True)
        return 2
    try:
        return args.func(args)
    except Exception as exc:
        if getattr(args, "json", False):
            _out_json({"error": str(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
