"""Atomic JSON note storage, full RMW OS locking, per-worktree cache, secret scanning, and sharing."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .model import (
    CtxError,
    MAX_NOTE_FILE_BYTES,
    Note,
    UnsupportedVersionError,
    ValidationError,
    utc_now_iso,
)
from .repo import RepoInfo, assert_safe_shared_dir

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("API Secret Key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("Bearer/JWT Token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("URI Credentials", re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:[^/\s@]{4,}@[^\s/]+")),
    (
        "Credential Assignment",
        re.compile(
            r"""(?i)(?:['"]?[A-Z0-9_]*(?:password|passwd|secret|api[_-]?key|access[_-]?token|private[_-]?key|secret[_-]?access[_-]?key)['"]?)\s*[:=]\s*['"]?[A-Za-z0-9/+=._-]{6,}"""
        ),
    ),
]


def scan_secrets(text: str) -> list[str]:
    """Return list of secret pattern names matched in text."""
    return [name for name, rx in SECRET_PATTERNS if rx.search(text)]


def scan_note_secrets(note: Note) -> list[str]:
    parts = [note.text]
    if note.why:
        parts.append(note.why)
    if note.branch:
        parts.append(note.branch)
    if note.retired_reason:
        parts.append(note.retired_reason)
    for a in note.anchors:
        parts.append(a.path)
        if a.label:
            parts.append(a.label)
    return scan_secrets("\n".join(parts))


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    fsync: bool = True,
    follow_symlink: bool = False,
    default_mode: int = 0o644,
) -> None:
    """Write bytes atomically, preserving file mode and optionally following symlinks."""
    target = path.resolve() if (follow_symlink and path.is_symlink()) else path
    target.parent.mkdir(parents=True, exist_ok=True)

    mode: int | None = None
    try:
        mode = target.stat().st_mode & 0o777
    except OSError:
        mode = default_mode

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    fsync: bool = True,
    follow_symlink: bool = False,
) -> None:
    """Write JSON atomically via temp file + optional fsync + os.replace."""
    serialized = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(path, serialized, fsync=fsync, follow_symlink=follow_symlink)


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def store_lock(repo: RepoInfo) -> Iterator[None]:
    """Acquire an exclusive advisory lock on <git-common-dir>/ctx/.lock."""
    with _file_lock(repo.private_ctx_dir / ".lock"):
        yield


@dataclass
class StoredNote:
    note: Note
    visibility: str  # "private" | "shared"
    path: Path


@dataclass
class LoadResult:
    notes: list[StoredNote] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _load_dir(directory: Path, visibility: str, warnings: list[str]) -> list[StoredNote]:
    if not directory.is_dir():
        return []
    out: list[StoredNote] = []
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        warnings.append(f"could not read {directory}: {exc}")
        return []

    for entry in entries:
        name = entry.name
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                warnings.append(f"skipped non-regular note file: {name}")
                continue
            size = entry.stat(follow_symlinks=False).st_size
            if size > MAX_NOTE_FILE_BYTES:
                warnings.append(f"skipped oversized note file ({size} bytes): {name}")
                continue
            with open(entry.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            note = Note.from_dict(raw)
        except UnsupportedVersionError as exc:
            warnings.append(f"skipped {name}: {exc}")
            continue
        except Exception as exc:
            warnings.append(f"skipped malformed note file {name}: {exc}")
            continue
        out.append(StoredNote(note=note, visibility=visibility, path=Path(entry.path)))
    return out


def _invalidate_cache(repo: RepoInfo) -> None:
    with contextlib.suppress(OSError):
        repo.cache_file.unlink()


def _manifest_hash(repo: RepoInfo, include_shared: bool) -> tuple[str, bool]:
    """Compute a fast SHA-256 digest over filenames, mtimes, sizes, and modes."""
    h = hashlib.sha256()
    has_any = False
    dirs: list[tuple[str, Path]] = []
    if include_shared:
        dirs.append(("s", repo.shared_notes_dir))
    dirs.append(("p", repo.private_notes_dir))

    for visibility, directory in dirs:
        if not directory.is_dir():
            continue
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(".json"):
                continue
            has_any = True
            try:
                st = entry.stat(follow_symlinks=False)
                h.update(f"{visibility}\0{name}\0{st.st_mtime_ns}\0{st.st_size}\0{st.st_mode}\n".encode("utf-8"))
            except OSError:
                h.update(f"{visibility}\0{name}\0err\n".encode("utf-8"))
    return h.hexdigest(), has_any


def _write_cache_best_effort(
    repo: RepoInfo,
    mhash: str,
    notes: list[StoredNote],
    warnings: list[str],
) -> None:
    try:
        cpath = repo.cache_file
        by_path: dict[str, list[int]] = {}
        globs: list[int] = []
        span_paths: dict[str, list[int]] = {}
        serialized_notes = []
        for idx, s in enumerate(notes):
            nd = s.note.to_dict()
            serialized_notes.append({"v": s.visibility, "p": str(s.path), "n": nd})
            if s.note.status != "active":
                continue
            for a in s.note.anchors:
                if a.kind == "glob":
                    globs.append(idx)
                else:
                    by_path.setdefault(a.path, []).append(idx)
                    if a.kind == "span":
                        span_paths.setdefault(a.path, []).append(idx)

        payload = {
            "v": 3,
            "hash": mhash,
            "warnings": warnings,
            "by_path": by_path,
            "globs": globs,
            "span_paths": span_paths,
            "notes": serialized_notes,
        }
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        atomic_write_bytes(cpath, data, fsync=False, default_mode=0o600)
    except Exception:
        pass


def load_all_notes(repo: RepoInfo, target_paths: list[str] | None = None, use_cache: bool = True) -> LoadResult:
    """Load private and shared notes, using a per-worktree mtime/size cache when valid.

    Malformed notes are skipped and their warnings are cached alongside valid notes so
    one bad file never permanently disables caching.
    """
    shared_safe = True
    shared_dir_warning: str | None = None
    try:
        assert_safe_shared_dir(repo, for_write=False)
    except CtxError as exc:
        shared_safe = False
        shared_dir_warning = str(exc)

    mhash, has_any = _manifest_hash(repo, include_shared=shared_safe)

    cpath = repo.cache_file
    if use_cache and has_any and cpath.is_file():
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached.get("v") == 3 and cached.get("hash") == mhash:
                raw_items = cached.get("notes", [])
                if target_paths is not None:
                    by_path = cached.get("by_path", {})
                    cand_indices: set[int] = set(cached.get("globs", []))
                    for tp in target_paths:
                        cand_indices.update(by_path.get(tp, ()))
                    for spath, idxs in cached.get("span_paths", {}).items():
                        if not (repo.root / spath).is_file():
                            cand_indices.update(idxs)
                    selected = [raw_items[i] for i in sorted(cand_indices)]
                else:
                    selected = raw_items
                cached_notes = [
                    StoredNote(
                        note=Note.from_dict(item["n"]),
                        visibility=item["v"],
                        path=Path(item["p"]),
                    )
                    for item in selected
                ]
                cached_warnings = list(cached.get("warnings", []))
                if shared_dir_warning:
                    cached_warnings.insert(0, shared_dir_warning)
                return LoadResult(notes=cached_notes, warnings=cached_warnings)
        except Exception:
            pass

    warnings: list[str] = []
    if shared_dir_warning:
        warnings.append(shared_dir_warning)
    shared = _load_dir(repo.shared_notes_dir, "shared", warnings) if shared_safe else []
    private = _load_dir(repo.private_notes_dir, "private", warnings)

    # Dedupe by ID: retirement always wins, then newest updated_at, then shared copy.
    by_id: dict[str, StoredNote] = {}
    for item in shared:
        by_id[item.note.id] = item
    for item in private:
        existing = by_id.get(item.note.id)
        if existing is None:
            by_id[item.note.id] = item
            continue
        if item.note.status == "retired" and existing.note.status != "retired":
            by_id[item.note.id] = item
        elif existing.note.status != "retired" and item.note.updated_at > existing.note.updated_at:
            by_id[item.note.id] = item

    notes = sorted(by_id.values(), key=lambda s: (s.note.created_at, s.note.id))
    if use_cache and has_any:
        _write_cache_best_effort(repo, mhash, notes, [w for w in warnings if w != shared_dir_warning])
    return LoadResult(notes=notes, warnings=warnings)


def save_note(repo: RepoInfo, note: Note, visibility: str = "private") -> Path:
    """Save a single note atomically under the store lock."""
    return save_notes_batch(repo, [note], visibility=visibility)[0]


def save_notes_batch(repo: RepoInfo, notes: list[Note], visibility: str = "private") -> list[Path]:
    """Save one or more already-validated notes under a single store lock."""
    if visibility == "shared":
        assert_safe_shared_dir(repo, for_write=True)
        target_dir = repo.shared_notes_dir
    else:
        target_dir = repo.private_notes_dir

    written: list[Path] = []
    with store_lock(repo):
        for note in notes:
            dest = target_dir / f"{note.id}.json"
            atomic_write_json(dest, note.to_dict())
            written.append(dest)
        _invalidate_cache(repo)
    return written


def _resolve_in_list(notes: list[StoredNote], id_query: str) -> StoredNote:
    needle = id_query.strip().upper()
    if len(needle) < 4:
        raise ValidationError(
            f"note ID '{id_query}' is too short (provide at least 4 characters)",
            example="git ctx show a1b2c3d4",
        )
    exact = [s for s in notes if s.note.id.upper() == needle]
    if exact:
        return exact[0]
    matches = [
        s
        for s in notes
        if s.note.id.upper().startswith(needle) or s.note.id.upper().endswith(needle)
    ]
    if not matches:
        raise CtxError(f"no note found matching '{id_query}'")
    if len(matches) > 1:
        choices = ", ".join(m.note.id[-8:].lower() for m in matches[:5])
        raise ValidationError(
            f"ambiguous note ID '{id_query}' matches {len(matches)} notes (try short IDs: {choices})",
        )
    return matches[0]


def resolve_note_by_id(repo: RepoInfo, id_query: str) -> StoredNote:
    """Resolve a full ULID, or an unambiguous prefix or suffix (min 4 chars, case-insensitive)."""
    loaded = load_all_notes(repo)
    return _resolve_in_list(loaded.notes, id_query)


def mutate_note(repo: RepoInfo, id_query: str, mutator: Callable[[StoredNote], None]) -> StoredNote:
    """Perform an atomic locked read-modify-write on a note, syncing both shared & private copies if both exist."""
    with store_lock(repo):
        loaded = load_all_notes(repo, use_cache=False)
        stored = _resolve_in_list(loaded.notes, id_query)
        shared_path = repo.shared_notes_dir / f"{stored.note.id}.json"
        private_path = repo.private_notes_dir / f"{stored.note.id}.json"
        has_shared = shared_path.is_file() and not shared_path.is_symlink()
        if stored.visibility == "shared" or has_shared:
            assert_safe_shared_dir(repo, for_write=True)

        mutator(stored)
        # Guard against introducing secrets into an already-shared note via retire/confirm (M2).
        if stored.visibility == "shared" or has_shared:
            hits = scan_note_secrets(stored.note)
            if hits:
                raise ValidationError(
                    f"refusing to write possible secret into shared note {stored.note.id} ({', '.join(hits)})",
                )
        stored.note.updated_at = utc_now_iso()
        atomic_write_json(stored.path, stored.note.to_dict())

        # Keep both copies synchronized when a note has been shared (fixes H-4: retire/confirm across worktrees).
        if stored.path != private_path and private_path.is_file() and not private_path.is_symlink():
            atomic_write_json(private_path, stored.note.to_dict())
        elif stored.path != shared_path and has_shared:
            clean_shared = Note(
                v=stored.note.v,
                id=stored.note.id,
                kind=stored.note.kind,
                text=stored.note.text,
                why=stored.note.why,
                anchors=list(stored.note.anchors),
                status=stored.note.status,
                retired_reason=stored.note.retired_reason,
                superseded_by=stored.note.superseded_by,
                branch=stored.note.branch,
                commit=stored.note.commit,
                client=None,
                session=None,
                created_at=stored.note.created_at,
                updated_at=stored.note.updated_at,
            )
            atomic_write_json(shared_path, clean_shared.to_dict())
        _invalidate_cache(repo)
        return stored


def prepare_shared_note(stored: StoredNote) -> Note:
    """Return a sanitized copy of a private note ready for .ctx/notes/."""
    if stored.visibility == "shared":
        raise CtxError(f"note {stored.note.id} is already shared at {stored.path}")

    hits = scan_note_secrets(stored.note)
    if hits:
        raise ValidationError(
            f"refusing to share note {stored.note.id}: possible secret detected ({', '.join(hits)})",
        )

    return Note(
        v=stored.note.v,
        id=stored.note.id,
        kind=stored.note.kind,
        text=stored.note.text,
        why=stored.note.why,
        anchors=list(stored.note.anchors),
        status=stored.note.status,
        retired_reason=stored.note.retired_reason,
        superseded_by=stored.note.superseded_by,
        branch=stored.note.branch,
        commit=stored.note.commit,
        client=None,
        session=None,
        created_at=stored.note.created_at,
        updated_at=utc_now_iso(),
    )


def share_note(repo: RepoInfo, id_query: str) -> Path:
    """Write a sanitized shared copy into .ctx/notes/<id>.json under lock.

    Retains the private copy in <git-common-dir>/ctx/notes/ so linked worktrees
    and branches without the committed file do not lose access to the note.
    """
    assert_safe_shared_dir(repo, for_write=True)
    with store_lock(repo):
        loaded = load_all_notes(repo, use_cache=False)
        stored = _resolve_in_list(loaded.notes, id_query)
        clean = prepare_shared_note(stored)
        dest = repo.shared_notes_dir / f"{clean.id}.json"
        if dest.exists():
            raise CtxError(f"shared note already exists at {dest}")
        atomic_write_json(dest, clean.to_dict())
        _invalidate_cache(repo)
        return dest


# --- Per-session hook state (locked RMW, separate brief vs file dedup) ---

@dataclass
class SessionState:
    session_key: str
    shown_brief: dict[str, str] = field(default_factory=dict)  # note_id -> validity
    shown_files: dict[str, str] = field(default_factory=dict)  # note_id -> validity
    edited_files: bool = False
    command_failed: bool = False
    note_saved: bool = False
    stop_reminded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "shown_brief": self.shown_brief,
            "shown_files": self.shown_files,
            "edited_files": self.edited_files,
            "command_failed": self.command_failed,
            "note_saved": self.note_saved,
            "stop_reminded": self.stop_reminded,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], session_key: str) -> SessionState:
        sb = raw.get("shown_brief")
        sf = raw.get("shown_files")
        return cls(
            session_key=session_key,
            shown_brief=dict(sb) if isinstance(sb, dict) else {},
            shown_files=dict(sf) if isinstance(sf, dict) else {},
            edited_files=bool(raw.get("edited_files", False)),
            command_failed=bool(raw.get("command_failed", False)),
            note_saved=bool(raw.get("note_saved", False)),
            stop_reminded=bool(raw.get("stop_reminded", False)),
        )


def _session_paths(repo: RepoInfo, session_key: str) -> tuple[Path, Path]:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
    return repo.sessions_dir / f"{digest}.json", repo.sessions_dir / f"{digest}.lock"


def update_session_state(
    repo: RepoInfo,
    session_key: str,
    mutator: Callable[[SessionState], Any],
) -> tuple[SessionState, Any]:
    """Locked read-modify-write for per-session state so parallel hooks never lose flags."""
    state_path, lock_path = _session_paths(repo, session_key)
    with _file_lock(lock_path):
        state = SessionState(session_key=session_key)
        if state_path.is_file():
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state = SessionState.from_dict(raw, session_key)
            except Exception:
                pass
        result = mutator(state)
        data = (json.dumps(state.to_dict(), ensure_ascii=False) + "\n").encode("utf-8")
        atomic_write_bytes(state_path, data, fsync=False, default_mode=0o600)
        return state, result


def prune_old_sessions(repo: RepoInfo, max_age_seconds: int = 14 * 86400) -> None:
    """Best-effort cleanup of stale session files older than max_age_seconds."""
    if not repo.sessions_dir.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    try:
        with os.scandir(repo.sessions_dir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(entry.path)
                except OSError:
                    continue
    except OSError:
        pass
