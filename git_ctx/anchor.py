"""Anchor parsing, sliding-window line-span fingerprinting, linear glob matching, and kind-aware staleness."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .model import (
    Anchor,
    EvaluatedNote,
    MAX_LABEL_LEN,
    Note,
    Span,
    ValidationError,
    validate_glob_syntax,
)
from .repo import list_repo_files, normalize_glob, normalize_repo_path, safe_repo_file

MIN_SPAN_NONBLANK_LINES = 3
MAX_ANCHOR_FILE_BYTES = 2 * 1024 * 1024

_SPAN_RE = re.compile(r"^(.+):(\d+)-(\d+)$")
_GLOB_CHARS = frozenset("*?[")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _line_head_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:12]


def split_lines_lf(text: str) -> list[str]:
    """Split text strictly on CRLF/LF (not lone CR, \\x0c, or U+2028) so line numbers match editors."""
    norm = text.replace("\r\n", "\n")
    if not norm:
        return []
    lines = norm.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _read_file_lines_status(path: Path) -> tuple[list[str] | None, str | None]:
    """Return (lines, error_reason). error_reason is 'missing' | 'too_large' | 'unreadable' | None."""
    try:
        st = path.stat()
    except OSError:
        return None, "missing"
    if not path.is_file():
        return None, "missing"
    if st.st_size > MAX_ANCHOR_FILE_BYTES:
        return None, "too_large"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, "unreadable"
    text = raw.decode("utf-8", errors="replace")
    return split_lines_lf(text), None


def _read_normalized_lines(path: Path) -> list[str] | None:
    lines, _ = _read_file_lines_status(path)
    return lines


# --- Linear-time glob matcher (immune to catastrophic backtracking) ---

def _match_char_class(body: str, ch: str) -> bool:
    negated = False
    idx = 0
    if idx < len(body) and body[idx] in ("!", "^"):
        negated = True
        idx += 1
    matched = False
    first = True
    while idx < len(body):
        if not first and body[idx] == "]":
            break
        first = False
        if idx + 2 < len(body) and body[idx + 1] == "-":
            lo, hi = body[idx], body[idx + 2]
            if lo <= ch <= hi:
                matched = True
            idx += 3
        else:
            if body[idx] == ch:
                matched = True
            idx += 1
    return (not matched) if negated else matched


def _tokenize_segment(seg: str) -> list[tuple[str, str]]:
    """Tokenize one path segment pattern into ('*', ''), ('?', ''), ('cls', body), ('lit', ch)."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(seg)
    while i < n:
        c = seg[i]
        if c == "*":
            if not tokens or tokens[-1][0] != "*":
                tokens.append(("*", ""))
            i += 1
        elif c == "?":
            tokens.append(("?", ""))
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            close = seg.find("]", j)
            if close == -1:
                tokens.append(("lit", "["))
                i += 1
            else:
                tokens.append(("cls", seg[i + 1 : close]))
                i = close + 1
        else:
            tokens.append(("lit", c))
            i += 1
    return tokens


def _match_segment(pat_seg: str, text_seg: str) -> bool:
    """O(|pat| * |text|) single-segment glob matcher (no '/' crossing)."""
    tokens = _tokenize_segment(pat_seg)
    m, n = len(tokens), len(text_seg)
    dp = [False] * (n + 1)
    dp[0] = True
    for kind, val in tokens:
        nxt = [False] * (n + 1)
        if kind == "*":
            seen = False
            for j in range(n + 1):
                if dp[j]:
                    seen = True
                nxt[j] = seen
        else:
            for j in range(n):
                if not dp[j]:
                    continue
                ch = text_seg[j]
                if kind == "?" or (kind == "lit" and ch == val) or (kind == "cls" and _match_char_class(val, ch)):
                    nxt[j + 1] = True
        dp = nxt
    return dp[n]


def glob_matches(pattern: str, rel_path: str) -> bool:
    """O(S_pat * S_path) segment-based glob matcher supporting *, **, ?, and [...]."""
    if validate_glob_syntax(pattern) is not None:
        return False
    raw_pat_segs = pattern.split("/")
    # Collapse repeated '**' segments so '**/**/**' stays linear and compact.
    pat_segs: list[str] = []
    for seg in raw_pat_segs:
        norm_seg = "**" if seg and set(seg) == {"*"} and len(seg) >= 2 else seg
        if norm_seg == "**" and pat_segs and pat_segs[-1] == "**":
            continue
        pat_segs.append(norm_seg)

    path_segs = rel_path.split("/")
    n = len(path_segs)
    dp = [False] * (n + 1)
    dp[0] = True
    for pseg in pat_segs:
        nxt = [False] * (n + 1)
        if pseg == "**":
            seen = False
            for j in range(n + 1):
                if dp[j]:
                    seen = True
                nxt[j] = seen
        else:
            for j in range(n):
                if dp[j] and _match_segment(pseg, path_segs[j]):
                    nxt[j + 1] = True
        dp = nxt
    return dp[n]


class FileCache:
    """Per-command cache of file lines, error status, whole-file digests, and line head hashes."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self._lines: dict[str, list[str] | None] = {}
        self._status: dict[str, str | None] = {}
        self._file_hash: dict[str, str | None] = {}
        self._head_hashes: dict[str, list[str] | None] = {}

    def get_lines(self, rel_path: str) -> list[str] | None:
        if rel_path in self._lines:
            return self._lines[rel_path]
        try:
            full = safe_repo_file(self.repo_root, rel_path)
        except ValidationError:
            self._lines[rel_path] = None
            self._status[rel_path] = "missing"
            return None
        lines, err = _read_file_lines_status(full)
        self._lines[rel_path] = lines
        self._status[rel_path] = err
        return lines

    def get_error(self, rel_path: str) -> str | None:
        if rel_path not in self._status:
            self.get_lines(rel_path)
        return self._status.get(rel_path)

    def get_file_hash(self, rel_path: str) -> str | None:
        if rel_path in self._file_hash:
            return self._file_hash[rel_path]
        lines = self.get_lines(rel_path)
        if lines is None:
            self._file_hash[rel_path] = None
            return None
        digest = _sha256_text("\n".join(lines))
        self._file_hash[rel_path] = digest
        return digest

    def get_head_hashes(self, rel_path: str) -> list[str] | None:
        if rel_path in self._head_hashes:
            return self._head_hashes[rel_path]
        lines = self.get_lines(rel_path)
        if lines is None:
            self._head_hashes[rel_path] = None
            return None
        hashes = [_line_head_hash(line) for line in lines]
        self._head_hashes[rel_path] = hashes
        return hashes


def _build_span_anchor(raw_path: str, start: int, end: int, spec: str, repo_root: Path, cwd: Path | None) -> Anchor:
    if start < 1 or end < start:
        raise ValidationError(
            f"invalid line range {start}-{end} in '{spec}' (must be 1-indexed with start <= end)",
            example=f'git ctx note fact "..." --at {raw_path}:1-10',
        )
    rel_path = normalize_repo_path(repo_root, raw_path, cwd=cwd)
    full = safe_repo_file(repo_root, rel_path)
    lines, err = _read_file_lines_status(full)
    if err == "too_large":
        raise ValidationError(
            f"anchored file '{rel_path}' exceeds {MAX_ANCHOR_FILE_BYTES // (1024 * 1024)} MB limit",
        )
    if lines is None:
        raise ValidationError(
            f"anchored file does not exist or cannot be read: '{rel_path}'",
            example='git ctx note fact "..." --at existing/file.py:1-10',
        )
    if end > len(lines):
        raise ValidationError(
            f"line range {start}-{end} exceeds file length ({len(lines)} lines) in '{rel_path}'",
            example=f'git ctx note fact "..." --at {rel_path}:1-{len(lines)}',
        )
    span_lines = lines[start - 1 : end]
    nonblank = sum(1 for line in span_lines if line.strip())
    if nonblank < MIN_SPAN_NONBLANK_LINES:
        raise ValidationError(
            f"span '{spec}' has only {nonblank} non-blank line(s); "
            f"minimum is {MIN_SPAN_NONBLANK_LINES} so fingerprints do not match everywhere",
            example=f'git ctx note fact "..." --at {rel_path}:{start}-{min(len(lines), start + 5)}',
        )
    if len(span_lines) > 500:
        raise ValidationError(
            f"span '{spec}' is {len(span_lines)} lines (maximum is 500); anchor a smaller block or use a whole-file anchor",
            example=f'git ctx note fact "..." --at {rel_path}',
        )
    digest = _sha256_text("\n".join(span_lines))
    head = _line_head_hash(span_lines[0])
    # Count occurrences of this exact span in the file so edits to duplicated blocks are detected (M-4).
    head_hashes = [_line_head_hash(l) for l in lines]
    occ = 0
    span_len = len(span_lines)
    for idx in range(len(lines) - span_len + 1):
        if head_hashes[idx] == head and _sha256_text("\n".join(lines[idx : idx + span_len])) == digest:
            occ += 1
    first_nonblank = next((line.strip() for line in span_lines if line.strip()), "")
    label = _CTRL_RE.sub("", first_nonblank)[:MAX_LABEL_LEN] or None
    return Anchor(
        kind="span",
        path=rel_path,
        span=Span(lines=span_len, start_hint=start, sha256=digest, head=head, occurrences=max(1, occ)),
        label=label,
    )


def build_file_anchor(raw_path: str, repo_root: Path, cwd: Path | None = None) -> Anchor:
    rel_path = normalize_repo_path(repo_root, raw_path, cwd=cwd)
    full = safe_repo_file(repo_root, rel_path)
    lines, err = _read_file_lines_status(full)
    if err == "too_large":
        raise ValidationError(
            f"anchored file '{rel_path}' exceeds {MAX_ANCHOR_FILE_BYTES // (1024 * 1024)} MB limit",
        )
    if lines is None:
        raise ValidationError(
            f"anchored file does not exist or cannot be read: '{rel_path}'",
            example='git ctx note fact "..." --at existing/file.py',
        )
    digest = _sha256_text("\n".join(lines))
    return Anchor(kind="file", path=rel_path, sha256=digest)


def _literal_file_exists(raw_path: str, repo_root: Path, cwd: Path | None) -> bool:
    try:
        rel = normalize_repo_path(repo_root, raw_path, cwd=cwd)
        full = safe_repo_file(repo_root, rel)
        return full.is_file()
    except ValidationError:
        return False


def parse_and_build_anchor(spec: str, repo_root: Path, cwd: Path | None = None) -> Anchor:
    """Parse CLI anchor shorthand and compute its fingerprint against working tree.

    Checks literal file existence before glob detection so paths containing brackets
    like `app/[id]/page.tsx:1-3` are anchored as real files/spans, and mistyped
    bracketed paths fail cleanly instead of becoming dead globs (M1).
    """
    if not spec or not spec.strip():
        raise ValidationError(
            "empty --at anchor",
            example='git ctx note fact "Auth retries once" --at src/auth/client.ts:10-25',
        )
    spec = spec.strip()

    # 1. Check literal span anchor FIRST (supports paths with `[id]` etc.).
    m = _SPAN_RE.match(spec)
    if m:
        raw_path, start, end = m.group(1), int(m.group(2)), int(m.group(3))
        if _literal_file_exists(raw_path, repo_root, cwd):
            return _build_span_anchor(raw_path, start, end, spec, repo_root, cwd)
        if "*" not in raw_path and "?" not in raw_path:
            return _build_span_anchor(raw_path, start, end, spec, repo_root, cwd)

    # 2. Check literal file anchor BEFORE glob detection (supports `app/[id]/page.tsx`).
    if _literal_file_exists(spec, repo_root, cwd):
        return build_file_anchor(spec, repo_root, cwd)

    # 3. Glob anchor only when wildcards (`*` or `?`) are present; paths with only `[` fall through to missing-file error (M1).
    if "*" in spec or "?" in spec:
        return Anchor(kind="glob", path=normalize_glob(spec, repo_root=repo_root, cwd=cwd))

    # 4. Standard whole-file anchor (emits clear file-missing / traversal error).
    return build_file_anchor(spec, repo_root, cwd)


def find_span_in_lines(lines: list[str], span: Span, head_hashes: list[str] | None = None) -> int | None:
    """Return 1-indexed start line if span bytes appear (with expected occurrences) in lines, else None."""
    if len(lines) < span.lines or span.lines > 500:
        return None
    max_start = len(lines) - span.lines
    hint_idx = span.start_hint - 1

    # Single-occurrence fast path: check original position first.
    if span.occurrences <= 1 and 0 <= hint_idx <= max_start:
        if _sha256_text("\n".join(lines[hint_idx : hint_idx + span.lines])) == span.sha256:
            return hint_idx + 1

    # Scan candidate windows; if head is missing on a large file, cap work to avoid DoS (M-9).
    if not span.head and max_start > 5000:
        return None

    matches: list[int] = []
    for idx in range(max_start + 1):
        if span.occurrences <= 1 and idx == hint_idx:
            continue
        if span.head:
            if head_hashes is not None:
                if head_hashes[idx] != span.head:
                    continue
            elif _line_head_hash(lines[idx]) != span.head:
                continue
        if _sha256_text("\n".join(lines[idx : idx + span.lines])) == span.sha256:
            matches.append(idx + 1)
            if span.occurrences <= 1:
                return idx + 1
    if len(matches) < span.occurrences:
        return None
    # Prefer the match closest to start_hint.
    return min(matches, key=lambda ln: abs(ln - span.start_hint))


def find_span_in_file(rel_path: str, span: Span, cache: FileCache) -> int | None:
    """Return 1-indexed start line if span bytes appear anywhere in file, else None."""
    lines = cache.get_lines(rel_path)
    if lines is None or len(lines) < span.lines:
        return None
    head_hashes = cache.get_head_hashes(rel_path) if span.head else None
    return find_span_in_lines(lines, span, head_hashes=head_hashes)


def find_moved_span_in_repo(
    repo_root: Path,
    span: Span,
    cache: FileCache,
    skip_path: str | None = None,
    max_files: int = 2000,
) -> tuple[str, int] | None:
    """Bounded scan of repo files to locate a moved span when its original file is missing."""
    for rel in list_repo_files(repo_root, limit=max_files):
        if rel == skip_path:
            continue
        start = find_span_in_file(rel, span, cache)
        if start is not None:
            return rel, start
    return None


def anchor_matches_path(anchor: Anchor, target_path: str, cache: FileCache) -> tuple[bool, int | None]:
    """Check if an anchor applies to target_path.

    Returns (matches, moved_start_line_or_None).
    """
    if anchor.kind == "glob":
        return glob_matches(anchor.path, target_path), None
    if anchor.path == target_path:
        return True, None
    if anchor.kind == "span" and anchor.span is not None:
        if cache.get_lines(anchor.path) is None:
            found_line = find_span_in_file(target_path, anchor.span, cache)
            if found_line is not None:
                return True, found_line
    return False, None


def evaluate_note(
    note: Note,
    visibility: str,
    cache: FileCache,
    target_paths: list[str] | None = None,
) -> EvaluatedNote:
    """Evaluate a note's validity against the current working tree using kind-aware staleness."""
    if note.status == "retired":
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="retired",
            reason=note.retired_reason or "retired",
        )

    matched_paths: list[str] = []
    moved_targets: list[tuple[int, str, str, int]] = []  # (anchor_idx, old_path, new_path, start_line)

    if target_paths is not None:
        for tpath in target_paths:
            for aidx, anchor in enumerate(note.anchors):
                matched, moved_line = anchor_matches_path(anchor, tpath, cache)
                if matched:
                    if tpath not in matched_paths:
                        matched_paths.append(tpath)
                    if moved_line is not None:
                        moved_targets.append((aidx, anchor.path, tpath, moved_line))
        if not matched_paths:
            return EvaluatedNote(
                note=note,
                visibility=visibility,
                validity="current",
                matched_paths=[],
            )

    if note.kind == "next":
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="current",
            matched_paths=matched_paths,
        )

    content_anchors = [(idx, a) for idx, a in enumerate(note.anchors) if a.kind in ("span", "file")]
    if not content_anchors:
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="current",
            matched_paths=matched_paths,
        )

    changed_paths: list[str] = []
    missing_paths: list[str] = []
    too_large_paths: list[str] = []
    resolved_lines: dict[int, int] = {}
    unchanged_count = 0

    for idx, anchor in content_anchors:
        if anchor.kind == "span" and anchor.span is not None:
            if cache.get_lines(anchor.path) is None:
                if cache.get_error(anchor.path) == "too_large":
                    too_large_paths.append(anchor.path)
                else:
                    missing_paths.append(anchor.path)
            else:
                found_start = find_span_in_file(anchor.path, anchor.span, cache)
                if found_start is not None:
                    unchanged_count += 1
                    resolved_lines[idx] = found_start
                else:
                    changed_paths.append(anchor.path)
        elif anchor.kind == "file":
            current_hash = cache.get_file_hash(anchor.path)
            if current_hash is None:
                if cache.get_error(anchor.path) == "too_large":
                    too_large_paths.append(anchor.path)
                else:
                    missing_paths.append(anchor.path)
            elif current_hash == anchor.sha256:
                unchanged_count += 1
            else:
                changed_paths.append(anchor.path)

    if moved_targets:
        aidx, old_p, new_p, start_line = moved_targets[0]
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="moved",
            reason=f"moved from {old_p}",
            moved_to=new_p,
            moved_start_line=start_line,
            moved_anchor_index=aidx,
            matched_paths=matched_paths,
            resolved_lines=resolved_lines,
        )

    if changed_paths:
        paths_str = ", ".join(dict.fromkeys(changed_paths))
        if note.kind in ("fact", "howto"):
            return EvaluatedNote(
                note=note,
                visibility=visibility,
                validity="needs_check",
                reason=f"code changed in {paths_str}",
                matched_paths=matched_paths,
                resolved_lines=resolved_lines,
            )
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="code_changed",
            reason=f"code changed since ({paths_str})",
            matched_paths=matched_paths,
            resolved_lines=resolved_lines,
        )

    if too_large_paths:
        paths_str = ", ".join(dict.fromkeys(too_large_paths))
        validity = "needs_check" if note.kind in ("fact", "howto") else "code_changed"
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity=validity,
            reason=f"anchored file exceeds 2 MB limit: {paths_str}",
            matched_paths=matched_paths,
            resolved_lines=resolved_lines,
        )

    if missing_paths and unchanged_count == 0:
        paths_str = ", ".join(dict.fromkeys(missing_paths))
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity="gone",
            reason=f"anchored path missing: {paths_str}",
            matched_paths=matched_paths,
            resolved_lines=resolved_lines,
        )

    if missing_paths:
        paths_str = ", ".join(dict.fromkeys(missing_paths))
        validity = "needs_check" if note.kind in ("fact", "howto") else "code_changed"
        return EvaluatedNote(
            note=note,
            visibility=visibility,
            validity=validity,
            reason=f"anchored path missing: {paths_str}",
            matched_paths=matched_paths,
            resolved_lines=resolved_lines,
        )

    return EvaluatedNote(
        note=note,
        visibility=visibility,
        validity="current",
        matched_paths=matched_paths,
        resolved_lines=resolved_lines,
    )
