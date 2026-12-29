"""Command-line interface for git-ctx with fast path for hooks and clear exit codes."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .model import (
    CtxError,
    MAX_ANCHORS,
    MAX_BATCH_NOTES,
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
    """Bypass argparse on `git ctx hook <client>` to minimize hook startup latency."""
    if len(argv) >= 2 and argv[0] == "hook" and argv[1] in ("claude", "codex"):
        from .hook import run_hook_stdin

        return run_hook_stdin(argv[1])
    return None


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
    from .render import render_json, short_id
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

        # Validate & construct ALL notes before writing anything (atomic batch).
        staged: list[tuple[Note, list[str]]] = []
        for idx, obj in enumerate(items):
            if not isinstance(obj, dict):
                raise ValidationError(f"item {idx} must be a JSON object")
            kind = str(obj.get("kind", "")).strip()
            text = str(obj.get("text", ""))
            why = obj.get("why")
            if why is not None:
                why = str(why)
            raw_anchors = obj.get("anchors") or obj.get("at") or []
            if isinstance(raw_anchors, str):
                raw_anchors = [raw_anchors]
            if not isinstance(raw_anchors, list):
                raise ValidationError(f"item {idx}: anchors must be a list of strings")
            staged.append(
                _build_note_object(
                    repo,
                    kind=kind,
                    text=text,
                    why=why,
                    anchor_specs=[str(a) for a in raw_anchors],
                    cwd=cwd,
                    client=obj.get("client") if isinstance(obj.get("client"), str) else None,
                    session=obj.get("session") if isinstance(obj.get("session"), str) else None,
                )
            )

        notes = [n for n, _ in staged]
        save_notes_batch(repo, notes, visibility="private")
        for note, hits in staged:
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
                print(f"saved {short_id(n.id)} ({n.kind}): {n.text}")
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
    if hits:
        print(
            f"warning: possible secret detected ({', '.join(hits)}); sharing will be blocked unless redacted",
            file=sys.stderr,
        )
    if args.as_json:
        print(render_json(note.to_dict()))
    else:
        print(f"saved {short_id(note.id)} ({note.kind}): {note.text}")
    return 0


def _emit_warnings(warnings: list[str]) -> None:
    from .render import sanitize_text

    for w in warnings:
        print(f"warning: {sanitize_text(w)}", file=sys.stderr)


def _cmd_context(args: Any, repo: Any, cwd: Path) -> int:
    from .anchor import FileCache
    from .render import render_context_text, render_json
    from .repo import normalize_repo_path
    from .select import select_for_paths
    from .store import load_all_notes

    paths = [normalize_repo_path(repo.root, p, cwd=cwd) for p in args.paths]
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
    from .select import select_for_brief
    from .store import load_all_notes

    loaded = load_all_notes(repo)
    _emit_warnings(loaded.warnings)

    items = select_for_brief(loaded.notes, repo, stale_only=args.stale, cache=FileCache(repo.root))
    if args.as_json:
        print(render_json([e.to_dict() for e in items]))
        return 0
    if args.markdown:
        print(render_brief_markdown(items, repo), end="")
        return 0

    text, _ = render_brief_text(items, repo, max_chars=args.max_chars, stale_only=args.stale)
    print(text)
    return 0


def _cmd_show(args: Any, repo: Any) -> int:
    from .anchor import FileCache, evaluate_note
    from .render import render_json, render_show_text
    from .store import resolve_note_by_id

    stored = resolve_note_by_id(repo, args.id)
    ev = evaluate_note(stored.note, stored.visibility, FileCache(repo.root))
    if args.as_json:
        print(render_json(ev.to_dict()))
    else:
        print(render_show_text(ev))
    return 0


def _cmd_confirm(args: Any, repo: Any, cwd: Path) -> int:
    from .anchor import (
        FileCache,
        build_file_anchor,
        find_moved_span_in_repo,
        find_span_in_file,
        parse_and_build_anchor,
    )
    from .render import render_json, short_id
    from .store import StoredNote, mutate_note

    if args.at and len(args.at) > MAX_ANCHORS:
        raise ValidationError(f"at most {MAX_ANCHORS} anchors allowed per note ({len(args.at)} given)")
    explicit_anchors = [parse_and_build_anchor(spec, repo.root, cwd=cwd) for spec in (args.at or [])]

    def _apply_confirm(stored: StoredNote) -> None:
        note = stored.note
        sid = short_id(note.id)
        if note.status == "retired":
            raise ValidationError(f"cannot confirm retired note {sid}")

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
                # Always rebuild file anchors as files, never falling back to globs (M1).
                rebuilt.append(build_file_anchor(a.path, repo.root))
            elif a.kind == "span" and a.span is not None:
                found_start = find_span_in_file(a.path, a.span, cache)
                if found_start is not None:
                    # Span bytes are unchanged (possibly shifted); update start_hint accurately.
                    end = found_start + a.span.lines - 1
                    rebuilt.append(parse_and_build_anchor(f"{a.path}:{found_start}-{end}", repo.root))
                    continue

                # Check if original file vanished (or exceeded size limit) and exact span moved elsewhere untouched.
                if cache.get_lines(a.path) is None:
                    if cache.get_error(a.path) == "too_large":
                        raise ValidationError(
                            f"anchored file '{a.path}' exceeds 2 MB limit and cannot be re-hashed",
                        )
                    moved = find_moved_span_in_repo(repo.root, a.span, cache, skip_path=a.path)
                    if moved is not None:
                        new_path, new_start = moved
                        new_end = new_start + a.span.lines - 1
                        rebuilt.append(parse_and_build_anchor(f"{new_path}:{new_start}-{new_end}", repo.root))
                        continue
                    raise ValidationError(
                        f"anchored file '{a.path}' no longer exists; supply the new location explicitly with --at",
                        example=f"git ctx confirm {sid} --at <new/path:start-end>",
                    )

                # Span bytes changed in place: refuse to blindly hash old line numbers, and use a placeholder example (H-1).
                multi_hint = " (note has multiple anchors; pass --at for each anchor to keep)" if len(note.anchors) > 1 else ""
                raise ValidationError(
                    f"anchored span in '{a.path}' changed; inspect the current code and pass `--at <file:start-end>` explicitly{multi_hint}",
                    example=f"git ctx confirm {sid} --at <{a.path}:start-end>",
                )
        note.anchors = rebuilt
        note.commit = repo.head

    stored = mutate_note(repo, args.id, _apply_confirm)
    if args.as_json:
        print(render_json(stored.note.to_dict()))
    else:
        print(f"confirmed {short_id(stored.note.id)} against current working tree")
    return 0


def _cmd_retire(args: Any, repo: Any) -> int:
    from .render import render_json, short_id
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

    stored = mutate_note(repo, args.id, _apply_retire)
    if args.as_json:
        print(render_json(stored.note.to_dict()))
    else:
        print(f"retired {short_id(stored.note.id)}: {stored.note.retired_reason}")
    return 0


def _cmd_share(args: Any, repo: Any) -> int:
    from .render import render_json
    from .repo import assert_safe_shared_dir
    from .store import prepare_shared_note, resolve_note_by_id, share_note

    assert_safe_shared_dir(repo, for_write=True)
    targets = [resolve_note_by_id(repo, nid) for nid in args.ids]
    previews = []
    for stored in targets:
        clean = prepare_shared_note(stored)
        dest = repo.shared_notes_dir / f"{clean.id}.json"
        previews.append((stored.note.id, clean, dest))

    if not args.yes:
        print("Share preview (session/client fields stripped; nothing written yet):")
        for _, clean, dest in previews:
            rel = dest.relative_to(repo.root).as_posix()
            print(f"\n--- {rel} ---")
            print(render_json(clean.to_dict()))
        if not sys.stdin.isatty():
            print("\nRe-run with `--yes` to write these files to .ctx/notes/.")
            return 0
        answer = input("\nWrite these shared note file(s)? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 0

    written: list[Path] = []
    for full_id, _, _ in previews:
        dest = share_note(repo, full_id)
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
    sub = parser.add_subparsers(dest="command")

    p_note = sub.add_parser("note", help="Record a note (or atomic batch JSON via --json -)")
    p_note.add_argument("kind", nargs="?", help=f"Note kind: {', '.join(VALID_KINDS)}")
    p_note.add_argument("text", nargs="?", help="Concise note statement")
    p_note.add_argument("--why", default=None, help="Rationale (decision) or observed failure + conditions (dead_end)")
    p_note.add_argument("--at", action="append", default=[], help="Anchor: file:start-end, file, or glob (repeatable)")
    p_note.add_argument("--json", "--input", dest="json_input", default=None, metavar="FILE|-", help="Read note(s) from JSON file or stdin ('-')")
    p_note.add_argument("--output-json", dest="as_json", action="store_true", help="Print saved note(s) as JSON")

    p_ctx = sub.add_parser("context", help="Show notes anchored to one or more paths")
    p_ctx.add_argument("paths", nargs="+", help="Repo-relative or absolute file paths")
    p_ctx.add_argument("--limit", type=int, default=10, help="Max items to show (default: 10)")
    p_ctx.add_argument("--max-chars", type=int, default=2000, help="Strict character budget")
    p_ctx.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_brief = sub.add_parser("brief", help="Show branch/repo brief or Markdown handoff")
    p_brief.add_argument("--stale", action="store_true", help="List only stale, changed, moved, or gone notes")
    p_brief.add_argument("--markdown", action="store_true", help="Render portable Markdown handoff")
    p_brief.add_argument("--max-chars", type=int, default=2400, help="Strict character budget for text brief")
    p_brief.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_show = sub.add_parser("show", help="Show full details for one note by ID or short ID")
    p_show.add_argument("id", help="ULID or unique prefix/suffix (min 4 chars)")
    p_show.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_conf = sub.add_parser("confirm", help="Re-anchor a note against current working tree")
    p_conf.add_argument("id", help="ULID or unique prefix/suffix")
    p_conf.add_argument("--at", action="append", default=[], help="Replacement anchor(s) (required if span changed)")
    p_conf.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_ret = sub.add_parser("retire", help="Retire an obsolete or superseded note")
    p_ret.add_argument("id", help="ULID or unique prefix/suffix")
    p_ret.add_argument("--reason", required=True, help="Why the note is being retired")
    p_ret.add_argument("--by", default=None, help="Optional superseding note ID")
    p_ret.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_share = sub.add_parser("share", help="Copy private note(s) into .ctx/notes/ after secret scan")
    p_share.add_argument("ids", nargs="+", help="Note ID(s) or unique prefixes/suffixes")
    p_share.add_argument("--yes", action="store_true", help="Skip interactive confirmation")

    p_inst = sub.add_parser("install", help="Install hooks for claude or codex")
    p_inst.add_argument("client", choices=("claude", "codex"))
    p_inst.add_argument("--dry-run", action="store_true", help="Preview config changes without writing")

    p_uninst = sub.add_parser("uninstall", help="Remove git-ctx hooks for claude or codex")
    p_uninst.add_argument("client", choices=("claude", "codex"))
    p_uninst.add_argument("--dry-run", action="store_true", help="Preview config changes without writing")

    sub.add_parser("doctor", help="Check repository, store, and client hook setup")

    p_hook = sub.add_parser("hook", help="Internal stdin/stdout hook handler for clients")
    p_hook.add_argument("client", choices=("claude", "codex"))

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
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    if not args.command:
        parser.print_help()
        return 0

    try:
        from .repo import discover_repo

        cwd = Path.cwd()
        repo = discover_repo(cwd)

        if args.command == "note":
            return _cmd_note(args, repo, cwd)
        if args.command == "context":
            return _cmd_context(args, repo, cwd)
        if args.command == "brief":
            return _cmd_brief(args, repo)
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

            for line in install_client(repo, args.client, dry_run=args.dry_run):
                print(line)
            return 0
        if args.command == "uninstall":
            from .install import uninstall_client

            for line in uninstall_client(repo, args.client, dry_run=args.dry_run):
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

            return run_hook_stdin(args.client)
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
