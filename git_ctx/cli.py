"""Command-line interface for git-ctx with fast hook path, list, diff-scoped context, show --diff, and in-place confirm."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .model import (
    CtxError,
    MAX_ANCHORS,
    MAX_BATCH_NOTES,
    MAX_TEXT_LEN,
    MAX_WHY_LEN,
    Note,
    RepoError,
    SCHEMA_VERSION,
    VALID_KINDS,
    ValidationError,
    ensure_valid_utf8,
    validate_new_note_fields,
)


def _fast_hook_dispatch(argv: list[str]) -> int | None:
    """Bypass argparse on `git ctx hook <client> [--user]` (letting `-h`/`--help` fall through)."""
    if (
        len(argv) >= 2
        and argv[0] == "hook"
        and argv[1] in ("claude", "codex", "antigravity", "cursor", "gemini")
        and all(a == "--user" for a in argv[2:])
    ):
        from .hook import run_hook_stdin

        return run_hook_stdin(argv[1], user_level=("--user" in argv[2:]))
    return None


def _warn_if_glob_matches_nothing(repo: Any, anchors: list[Any]) -> None:
    from .anchor import glob_matches
    from .render import sanitize_text
    from .repo import list_repo_files

    globs = [a for a in anchors if a.kind == "glob"]
    if not globs:
        return
    repo_files, _ = list_repo_files(repo.root, limit=None)
    for a in globs:
        if not any(glob_matches(a.path, f) for f in repo_files):
            print(
                f"warning: glob anchor '{sanitize_text(a.path)}' currently matches 0 files in this repository",
                file=sys.stderr,
            )


def _build_note_object(
    repo: Any,
    kind: str,
    text: str,
    why: str | None,
    anchor_specs: list[str],
    cwd: Path,
    client: str | None = None,
    session: str | None = None,
) -> tuple[Note, list[str]]:
    from .anchor import parse_and_build_anchor
    from .store import scan_note_secrets
    from .ulid import new_ulid

    anchors = [parse_and_build_anchor(spec, repo.root, cwd=cwd) for spec in anchor_specs]
    validate_new_note_fields(kind, text, why, anchors)

    resolved_client = client or os.environ.get("GIT_CTX_CLIENT") or None
    resolved_session = session or os.environ.get("GIT_CTX_SESSION") or None
    if resolved_client is not None:
        ensure_valid_utf8(resolved_client, "client", as_validation=True)
    if resolved_session is not None:
        ensure_valid_utf8(resolved_session, "session", as_validation=True)

    note = Note(
        v=SCHEMA_VERSION,
        id=new_ulid(),
        kind=kind,
        text=text.strip(),
        why=why.strip() if why and why.strip() else None,
        anchors=anchors,
        status="active",
        branch=repo.branch,
        commit=repo.head,
        client=resolved_client,
        session=resolved_session,
    )
    return note, scan_note_secrets(note)


def _cmd_note(args: Any, repo: Any, cwd: Path) -> int:
    from .render import render_json, sanitize_text, short_id
    from .store import save_notes_batch

    if args.json_input is not None:
        if args.json_input == "-":
            raw_text = sys.stdin.read()
        else:
            raw_text = Path(args.json_input).read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                f"invalid JSON input: {exc}",
                example='echo \'{"kind":"decision","text":"...","why":"...","anchors":["src/a.py"]}\' | git ctx note --json -',
            ) from exc

        items = parsed if isinstance(parsed, list) else [parsed]
        if not items:
            raise ValidationError("JSON input contains no notes")
        if len(items) > MAX_BATCH_NOTES:
            raise ValidationError(f"batch exceeds maximum of {MAX_BATCH_NOTES} notes ({len(items)} given)")

        # Strict JSON type validation before writing anything (atomic batch; Neon M3).
        staged: list[tuple[Note, list[str]]] = []
        for idx, obj in enumerate(items):
            if not isinstance(obj, dict):
                raise ValidationError(f"item {idx} must be a JSON object")
            kind = obj.get("kind")
            if not isinstance(kind, str) or not kind.strip():
                raise ValidationError(f"item {idx}: 'kind' must be a non-empty string")
            text = obj.get("text")
            if not isinstance(text, str):
                raise ValidationError(f"item {idx}: 'text' must be a string")
            why = obj.get("why")
            if why is not None and not isinstance(why, str):
                raise ValidationError(f"item {idx}: 'why' must be a string or null")
            raw_anchors = obj.get("anchors") if "anchors" in obj else obj.get("at", [])
            if isinstance(raw_anchors, str):
                raw_anchors = [raw_anchors]
            if not isinstance(raw_anchors, list) or not all(isinstance(a, str) for a in raw_anchors):
                raise ValidationError(f"item {idx}: 'anchors' must be a list of strings")
            client = obj.get("client")
            if client is not None and not isinstance(client, str):
                raise ValidationError(f"item {idx}: 'client' must be a string or null")
            session = obj.get("session")
            if session is not None and not isinstance(session, str):
                raise ValidationError(f"item {idx}: 'session' must be a string or null")

            staged.append(
                _build_note_object(
                    repo,
                    kind=kind.strip(),
                    text=text,
                    why=why,
                    anchor_specs=raw_anchors,
                    cwd=cwd,
                    client=client,
                    session=session,
                )
            )

        notes = [n for n, _ in staged]
        save_notes_batch(repo, notes, visibility="private")
        for note, hits in staged:
            _warn_if_glob_matches_nothing(repo, note.anchors)
            if hits:
                print(
                    f"warning: possible secret detected in {short_id(note.id)} ({', '.join(hits)}); "
                    "sharing will be blocked unless redacted",
                    file=sys.stderr,
                )

        if args.as_json:
            print(render_json([n.to_dict() for n in notes]))
        else:
            for n in notes:
                print(f"saved {short_id(n.id)} ({n.kind}): {sanitize_text(n.text)}")
        return 0

    if not args.kind or args.text is None:
        raise ValidationError(
            "expected `<kind> <text>` or `--json <file|->`",
            example='git ctx note dead_end "Polling localStorage" --why "Refresh loop in Safari 17" --at src/auth.ts:10-25',
        )

    note, hits = _build_note_object(
        repo,
        kind=args.kind,
        text=args.text,
        why=args.why,
        anchor_specs=args.at or [],
        cwd=cwd,
    )
    save_notes_batch(repo, [note], visibility="private")
    _warn_if_glob_matches_nothing(repo, note.anchors)
    if hits:
        print(
            f"warning: possible secret detected ({', '.join(hits)}); sharing will be blocked unless redacted",
            file=sys.stderr,
        )
    if args.as_json:
        print(render_json(note.to_dict()))
    else:
        print(f"saved {short_id(note.id)} ({note.kind}): {sanitize_text(note.text)}")
    return 0


def _emit_warnings(warnings: list[str]) -> None:
    from .render import sanitize_text

    for w in warnings:
        print(f"warning: {sanitize_text(w)}", file=sys.stderr)


def _cmd_context(args: Any, repo: Any, cwd: Path) -> int:
    from .anchor import FileCache
    from .render import render_context_text, render_json
    from .repo import list_diff_paths, normalize_repo_path
    from .select import select_for_paths
    from .store import load_all_notes

    if args.limit < 1:
        raise ValidationError("--limit must be >= 1")
    if args.max_chars < 50:
        raise ValidationError("--max-chars must be >= 50")

    paths: list[str] = [normalize_repo_path(repo.root, p, cwd=cwd) for p in (args.paths or [])]
    if args.diff is not None:
        base = None if args.diff == "__HEAD__" else args.diff
        for dp in list_diff_paths(repo.root, base=base):
            if dp not in paths:
                paths.append(dp)
    if not paths:
        if args.diff is not None:
            if args.as_json:
                print("[]")
            return 0
        raise ValidationError(
            "provide one or more file paths or pass `--diff [base]`",
            example="git ctx context --diff",
        )

    loaded = load_all_notes(repo, target_paths=paths)
    _emit_warnings(loaded.warnings)

    items = select_for_paths(loaded.notes, repo, paths, cache=FileCache(repo.root))
    if args.as_json:
        print(render_json([e.to_dict() for e in items]))
        return 0

    text, _ = render_context_text(items, paths, max_items=args.limit, max_chars=args.max_chars)
    if text:
        print(text)
    return 0


def _cmd_brief(args: Any, repo: Any) -> int:
    from .anchor import FileCache
    from .render import render_brief_markdown, render_brief_text, render_json
    from .repo import list_diff_paths
    from .select import select_for_brief_with_meta, select_for_paths
    from .store import load_all_notes

    if args.max_chars < 50:
        raise ValidationError("--max-chars must be >= 50")

    loaded = load_all_notes(repo)
    _emit_warnings(loaded.warnings)
    cache = FileCache(repo.root)

    if args.diff is not None:
        base = None if args.diff == "__HEAD__" else args.diff
        diff_paths = list_diff_paths(repo.root, base=base)
        all_diff = select_for_paths(loaded.notes, repo, diff_paths, cache=cache, include_gone=True) if diff_paths else []
        gone_count = sum(1 for e in all_diff if e.validity == "gone")
        if args.stale:
            items = [e for e in all_diff if e.validity in ("needs_check", "gone", "code_changed", "moved")]
        else:
            items = [e for e in all_diff if e.validity != "gone"]
    else:
        items, gone_count = select_for_brief_with_meta(loaded.notes, repo, stale_only=args.stale, cache=cache)

    if args.as_json:
        print(render_json([e.to_dict() for e in items]))
    elif args.markdown:
        print(render_brief_markdown(items, repo), end="")
    else:
        text, _ = render_brief_text(
            items,
            repo,
            max_chars=args.max_chars,
            stale_only=args.stale,
            gone_count=gone_count,
        )
        if text:
            print(text)

    if args.fail_on_stale and (gone_count > 0 or any(e.validity in ("needs_check", "gone", "moved") for e in items)):
        return 1
    return 0


def _cmd_list(args: Any, repo: Any) -> int:
    from .anchor import FileCache
    from .render import render_json, render_list_text
    from .select import filter_notes_for_list
    from .store import load_all_notes

    loaded = load_all_notes(repo)
    _emit_warnings(loaded.warnings)
    items = filter_notes_for_list(
        loaded.notes,
        repo,
        kind=args.kind,
        status=args.status,
        visibility=args.visibility,
        branch=args.branch,
        match=args.match,
        cache=FileCache(repo.root),
    )
    if args.as_json:
        print(render_json([e.to_dict() for e in items]))
    else:
        print(render_list_text(items))
    return 0


def _cmd_show(args: Any, repo: Any) -> int:
    from .anchor import FileCache, evaluate_note, find_moved_anchor_in_repo
    from .model import EvaluatedNote
    from .render import render_diff_for_note, render_json, render_show_text
    from .store import resolve_note_by_id

    stored = resolve_note_by_id(repo, args.id)
    cache = FileCache(repo.root)
    ev = evaluate_note(stored.note, stored.visibility, cache)

    # Detect moved/renamed spans in `show` too (Neon M2).
    if ev.validity == "gone":
        for aidx, anchor in enumerate(stored.note.anchors):
            if anchor.kind in ("span", "file"):
                found = find_moved_anchor_in_repo(repo.root, anchor, stored.note.commit, cache)
                if found is not None:
                    new_path, start_line, unchanged, _ = found
                    ev = EvaluatedNote(
                        note=stored.note,
                        visibility=stored.visibility,
                        validity="moved" if unchanged else ("needs_check" if stored.note.kind in ("fact", "howto") else "code_changed"),
                        reason=f"moved from {anchor.path}" if unchanged else f"renamed {anchor.path} -> {new_path} and changed",
                        moved_to=new_path,
                        moved_start_line=start_line,
                        moved_anchor_index=aidx,
                    )
                    break

    if args.as_json:
        print(render_json(ev.to_dict()))
    else:
        print(render_show_text(ev))
        if args.show_diff:
            print("\n" + render_diff_for_note(ev, repo, cache=cache))
    return 0


def _cmd_confirm(args: Any, repo: Any, cwd: Path) -> int:
    from .anchor import (
        FileCache,
        build_file_anchor,
        find_moved_anchor_in_repo,
        find_span_in_file,
        parse_and_build_anchor,
    )
    from .render import render_json, short_id
    from .store import StoredNote, mutate_note

    if args.at and len(args.at) > MAX_ANCHORS:
        raise ValidationError(f"at most {MAX_ANCHORS} anchors allowed per note ({len(args.at)} given)")
    if args.text is not None:
        if not args.text.strip():
            raise ValidationError("--text cannot be empty")
        ensure_valid_utf8(args.text, "--text", as_validation=True)
        if len(args.text) > MAX_TEXT_LEN:
            raise ValidationError(f"--text exceeds {MAX_TEXT_LEN} characters")
    if args.why is not None:
        ensure_valid_utf8(args.why, "--why", as_validation=True)
        if len(args.why) > MAX_WHY_LEN:
            raise ValidationError(f"--why exceeds {MAX_WHY_LEN} characters")

    explicit_anchors = [parse_and_build_anchor(spec, repo.root, cwd=cwd) for spec in (args.at or [])]

    def _apply_confirm(stored: StoredNote) -> None:
        note = stored.note
        sid = short_id(note.id)
        if note.status == "retired":
            raise ValidationError(f"cannot confirm retired note {sid}")

        if args.text is not None:
            note.text = args.text.strip()
        if args.why is not None:
            note.why = args.why.strip() or None
        validate_new_note_fields(note.kind, note.text, note.why, explicit_anchors or note.anchors)

        if explicit_anchors:
            note.anchors = explicit_anchors
            note.commit = repo.head
            return

        cache = FileCache(repo.root)
        rebuilt = []
        for a in note.anchors:
            if a.kind == "glob":
                rebuilt.append(a)
            elif a.kind == "file":
                if cache.get_lines(a.path) is None:
                    moved = find_moved_anchor_in_repo(repo.root, a, note.commit, cache)
                    if moved is not None:
                        new_path, _, _, _ = moved
                        rebuilt.append(build_file_anchor(new_path, repo.root))
                        continue
                rebuilt.append(build_file_anchor(a.path, repo.root))
            elif a.kind == "span" and a.span is not None:
                found_start = find_span_in_file(a.path, a.span, cache)
                if found_start is not None:
                    end = found_start + a.span.lines - 1
                    rebuilt.append(parse_and_build_anchor(f"{a.path}:{found_start}-{end}", repo.root))
                    continue

                if cache.get_lines(a.path) is None:
                    if cache.get_error(a.path) == "too_large":
                        raise ValidationError(
                            f"anchored file '{a.path}' exceeds 2 MB limit and cannot be re-hashed",
                        )
                    moved = find_moved_anchor_in_repo(repo.root, a, note.commit, cache)
                    if moved is not None:
                        new_path, new_start, unchanged, _ = moved
                        if unchanged and new_start is not None:
                            new_end = new_start + a.span.lines - 1
                            rebuilt.append(parse_and_build_anchor(f"{new_path}:{new_start}-{new_end}", repo.root))
                            continue
                        raise ValidationError(
                            f"anchored file '{a.path}' was renamed to '{new_path}' and its span changed; "
                            "inspect it and pass `--at <file:start-end>` explicitly",
                            example=f"git ctx confirm {sid} --at <{new_path}:start-end>",
                        )
                    raise ValidationError(
                        f"anchored file '{a.path}' no longer exists; supply the new location explicitly with --at",
                        example=f"git ctx confirm {sid} --at <new/path:start-end>",
                    )

                multi_hint = " (note has multiple anchors; pass --at for each anchor to keep)" if len(note.anchors) > 1 else ""
                raise ValidationError(
                    f"anchored span in '{a.path}' changed; inspect the current code and pass `--at <file:start-end>` explicitly{multi_hint}",
                    example=f"git ctx confirm {sid} --at <{a.path}:start-end>",
                )
        note.anchors = rebuilt
        note.commit = repo.head

    stored = mutate_note(repo, args.id, _apply_confirm)
    _warn_if_glob_matches_nothing(repo, stored.note.anchors)
    if args.as_json:
        print(render_json(stored.note.to_dict()))
    else:
        print(f"confirmed {short_id(stored.note.id)} against current working tree")
    return 0


def _cmd_retire(args: Any, repo: Any) -> int:
    from .render import render_json, sanitize_text, short_id
    from .store import StoredNote, mutate_note, resolve_note_by_id

    if not args.reason or not args.reason.strip():
        raise ValidationError(
            "retire requires --reason",
            example=f'git ctx retire {args.id} --reason "Replaced by new retry logic"',
        )
    ensure_valid_utf8(args.reason, "--reason", as_validation=True)
    if len(args.reason) > MAX_WHY_LEN:
        raise ValidationError(
            f"--reason exceeds {MAX_WHY_LEN} characters ({len(args.reason)} given)",
        )
    superseded_full: str | None = None
    if args.by:
        superseded_full = resolve_note_by_id(repo, args.by).note.id

    def _apply_retire(stored: StoredNote) -> None:
        stored.note.status = "retired"
        stored.note.retired_reason = args.reason.strip()
        stored.note.superseded_by = superseded_full

    stored = mutate_note(repo, args.id, _apply_retire, is_retire=True)
    if args.as_json:
        print(render_json(stored.note.to_dict()))
    else:
        scope_note = ""
        if stored.visibility == "private" and repo.git_dir != repo.common_dir:
            scope_note = " (private copy retired; if shared on another branch, retire it there too)"
        print(f"retired {short_id(stored.note.id)}: {sanitize_text(stored.note.retired_reason or '')}{scope_note}")
    return 0


def _cmd_share(args: Any, repo: Any) -> int:
    from .render import render_json
    from .repo import assert_safe_shared_dir
    from .store import prepare_shared_note, resolve_note_by_id, share_note

    assert_safe_shared_dir(repo, for_write=True)
    targets = [resolve_note_by_id(repo, nid) for nid in args.ids]
    previews = []
    for stored in targets:
        dest = repo.shared_notes_dir / f"{stored.note.id}.json"
        if dest.exists() and not args.update:
            raise CtxError(f"shared note already exists at {dest} (pass `--update` to overwrite it)")
        clean = prepare_shared_note(stored, allow_update=args.update)
        previews.append((stored.note.id, clean, dest))

    if not args.yes:
        action_lbl = "Share update preview" if args.update else "Share preview"
        print(f"{action_lbl} (session/client fields stripped; nothing written yet):")
        for _, clean, dest in previews:
            rel = dest.relative_to(repo.root).as_posix()
            print(f"\n--- {rel} ---")
            print(render_json(clean.to_dict()))
        if not sys.stdin.isatty():
            upd = " --update" if args.update else ""
            print(f"\nRe-run with `{upd} --yes` to write these files to .ctx/notes/.")
            return 0
        answer = input("\nWrite these shared note file(s)? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 0

    written: list[Path] = []
    for full_id, _, _ in previews:
        dest = share_note(repo, full_id, allow_update=args.update)
        written.append(dest)

    print("Shared notes written (stage and commit manually when ready):")
    for dest in written:
        print(f"  {dest.relative_to(repo.root).as_posix()}")
    return 0


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="git ctx",
        description="Code-anchored engineering notes with staleness tracking.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"git-ctx {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_note = sub.add_parser("note", help="Record a note (or atomic batch JSON via --json -)")
    p_note.add_argument("kind", nargs="?", help=f"Note kind: {', '.join(VALID_KINDS)}")
    p_note.add_argument("text", nargs="?", help="Concise note statement")
    p_note.add_argument("--why", default=None, help="Rationale (decision) or observed failure + conditions (dead_end)")
    p_note.add_argument("--at", action="append", default=[], help="Anchor: file:start-end, file, or glob (repeatable)")
    p_note.add_argument("--json", "--input", dest="json_input", default=None, metavar="FILE|-", help="Read note(s) from JSON file or stdin ('-')")
    p_note.add_argument("--output-json", dest="as_json", action="store_true", help="Print saved note(s) as JSON")

    p_ctx = sub.add_parser("context", help="Show notes anchored to paths (or `--diff [base]`)")
    p_ctx.add_argument("paths", nargs="*", help="Repo-relative or absolute file paths")
    p_ctx.add_argument("--diff", nargs="?", const="__HEAD__", default=None, metavar="BASE", help="Include files changed vs BASE (default: HEAD + untracked)")
    p_ctx.add_argument("--limit", type=int, default=10, help="Max items to show (default: 10)")
    p_ctx.add_argument("--max-chars", type=int, default=2000, help="Strict character budget")
    p_ctx.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_brief = sub.add_parser("brief", help="Show branch/repo brief, stale audit, or Markdown handoff")
    p_brief.add_argument("--stale", action="store_true", help="List only stale, changed, moved, or gone notes")
    p_brief.add_argument("--diff", nargs="?", const="__HEAD__", default=None, metavar="BASE", help="Scope to files changed vs BASE (default: HEAD + untracked)")
    p_brief.add_argument("--fail-on-stale", action="store_true", help="Exit 1 if any needs_check/moved/gone notes are found (CI check)")
    p_brief.add_argument("--markdown", action="store_true", help="Render portable Markdown handoff")
    p_brief.add_argument("--max-chars", type=int, default=2400, help="Strict character budget for text brief")
    p_brief.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_list = sub.add_parser("list", help="Search and filter notes across kinds, status, visibility, and branches")
    p_list.add_argument("--kind", choices=VALID_KINDS, default=None, help="Filter by note kind")
    p_list.add_argument("--status", choices=("active", "retired", "all"), default="active", help="Filter by status (default: active)")
    p_list.add_argument("--visibility", choices=("private", "shared", "all"), default="all", help="Filter by visibility")
    p_list.add_argument("--branch", default=None, help="Filter by branch name")
    p_list.add_argument("--match", default=None, help="Case-insensitive substring search across text, why, and paths")
    p_list.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_show = sub.add_parser("show", help="Show full details (and optional --diff) for one note")
    p_show.add_argument("id", help="ULID or unique prefix/suffix (min 4 chars)")
    p_show.add_argument("--diff", dest="show_diff", action="store_true", help="Show unified diff of anchored code since note.commit")
    p_show.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_conf = sub.add_parser("confirm", help="Re-anchor (and optionally refresh text/why) for a note")
    p_conf.add_argument("id", help="ULID or unique prefix/suffix")
    p_conf.add_argument("--at", action="append", default=[], help="Replacement anchor(s) (required if span changed)")
    p_conf.add_argument("--text", default=None, help="Optional updated note text (in-place refresh)")
    p_conf.add_argument("--why", default=None, help="Optional updated rationale/conditions")
    p_conf.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_ret = sub.add_parser("retire", help="Retire an obsolete or superseded note")
    p_ret.add_argument("id", help="ULID or unique prefix/suffix")
    p_ret.add_argument("--reason", required=True, help="Why the note is being retired")
    p_ret.add_argument("--by", default=None, help="Optional superseding note ID")
    p_ret.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_share = sub.add_parser("share", help="Copy private note(s) into .ctx/notes/ after secret scan")
    p_share.add_argument("ids", nargs="+", help="Note ID(s) or unique prefixes/suffixes")
    p_share.add_argument("--update", action="store_true", help="Overwrite an existing shared copy in .ctx/notes/")
    p_share.add_argument("--yes", action="store_true", help="Skip interactive confirmation")

    p_inst = sub.add_parser(
        "install",
        help="Install hooks (claude/codex/antigravity/cursor/gemini) or universal AGENTS.md (`agents`)",
    )
    p_inst.add_argument("client", choices=("claude", "codex", "antigravity", "cursor", "gemini", "agents"))
    p_inst.add_argument(
        "--user",
        dest="user_level",
        action="store_true",
        help="Install globally into user-level config (supported for claude, antigravity, cursor, gemini)",
    )
    p_inst.add_argument(
        "--file",
        dest="file_override",
        default=None,
        help="Target repo-relative Markdown file for `agents` (default: AGENTS.md)",
    )
    p_inst.add_argument("--dry-run", action="store_true", help="Preview config changes without writing")

    p_uninst = sub.add_parser("uninstall", help="Remove git-ctx hooks or AGENTS.md block")
    p_uninst.add_argument("client", choices=("claude", "codex", "antigravity", "cursor", "gemini", "agents"))
    p_uninst.add_argument("--user", dest="user_level", action="store_true", help="Uninstall from user-level config")
    p_uninst.add_argument(
        "--file",
        dest="file_override",
        default=None,
        help="Target repo-relative Markdown file for `agents` (default: AGENTS.md)",
    )
    p_uninst.add_argument("--dry-run", action="store_true", help="Preview config changes without writing")

    sub.add_parser("doctor", help="Check repository, store, and client hook setup")

    p_hook = sub.add_parser("hook", help="Internal stdin/stdout hook handler for clients")
    p_hook.add_argument("client", choices=("claude", "codex", "antigravity", "cursor", "gemini"))
    p_hook.add_argument("--user", dest="user_level", action="store_true", help=argparse.SUPPRESS)

    return parser


def run(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)

    hook_rc = _fast_hook_dispatch(args_list)
    if hook_rc is not None:
        return hook_rc

    parser = _build_parser()
    if not args_list:
        parser.print_help()
        return 0

    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if not args.command:
        parser.print_help()
        return 0

    try:
        from .repo import discover_repo

        # `install/uninstall <client> --user` can run outside a Git repo too!
        if args.command in ("install", "uninstall") and getattr(args, "user_level", False):
            from .install import install_client, uninstall_client

            fn = install_client if args.command == "install" else uninstall_client
            for line in fn(
                None,
                args.client,
                dry_run=args.dry_run,
                user_level=True,
                file_override=getattr(args, "file_override", None),
            ):
                print(line)
            return 0

        cwd = Path.cwd()
        repo = discover_repo(cwd)

        if args.command == "note":
            return _cmd_note(args, repo, cwd)
        if args.command == "context":
            return _cmd_context(args, repo, cwd)
        if args.command == "brief":
            return _cmd_brief(args, repo)
        if args.command == "list":
            return _cmd_list(args, repo)
        if args.command == "show":
            return _cmd_show(args, repo)
        if args.command == "confirm":
            return _cmd_confirm(args, repo, cwd)
        if args.command == "retire":
            return _cmd_retire(args, repo)
        if args.command == "share":
            return _cmd_share(args, repo)
        if args.command == "install":
            from .install import install_client

            for line in install_client(
                repo,
                args.client,
                dry_run=args.dry_run,
                user_level=args.user_level,
                file_override=args.file_override,
            ):
                print(line)
            return 0
        if args.command == "uninstall":
            from .install import uninstall_client

            for line in uninstall_client(
                repo,
                args.client,
                dry_run=args.dry_run,
                user_level=args.user_level,
                file_override=args.file_override,
            ):
                print(line)
            return 0
        if args.command == "doctor":
            from .install import run_doctor

            rc, lines = run_doctor(repo)
            for line in lines:
                print(line)
            return rc
        if args.command == "hook":
            from .hook import run_hook_stdin

            return run_hook_stdin(args.client, user_level=args.user_level)
        raise ValidationError(f"unknown command: {args.command}")

    except RepoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except ValidationError as exc:
        print(exc.format_message(), file=sys.stderr)
        return 2
    except CtxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    sys.exit(run())
