"""Note selection, priority ranking, session deduplication, and per-note fault isolation."""

from __future__ import annotations

from .anchor import FileCache, evaluate_note, find_moved_span_in_repo
from .model import EvaluatedNote
from .repo import RepoInfo
from .store import StoredNote

_KIND_PRIORITY = {
    "dead_end": 1,
    "howto": 2,
    "decision": 3,
    "fact": 4,
    "next": 5,
}


def _rank_key(ev: EvaluatedNote) -> tuple[int, int]:
    if ev.validity == "needs_check":
        val_rank = 0
    elif ev.validity == "moved":
        val_rank = 1
    elif ev.validity == "code_changed":
        val_rank = 2
    else:
        val_rank = 3
    kind_rank = _KIND_PRIORITY.get(ev.note.kind, 9)
    return (val_rank, kind_rank)


def sort_evaluated(items: list[EvaluatedNote]) -> list[EvaluatedNote]:
    items_by_recency = sorted(items, key=lambda e: (e.note.created_at, e.note.id), reverse=True)
    return sorted(items_by_recency, key=_rank_key)


def select_for_paths(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    target_paths: list[str],
    cache: FileCache | None = None,
    include_gone: bool = False,
) -> list[EvaluatedNote]:
    """Return active notes matching any of target_paths, ranked by urgency."""
    fc = cache or FileCache(repo.root)
    results: list[EvaluatedNote] = []

    for item in stored_notes:
        note = item.note
        if note.status != "active":
            continue
        if note.kind == "next" and note.branch and repo.branch and note.branch != repo.branch:
            continue
        try:
            ev = evaluate_note(
                note=note,
                visibility=item.visibility,
                cache=fc,
                target_paths=target_paths,
            )
        except Exception:
            continue
        if not ev.matched_paths:
            continue
        if ev.validity == "gone" and not include_gone:
            continue
        results.append(ev)

    return sort_evaluated(results)


def select_for_brief(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    stale_only: bool = False,
    cache: FileCache | None = None,
) -> list[EvaluatedNote]:
    """Return active notes relevant to the current branch/repo for `brief`."""
    fc = cache or FileCache(repo.root)
    results: list[EvaluatedNote] = []

    for item in stored_notes:
        note = item.note
        if note.status != "active":
            continue
        if note.kind == "next" and note.branch and repo.branch and note.branch != repo.branch:
            continue
        try:
            ev = evaluate_note(
                note=note,
                visibility=item.visibility,
                cache=fc,
                target_paths=None,
            )
        except Exception:
            continue

        # On `brief --stale`, run a bounded scan for moved spans so moved notes are surfaced accurately.
        if stale_only and ev.validity == "gone":
            for aidx, anchor in enumerate(note.anchors):
                if anchor.kind == "span" and anchor.span is not None:
                    found = find_moved_span_in_repo(repo.root, anchor.span, fc, skip_path=anchor.path)
                    if found is not None:
                        new_path, start_line = found
                        ev = EvaluatedNote(
                            note=note,
                            visibility=item.visibility,
                            validity="moved",
                            reason=f"moved from {anchor.path}",
                            moved_to=new_path,
                            moved_start_line=start_line,
                            moved_anchor_index=aidx,
                        )
                        break

        if stale_only:
            if ev.validity in ("needs_check", "gone", "code_changed", "moved"):
                results.append(ev)
        else:
            if ev.validity == "gone":
                continue
            results.append(ev)

    return sort_evaluated(results)


def filter_unshown(items: list[EvaluatedNote], shown_map: dict[str, str]) -> list[EvaluatedNote]:
    """Filter out notes already shown in this channel with the exact same validity state."""
    return [ev for ev in items if shown_map.get(ev.note.id) != ev.validity]


def mark_shown(items: list[EvaluatedNote], shown_map: dict[str, str]) -> None:
    for ev in items:
        shown_map[ev.note.id] = ev.validity
