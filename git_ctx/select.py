"""Note selection, location-aware priority ranking, filtering, and session deduplication."""

from __future__ import annotations

from .anchor import FileCache, evaluate_note, find_moved_anchor_in_repo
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


def _validity_rank(validity: str) -> int:
    if validity == "needs_check":
        return 0
    if validity == "moved":
        return 1
    if validity == "code_changed":
        return 2
    return 3


def _rank_key(ev: EvaluatedNote) -> tuple[int, int]:
    return (_validity_rank(ev.validity), _KIND_PRIORITY.get(ev.note.kind, 9))


def _range_proximity_key(ev: EvaluatedNote, target_paths: list[str], focus_range: tuple[int, int]) -> tuple[int, int]:
    """Return (tier, distance) relative to focus_range=(start, end) for location-aware delivery.

    tier 0: span overlaps focus_range
    tier 1: span in same file, ordered by line distance to focus_range
    tier 2: whole-file / glob / unlocated anchor
    """
    f_start, f_end = focus_range
    best: tuple[int, int] = (2, 10**9)
    tset = set(target_paths)

    for idx, a in enumerate(ev.note.anchors):
        if a.kind != "span" or a.span is None:
            continue
        if a.path not in tset and ev.moved_to not in tset:
            continue
        if ev.moved_to in tset and ev.moved_anchor_index == idx and ev.moved_start_line is not None:
            s_start = ev.moved_start_line
        else:
            s_start = ev.resolved_lines.get(idx, a.span.start_hint)
        s_end = s_start + a.span.lines - 1
        if s_start <= f_end and f_start <= s_end:
            return (0, 0)
        dist = (f_start - s_end) if s_end < f_start else (s_start - f_end)
        cand = (1, dist)
        if cand < best:
            best = cand
    return best


def sort_evaluated(
    items: list[EvaluatedNote],
    *,
    target_paths: list[str] | None = None,
    focus_range: tuple[int, int] | None = None,
) -> list[EvaluatedNote]:
    items_by_recency = sorted(items, key=lambda e: (e.note.created_at, e.note.id), reverse=True)
    if focus_range is not None and target_paths:
        return sorted(
            items_by_recency,
            key=lambda e: (
                0 if e.validity == "needs_check" else 1,
                _range_proximity_key(e, target_paths, focus_range),
                _rank_key(e),
            ),
        )
    return sorted(items_by_recency, key=_rank_key)


def select_for_paths(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    target_paths: list[str],
    cache: FileCache | None = None,
    include_gone: bool = False,
    focus_range: tuple[int, int] | None = None,
) -> list[EvaluatedNote]:
    """Return active notes matching any of target_paths, ranked by urgency and optional line focus."""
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

    return sort_evaluated(results, target_paths=target_paths, focus_range=focus_range)


def select_for_brief_with_meta(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    stale_only: bool = False,
    cache: FileCache | None = None,
) -> tuple[list[EvaluatedNote], int]:
    """Return (ranked_items, gone_count) for `brief`.

    Promotes up to 2 branch-matching `next` notes right after `needs_check` so `next`
    is never starved out of SessionStart briefs (Opus M-c).
    """
    fc = cache or FileCache(repo.root)
    results: list[EvaluatedNote] = []
    gone_count = 0

    for item in stored_notes:
        note = item.note
        if note.status != "active":
            continue
        if note.kind == "next":
            if note.branch and repo.branch and note.branch != repo.branch:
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

        if stale_only and ev.validity == "gone":
            for aidx, anchor in enumerate(note.anchors):
                if anchor.kind in ("span", "file"):
                    found = find_moved_anchor_in_repo(repo.root, anchor, note.commit, fc)
                    if found is not None:
                        new_path, start_line, unchanged, _ = found
                        validity = "moved" if unchanged else ("needs_check" if note.kind in ("fact", "howto") else "code_changed")
                        reason = f"moved from {anchor.path}" if unchanged else f"renamed {anchor.path} -> {new_path} and changed"
                        ev = EvaluatedNote(
                            note=note,
                            visibility=item.visibility,
                            validity=validity,
                            reason=reason,
                            moved_to=new_path,
                            moved_start_line=start_line,
                            moved_anchor_index=aidx,
                        )
                        break

        if ev.validity == "gone":
            gone_count += 1

        if stale_only:
            if ev.validity in ("needs_check", "gone", "code_changed", "moved"):
                results.append(ev)
        else:
            if ev.validity == "gone":
                continue
            results.append(ev)

    ranked = sort_evaluated(results)
    if not stale_only:
        needs_check = [e for e in ranked if e.validity == "needs_check"]
        next_notes = [e for e in ranked if e.note.kind == "next" and e.validity != "needs_check"]
        rest = [e for e in ranked if e.validity != "needs_check" and e.note.kind != "next"]
        # Promote up to 2 most-recent branch-matching `next` notes right after `needs_check`.
        ranked = needs_check + next_notes[:2] + rest + next_notes[2:]
    return ranked, gone_count


def select_for_brief(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    stale_only: bool = False,
    cache: FileCache | None = None,
) -> list[EvaluatedNote]:
    items, _ = select_for_brief_with_meta(stored_notes, repo, stale_only=stale_only, cache=cache)
    return items


def filter_notes_for_list(
    stored_notes: list[StoredNote],
    repo: RepoInfo,
    *,
    kind: str | None = None,
    status: str = "active",
    visibility: str = "all",
    branch: str | None = None,
    match: str | None = None,
    cache: FileCache | None = None,
) -> list[EvaluatedNote]:
    """Filter and evaluate notes for `git ctx list`."""
    fc = cache or FileCache(repo.root)
    q = match.lower() if match else None
    out: list[EvaluatedNote] = []

    for item in stored_notes:
        n = item.note
        if kind and n.kind != kind:
            continue
        if status != "all" and n.status != status:
            continue
        if visibility != "all" and item.visibility != visibility:
            continue
        if branch and n.branch != branch:
            continue
        if q:
            haystack = " ".join(
                filter(
                    None,
                    [n.id, n.text, n.why, n.branch, n.retired_reason, *(a.path for a in n.anchors)],
                )
            ).lower()
            if q not in haystack:
                continue
        try:
            ev = evaluate_note(n, item.visibility, fc)
        except Exception:
            continue
        out.append(ev)

    return sorted(out, key=lambda e: (e.note.created_at, e.note.id), reverse=True)


def filter_unshown(items: list[EvaluatedNote], shown_map: dict[str, str]) -> list[EvaluatedNote]:
    """Filter out notes already shown in this channel with the exact same validity state."""
    return [ev for ev in items if shown_map.get(ev.note.id) != ev.validity]


def mark_shown(items: list[EvaluatedNote], shown_map: dict[str, str]) -> None:
    for ev in items:
        shown_map[ev.note.id] = ev.validity
