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
    Anchor,
    CtxError,
    MAX_NOTE_FILE_BYTES,
    Note,
    UnsupportedVersionError,
    ValidationError,
    utc_now_iso,
)
from .repo import RepoInfo, assert_safe_private_dir, assert_safe_shared_dir, safe_repo_file

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


# High-confidence provider token patterns (always scanned on all fields including anchor labels).
STRONG_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("GitLab Token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Stripe Secret Key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{20,}\b")),
    ("npm Token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b")),
    ("API Secret Key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("Bearer/JWT Token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("Bearer Header Token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b")),
    ("URI Credentials", re.compile(r"(?<![A-Za-z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^/\s:@]+:[^/\s@]{4,}@[^\s/]+")),
]

# Linear-time heuristic credential assignment pattern — skips type annotations, prose, env lookups, calls & indexing.
_CRED_ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])(['"]?)(?:[A-Z0-9_]{0,40}_)?(?:[A-Z0-9]{0,20}(?:password|passwd|secret(?:[_-]?[A-Z0-9_]{1,24})?|api[_-]?key|token)|pass|private[_-]?key)\1\s*([:=])\s*(?:(['"])([^'"\n]{6,})\3|()([A-Za-z0-9/+=._!@#$%^&*-]{6,})(?![A-Za-z0-9/+=._!@#$%^&*-]))(?![\(\[])"""
)
_BENIGN_CRED_VALUES = frozenset({
    "string", "number", "boolean", "object", "unknown", "optional", "nullable",
    "undefined", "required", "redacted", "changeme", "placeholder", "example",
    "secret", "password", "passwd", "token", "apikey", "api_key",
    "process.env", "os.environ", "settings", "config",
})


def _has_cred_assignment(text: str) -> bool:
    for m in _CRED_ASSIGN_RE.finditer(text):
        sep = m.group(2)
        quote = m.group(3) or ""
        val = m.group(4) if m.group(4) is not None else (m.group(6) or "")
        low = val.lower().rstrip(";,")
        if low in _BENIGN_CRED_VALUES:
            continue
        if not quote:
            # Avoid false positives on type annotations (`secret: SecretStr`) and prose (`the token: expires after`).
            if sep == ":" and low.isalpha():
                continue
            if low.startswith(("env.", "os.", "self.", "this.", "props.", "config.", "settings.", "process.")):
                continue
            if low.startswith(("get_", "load_", "read_", "fetch_", "parse_")) and not any(c.isdigit() for c in low):
                continue
        return True
    return False


def scan_secrets(text: str, include_assignments: bool = True) -> list[str]:
    """Return list of secret pattern names matched in text."""
    hits = [name for name, rx in STRONG_SECRET_PATTERNS if rx.search(text)]
    if include_assignments and _has_cred_assignment(text):
        hits.append("Credential Assignment")
    return hits


def scan_note_secrets(note: Note) -> list[str]:
    """Scan user-authored note text/why/branch/retired_reason (and strong tokens in anchor labels)."""
    authored = [note.text]
    if note.why:
        authored.append(note.why)
    if note.branch:
        authored.append(note.branch)
    if note.retired_reason:
        authored.append(note.retired_reason)
    hits = scan_secrets("\n".join(authored), include_assignments=True)

    # On auto-extracted anchor labels/paths, only flag high-confidence tokens (avoid `secret: string;` FPs).
    auto_parts = []
    for a in note.anchors:
        auto_parts.append(a.path)
        if a.label:
            auto_parts.append(a.label)
    if auto_parts:
        for h in scan_secrets("\n".join(auto_parts), include_assignments=False):
            if h not in hits:
                hits.append(h)
    return hits


def redact_secrets(text: str) -> str:
    """Best-effort redaction for private session hints (e.g. last failed command)."""
    out = text
    for _, rx in STRONG_SECRET_PATTERNS:
        out = rx.sub("<redacted>", out)

    def _sub_cred(m: re.Match[str]) -> str:
        val = m.group(4) if m.group(4) is not None else (m.group(6) or "")
        return m.group(0).replace(val, "<redacted>") if val else m.group(0)

    out = _CRED_ASSIGN_RE.sub(_sub_cred, out)
    return out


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
    """Compute SHA-256 digest over filenames, inodes, mtimes, sizes, and modes."""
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
                h.update(
                    f"{visibility}\0{name}\0{st.st_ino}\0{st.st_mtime_ns}\0{st.st_size}\0{st.st_mode}\n".encode("utf-8")
                )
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
        content_paths: dict[str, list[int]] = {}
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
                    # Only index safe repo-relative paths.
                    try:
                        safe_repo_file(repo.root, a.path)
                    except ValidationError:
                        continue
                    by_path.setdefault(a.path, []).append(idx)
                    content_paths.setdefault(a.path, []).append(idx)

        payload = {
            "v": 4,
            "hash": mhash,
            "warnings": warnings,
            "by_path": by_path,
            "globs": globs,
            "content_paths": content_paths,
            "notes": serialized_notes,
        }
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        atomic_write_bytes(cpath, data, fsync=False, default_mode=0o600)
    except Exception:
        pass


def load_all_notes(
    repo: RepoInfo,
    target_paths: list[str] | None = None,
    use_cache: bool = True,
    *,
    include_shared: bool = True,
) -> LoadResult:
    """Load private (and optionally shared) notes using a per-worktree cache inside <common-dir>/ctx/cache/.

    `include_shared=False` is used by `--user` global hooks unless the repo has been explicitly
    opted-in, preventing untrusted cloned `.ctx/notes/` from injecting context automatically (H5).
    """
    shared_safe = include_shared
    shared_dir_warning: str | None = None
    if include_shared:
        try:
            assert_safe_shared_dir(repo, for_write=False)
        except CtxError as exc:
            shared_safe = False
            shared_dir_warning = str(exc)

    private_safe = True
    private_dir_warning: str | None = None
    try:
        assert_safe_private_dir(repo, for_write=False)
    except CtxError as exc:
        private_safe = False
        private_dir_warning = str(exc)

    mhash, has_any = _manifest_hash(repo, include_shared=shared_safe)
    if not private_safe:
        has_any = False
    if not include_shared:
        mhash = "priv:" + mhash

    cpath = repo.cache_file
    if use_cache and has_any and private_safe and cpath.is_file():
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached.get("v") == 4 and cached.get("hash") == mhash:
                raw_items = cached.get("notes", [])
                if target_paths is not None:
                    by_path = cached.get("by_path", {})
                    cand_indices: set[int] = set(cached.get("globs", []))
                    for tp in target_paths:
                        cand_indices.update(by_path.get(tp, ()))
                    # Paths in content_paths were already validated with safe_repo_file on cache write;
                    # use cheap lexical guard + os.path.isfile on the hot path (Opus M1).
                    root_str = str(repo.root)
                    for cpath_rel, idxs in cached.get("content_paths", {}).items():
                        if (
                            not cpath_rel
                            or cpath_rel.startswith("/")
                            or cpath_rel == ".git"
                            or cpath_rel.startswith(".git/")
                            or ".." in cpath_rel.split("/")
                        ):
                            continue
                        if not os.path.isfile(os.path.join(root_str, cpath_rel)):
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
                if private_dir_warning:
                    cached_warnings.insert(0, private_dir_warning)
                return LoadResult(notes=cached_notes, warnings=cached_warnings)
        except Exception:
            pass

    warnings: list[str] = []
    if private_dir_warning:
        warnings.append(private_dir_warning)
    if shared_dir_warning:
        warnings.append(shared_dir_warning)
    shared = _load_dir(repo.shared_notes_dir, "shared", warnings) if shared_safe else []
    private = _load_dir(repo.private_notes_dir, "private", warnings) if private_safe else []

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
    if use_cache and has_any and private_safe:
        _write_cache_best_effort(
            repo,
            mhash,
            notes,
            [w for w in warnings if w not in (shared_dir_warning, private_dir_warning)],
        )
    return LoadResult(notes=notes, warnings=warnings)


def repo_trusts_shared_notes(repo: RepoInfo) -> bool:
    """Return True iff the user explicitly opted this clone in to shared notes under --user hooks."""
    try:
        assert_safe_private_dir(repo, for_write=False)
    except CtxError:
        return False
    marker = repo.private_ctx_dir / "trust-shared"
    return marker.is_file() and not marker.is_symlink()


def save_note(repo: RepoInfo, note: Note, visibility: str = "private") -> Path:
    return save_notes_batch(repo, [note], visibility=visibility)[0]


def save_notes_batch(repo: RepoInfo, notes: list[Note], visibility: str = "private") -> list[Path]:
    assert_safe_private_dir(repo, for_write=True)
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
    loaded = load_all_notes(repo)
    return _resolve_in_list(loaded.notes, id_query)


def _sanitized_shared_anchors(anchors: list[Anchor]) -> list[Anchor]:
    """Drop auto-captured anchor labels on shared copies so gitignored lines can never leak (B2/H1)."""
    return [
        Anchor(
            kind=a.kind,
            path=a.path,
            span=a.span,
            sha256=a.sha256,
            label=None,
        )
        for a in anchors
    ]


def _sanitized_shared_copy(note: Note) -> Note:
    return Note(
        v=note.v,
        id=note.id,
        kind=note.kind,
        text=note.text,
        why=note.why,
        anchors=_sanitized_shared_anchors(note.anchors),
        status=note.status,
        retired_reason=note.retired_reason,
        superseded_by=note.superseded_by,
        branch=note.branch,
        commit=note.commit,
        client=None,
        session=None,
        created_at=note.created_at,
        updated_at=note.updated_at,
    )


def _load_single_note_file(path: Path) -> Note | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_NOTE_FILE_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return Note.from_dict(json.load(f))
    except Exception:
        return None


def mutate_note(
    repo: RepoInfo,
    id_query: str,
    mutator: Callable[[StoredNote], None],
    *,
    is_retire: bool = False,
) -> StoredNote:
    """Atomic locked RMW on a note, syncing both shared & private copies and blocking newly introduced secrets."""
    assert_safe_private_dir(repo, for_write=True)
    with store_lock(repo):
        loaded = load_all_notes(repo, use_cache=False)
        stored = _resolve_in_list(loaded.notes, id_query)
        shared_path = repo.shared_notes_dir / f"{stored.note.id}.json"
        private_path = repo.private_notes_dir / f"{stored.note.id}.json"
        has_shared = shared_path.is_file() and not shared_path.is_symlink()
        existing_shared: Note | None = None
        if stored.visibility == "shared" or has_shared:
            assert_safe_shared_dir(repo, for_write=True)
            if has_shared:
                existing_shared = _load_single_note_file(shared_path)
                if existing_shared is None:
                    raise CtxError(
                        f"shared copy at {shared_path} is unreadable or unsupported; "
                        f"resolve it before modifying note {stored.note.id}"
                    )

        mutator(stored)

        # Compare against the EXISTING shared file (not just the in-memory private copy) so an
        # unscanned private edit from another branch can never slip into `.ctx/notes/` (H2).
        if stored.visibility == "shared" or has_shared:
            hits_to_block: list[str] = []
            if is_retire:
                hits_to_block = scan_secrets(stored.note.retired_reason or "", include_assignments=True)
            else:
                changed_authored: list[str] = []
                if existing_shared is None or stored.note.text != existing_shared.text:
                    changed_authored.append(stored.note.text)
                if stored.note.why and (existing_shared is None or stored.note.why != existing_shared.why):
                    changed_authored.append(stored.note.why)
                if stored.note.branch and (existing_shared is None or stored.note.branch != existing_shared.branch):
                    changed_authored.append(stored.note.branch)
                if changed_authored:
                    hits_to_block.extend(scan_secrets("\n".join(changed_authored), include_assignments=True))
                old_shared_anchors = [a.to_dict() for a in existing_shared.anchors] if existing_shared else None
                if old_shared_anchors is None or [a.to_dict() for a in stored.note.anchors] != old_shared_anchors:
                    anchor_parts = [p for a in stored.note.anchors for p in (a.path, a.label or "") if p]
                    for h in scan_secrets("\n".join(anchor_parts), include_assignments=False):
                        if h not in hits_to_block:
                            hits_to_block.append(h)
            if hits_to_block:
                raise ValidationError(
                    f"refusing to write possible secret into shared note {stored.note.id} ({', '.join(hits_to_block)})",
                )

        now_iso = utc_now_iso()
        stored.note.updated_at = now_iso

        if is_retire and existing_shared is not None and has_shared:
            # Patch ONLY retirement metadata on the shared copy so private edits never leak into `.ctx/notes/`.
            existing_shared.status = stored.note.status
            existing_shared.retired_reason = stored.note.retired_reason
            existing_shared.superseded_by = stored.note.superseded_by
            existing_shared.updated_at = now_iso
            atomic_write_json(shared_path, _sanitized_shared_copy(existing_shared).to_dict())
            if stored.path == private_path or (private_path.is_file() and not private_path.is_symlink()):
                atomic_write_json(private_path, stored.note.to_dict())
        else:
            if stored.path == shared_path:
                atomic_write_json(shared_path, _sanitized_shared_copy(stored.note).to_dict())
            else:
                atomic_write_json(stored.path, stored.note.to_dict())

            if stored.path != private_path and private_path.is_file() and not private_path.is_symlink():
                atomic_write_json(private_path, stored.note.to_dict())
            elif stored.path != shared_path and has_shared:
                atomic_write_json(shared_path, _sanitized_shared_copy(stored.note).to_dict())

        _invalidate_cache(repo)
        return stored


def prepare_shared_note(stored: StoredNote, allow_update: bool = False) -> Note:
    """Return a sanitized copy of a note ready for `.ctx/notes/`."""
    if stored.visibility == "shared" and not allow_update:
        raise CtxError(
            f"note {stored.note.id} is already shared at {stored.path} (pass `--update` to overwrite it)"
        )

    hits = scan_note_secrets(stored.note)
    if hits:
        raise ValidationError(
            f"refusing to share note {stored.note.id}: possible secret detected ({', '.join(hits)})",
        )

    clean = _sanitized_shared_copy(stored.note)
    clean.updated_at = utc_now_iso()
    return clean


def share_note(repo: RepoInfo, id_query: str, allow_update: bool = False) -> Path:
    """Write (or with `allow_update=True`, refresh) a sanitized shared copy in `.ctx/notes/<id>.json`."""
    assert_safe_shared_dir(repo, for_write=True)
    with store_lock(repo):
        loaded = load_all_notes(repo, use_cache=False)
        stored = _resolve_in_list(loaded.notes, id_query)
        dest = repo.shared_notes_dir / f"{stored.note.id}.json"
        if dest.exists() and not allow_update:
            raise CtxError(f"shared note already exists at {dest} (pass `--update` to overwrite it)")
        clean = prepare_shared_note(stored, allow_update=allow_update)
        atomic_write_json(dest, clean.to_dict())
        _invalidate_cache(repo)
        return dest


# --- Per-session hook state (locked RMW, separate brief vs file dedup, prefilled Stop context) ---

@dataclass
class SessionState:
    session_key: str
    shown_brief: dict[str, str] = field(default_factory=dict)
    shown_files: dict[str, str] = field(default_factory=dict)
    edited_files: bool = False
    command_failed: bool = False
    note_saved: bool = False
    stop_reminded: bool = False
    last_failed_cmd: str | None = None
    last_edited_paths: list[str] = field(default_factory=list)
    pending_inject: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "session_key": self.session_key,
            "shown_brief": self.shown_brief,
            "shown_files": self.shown_files,
            "edited_files": self.edited_files,
            "command_failed": self.command_failed,
            "note_saved": self.note_saved,
            "stop_reminded": self.stop_reminded,
            "last_failed_cmd": self.last_failed_cmd,
            "last_edited_paths": self.last_edited_paths,
        }
        if self.pending_inject:
            d["pending_inject"] = self.pending_inject[:2]
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any], session_key: str) -> SessionState:
        sb = raw.get("shown_brief")
        sf = raw.get("shown_files")
        ep = raw.get("last_edited_paths")
        pi = raw.get("pending_inject")
        return cls(
            session_key=session_key,
            shown_brief=dict(sb) if isinstance(sb, dict) else {},
            shown_files=dict(sf) if isinstance(sf, dict) else {},
            edited_files=bool(raw.get("edited_files", False)),
            command_failed=bool(raw.get("command_failed", False)),
            note_saved=bool(raw.get("note_saved", False)),
            stop_reminded=bool(raw.get("stop_reminded", False)),
            last_failed_cmd=raw.get("last_failed_cmd") if isinstance(raw.get("last_failed_cmd"), str) else None,
            last_edited_paths=[p for p in ep if isinstance(p, str)][:3] if isinstance(ep, list) else [],
            pending_inject=[p[:1000] for p in pi if isinstance(p, str) and p][:2] if isinstance(pi, list) else [],
        )


def _session_paths(repo: RepoInfo, session_key: str) -> tuple[Path, Path]:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
    return repo.sessions_dir / f"{digest}.json", repo.sessions_dir / f"{digest}.lock"


def update_session_state(
    repo: RepoInfo,
    session_key: str,
    mutator: Callable[[SessionState], Any],
) -> tuple[SessionState, Any]:
    """Locked read-modify-write for per-session state."""
    assert_safe_private_dir(repo, for_write=True)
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
