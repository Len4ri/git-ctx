"""Git repository discovery, diff/rename queries, and safe repo-relative path handling."""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .model import CtxError, RepoError, ValidationError, ensure_valid_utf8, validate_glob_syntax


@dataclass(frozen=True)
class RepoInfo:
    root: Path
    git_dir: Path
    common_dir: Path
    branch: str | None
    head: str | None

    @property
    def private_ctx_dir(self) -> Path:
        return self.common_dir / "ctx"

    @property
    def private_notes_dir(self) -> Path:
        return self.private_ctx_dir / "notes"

    @property
    def sessions_dir(self) -> Path:
        return self.private_ctx_dir / "sessions"

    @property
    def shared_ctx_dir(self) -> Path:
        return self.root / ".ctx"

    @property
    def shared_notes_dir(self) -> Path:
        return self.shared_ctx_dir / "notes"

    @property
    def cache_dir(self) -> Path:
        return self.private_ctx_dir / "cache"

    @property
    def cache_file(self) -> Path:
        # Per-worktree cache stored INSIDE <common-dir>/ctx/cache/ so Codex workspace-write
        # writable_roots covers it while linked worktrees still stay isolated.
        wt_hash = hashlib.sha256(str(self.git_dir).encode("utf-8")).hexdigest()[:12]
        return self.cache_dir / f"{wt_hash}.json"


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _run_git_bytes(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _fast_discover_standard_repo(start: Path) -> RepoInfo | None:
    """Fast-path discovery for standard repos (avoids spawning git subprocesses on hot hook paths)."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return None
    if os.environ.get("GIT_TEST_ASSUME_DIFFERENT_OWNER") == "1":
        return None
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    cur = start
    while True:
        dot_git = cur / ".git"
        if dot_git.is_dir():
            if euid is not None:
                try:
                    if dot_git.stat().st_uid != euid or cur.stat().st_uid != euid:
                        return None
                except OSError:
                    return None
            head_file = dot_git / "HEAD"
            if not head_file.is_file():
                return None
            try:
                head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            branch: str | None = None
            head: str | None = None
            if head_text.startswith("ref: "):
                ref = head_text[5:].strip()
                if ref == "refs/heads/.invalid":
                    return None
                if ref.startswith("refs/heads/"):
                    branch = ref[len("refs/heads/") :]
                ref_file = dot_git / ref
                if ref_file.is_file():
                    head = ref_file.read_text(encoding="utf-8", errors="replace").strip()[:12] or None
                else:
                    packed = dot_git / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                            if not line.startswith("#") and line.endswith(f" {ref}"):
                                head = line.split()[0][:12]
                                break
            elif len(head_text) >= 12:
                head = head_text[:12]
            return RepoInfo(root=cur, git_dir=dot_git, common_dir=dot_git, branch=branch, head=head)
        if dot_git.exists():
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent


def discover_repo(cwd: Path | None = None) -> RepoInfo:
    """Discover Git root, git-dir, common-dir, current branch, and HEAD."""
    start = (cwd or Path.cwd()).resolve()
    fast = _fast_discover_standard_repo(start)
    if fast is not None:
        return fast

    proc = _run_git(["rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"], start)
    if proc.returncode != 0:
        raise RepoError("not inside a Git repository")
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 3:
        raise RepoError("could not resolve Git repository directories")

    root = Path(lines[0]).resolve()
    git_dir = Path(lines[1])
    if not git_dir.is_absolute():
        git_dir = (start / git_dir).resolve()
    else:
        git_dir = git_dir.resolve()

    common_dir = Path(lines[2])
    if not common_dir.is_absolute():
        common_dir = (start / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()

    branch: str | None = None
    sym = _run_git(["symbolic-ref", "--short", "HEAD"], root)
    if sym.returncode == 0 and sym.stdout.strip():
        branch = sym.stdout.strip()

    head: str | None = None
    rev = _run_git(["rev-parse", "--short=12", "HEAD"], root)
    if rev.returncode == 0 and rev.stdout.strip():
        head = rev.stdout.strip()

    return RepoInfo(
        root=root,
        git_dir=git_dir,
        common_dir=common_dir,
        branch=branch,
        head=head,
    )


def is_working_tree_dirty(repo_root: Path) -> bool:
    proc = _run_git_bytes(["status", "--porcelain", "-z"], repo_root)
    return proc.returncode == 0 and bool(proc.stdout)


def list_repo_files(repo_root: Path, limit: int | None = 2000) -> tuple[list[str], bool]:
    """Return (paths, truncated) of UTF-8 tracked + untracked repo-relative paths."""
    proc = _run_git_bytes(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], repo_root)
    if proc.returncode != 0:
        return [], False
    out: list[str] = []
    truncated = False
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        try:
            rel = raw_rel.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if limit is not None and len(out) >= limit:
            truncated = True
            break
        out.append(rel)
    return out, truncated


def list_diff_paths(repo_root: Path, base: str | None = None) -> list[str]:
    """Return changed + untracked repo-relative paths against merge-base(base, HEAD) or HEAD."""
    seen: set[str] = set()
    out: list[str] = []

    def _add_z(raw: bytes) -> None:
        for item in raw.split(b"\x00"):
            if not item:
                continue
            try:
                rel = item.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if rel not in seen:
                seen.add(rel)
                out.append(rel)

    if base:
        if base.startswith("-"):
            raise ValidationError(
                f"invalid git diff base '{base}' (cannot start with '-')",
                example="git ctx context --diff main",
            )
        # Prefer merge-base(base, HEAD) so upstream commits on `base` aren't mixed into branch diffs (Opus M4).
        mb = _run_git(["merge-base", base, "HEAD"], repo_root)
        diff_target = mb.stdout.strip() if (mb.returncode == 0 and mb.stdout.strip()) else base
        p1 = _run_git_bytes(["diff", "-z", "--name-only", diff_target, "--"], repo_root)
        if p1.returncode != 0:
            raise CtxError(f"invalid git diff base '{base}': {p1.stderr.decode('utf-8', errors='replace').strip()}")
        _add_z(p1.stdout)
    else:
        p1 = _run_git_bytes(["diff", "-z", "--name-only", "HEAD", "--"], repo_root)
        if p1.returncode == 0:
            _add_z(p1.stdout)
        else:
            _add_z(_run_git_bytes(["diff", "-z", "--name-only", "--"], repo_root).stdout)
            _add_z(_run_git_bytes(["diff", "-z", "--name-only", "--cached", "--"], repo_root).stdout)

    p_untracked = _run_git_bytes(["ls-files", "-z", "--others", "--exclude-standard"], repo_root)
    if p_untracked.returncode == 0:
        _add_z(p_untracked.stdout)
    return out


def find_git_renames_since(repo_root: Path, commit: str) -> dict[str, str]:
    """Return {old_path: new_path} for files renamed between `commit` and current working tree/index."""
    if not commit or not commit.strip():
        return {}
    # Validate commit looks like a hex SHA (avoid option injection).
    clean_commit = commit.strip()
    if any(c not in "0123456789abcdefABCDEF" for c in clean_commit):
        return {}
    proc = _run_git_bytes(["diff", "-z", "-M", "--name-status", "--diff-filter=R", clean_commit], repo_root)
    if proc.returncode != 0:
        return {}
    parts = [p for p in proc.stdout.split(b"\x00") if p]
    renames: dict[str, str] = {}
    i = 0
    while i + 2 < len(parts):
        status = parts[i].decode("utf-8", errors="replace")
        if status.startswith("R"):
            try:
                old_p = parts[i + 1].decode("utf-8")
                new_p = parts[i + 2].decode("utf-8")
                renames[old_p] = new_p
            except UnicodeDecodeError:
                pass
            i += 3
        else:
            i += 1
    return renames


def git_show_file_bytes(repo_root: Path, commit: str, rel_path: str) -> bytes | None:
    """Read raw file bytes at `commit:rel_path`, or None if unavailable."""
    if not commit or any(c not in "0123456789abcdefABCDEF" for c in commit):
        return None
    proc = _run_git_bytes(["show", f"{commit}:{rel_path}"], repo_root)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _resolve_preserving_nonexistent(path: Path) -> Path:
    """Resolve existing symlinks along a path even when leaf components do not exist yet."""
    norm = Path(os.path.normpath(str(path)))
    try:
        if norm.exists() or norm.is_symlink():
            return norm.resolve()
        missing_parts: list[str] = []
        cur = norm
        while not cur.exists() and not cur.is_symlink():
            if cur.parent == cur:
                break
            missing_parts.append(cur.name)
            cur = cur.parent
        resolved_base = cur.resolve()
        for part in reversed(missing_parts):
            resolved_base = resolved_base / part
        return Path(os.path.normpath(str(resolved_base)))
    except (OSError, ValueError) as exc:
        raise ValidationError(f"invalid path: {path!s} ({exc})") from exc


def normalize_repo_path(repo_root: Path, raw_path: str, cwd: Path | None = None) -> str:
    """Convert a user or tool path into a safe POSIX repo-relative path."""
    if not raw_path or "\x00" in raw_path:
        raise ValidationError(f"invalid path: {raw_path!r}")
    ensure_valid_utf8(raw_path, "path", as_validation=True)

    cleaned = raw_path.replace("\\", "/").strip()
    root_resolved = repo_root.resolve()

    candidate = Path(cleaned)
    if candidate.is_absolute():
        full = candidate
    else:
        base = (cwd or repo_root).resolve()
        try:
            base.relative_to(root_resolved)
            full = base / candidate
        except ValueError:
            full = root_resolved / candidate

    resolved = _resolve_preserving_nonexistent(full)
    try:
        rel = resolved.relative_to(root_resolved)
    except ValueError:
        raise ValidationError(
            f"path '{raw_path}' escapes repository root",
            example="git ctx context src/auth/client.ts",
        )

    posix = rel.as_posix()
    if posix in ("", "."):
        raise ValidationError(f"path '{raw_path}' refers to repository root, not a file")
    if posix == ".git" or posix.startswith(".git/"):
        raise ValidationError(f"cannot anchor inside .git directory: '{raw_path}'")
    return posix


def safe_repo_file(repo_root: Path, rel_path: str) -> Path:
    """Resolve a stored repo-relative path safely, blocking traversal, symlinks outside repo, and .git/."""
    if not rel_path or "\x00" in rel_path or rel_path.startswith("/"):
        raise ValidationError(f"unsafe stored path: {rel_path!r}")
    parts = rel_path.replace("\\", "/").split("/")
    if any(p in ("..", "") for p in parts):
        raise ValidationError(f"unsafe stored path: {rel_path!r}")

    root_resolved = repo_root.resolve()
    full = root_resolved.joinpath(*parts)
    resolved = _resolve_preserving_nonexistent(full)
    try:
        rel = resolved.relative_to(root_resolved)
    except ValueError:
        raise ValidationError(f"stored path escapes repository root: {rel_path!r}")
    posix = rel.as_posix()
    if posix == ".git" or posix.startswith(".git/"):
        raise ValidationError(f"stored path targets .git directory: {rel_path!r}")
    return full


def assert_safe_shared_dir(repo: RepoInfo, for_write: bool = False) -> None:
    """Ensure .ctx and .ctx/notes are not symlinks and stay inside repo.root."""
    root_resolved = repo.root.resolve()
    for d in (repo.shared_ctx_dir, repo.shared_notes_dir):
        if d.is_symlink():
            raise CtxError(f"refusing to use symlinked shared directory: {d}")
        if d.exists():
            if not d.is_dir():
                raise CtxError(f"shared path is not a directory: {d}")
            try:
                d.resolve().relative_to(root_resolved)
            except ValueError as exc:
                raise CtxError(f"shared directory escapes repository root: {d}") from exc
    if for_write:
        resolved = _resolve_preserving_nonexistent(repo.shared_notes_dir)
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise CtxError(f"shared notes directory escapes repository root: {repo.shared_notes_dir}") from exc


def assert_safe_private_dir(repo: RepoInfo, for_write: bool = False) -> None:
    """Ensure <git-common-dir>/ctx and its subdirs are not symlinks and stay inside common_dir."""
    common_resolved = repo.common_dir.resolve()
    for d in (repo.private_ctx_dir, repo.private_notes_dir, repo.sessions_dir, repo.cache_dir):
        if d.is_symlink():
            raise CtxError(f"refusing to use symlinked private directory: {d}")
        if d.exists():
            if not d.is_dir():
                raise CtxError(f"private path is not a directory: {d}")
            try:
                d.resolve().relative_to(common_resolved)
            except ValueError as exc:
                raise CtxError(f"private directory escapes git common dir: {d}") from exc
    if for_write:
        for target in (repo.private_notes_dir, repo.sessions_dir, repo.cache_dir):
            resolved = _resolve_preserving_nonexistent(target)
            try:
                resolved.relative_to(common_resolved)
            except ValueError as exc:
                raise CtxError(f"private directory escapes git common dir: {target}") from exc


def _escape_literal_brackets(seg: str) -> str:
    return seg.replace("[", r"\[")


def _clean_glob_segments(pattern: str) -> str:
    """Collapse redundant slashes (`//`) and `/./` segments inside a glob."""
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    return "/".join(parts)


def _escape_existing_bracket_dirs(pattern: str, repo_root: Path) -> str:
    """Escape `[` in non-wildcard directory prefixes that exist literally on disk (e.g. `app/[id]/**`)."""
    segs = pattern.split("/")
    out: list[str] = []
    cur = repo_root
    still_literal = True
    for idx, seg in enumerate(segs):
        is_last = idx == len(segs) - 1
        if still_literal and "*" not in seg and "?" not in seg:
            unescaped = seg.replace(r"\[", "[")
            cand = cur / unescaped
            if not is_last and cand.is_dir():
                out.append(_escape_literal_brackets(unescaped))
                cur = cand
                continue
            still_literal = False
        else:
            still_literal = False
        out.append(seg)
    return "/".join(out)


def _normalize_glob_slashes(raw: str) -> str:
    """Convert path-separator backslashes to `/` while preserving glob escapes like `\\[`, `\\]`, `\\*`, `\\?`."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ("[", "]", "*", "?", "\\"):
                out.append("\\" + nxt)
            else:
                out.append("/" + nxt)
            i += 2
        else:
            out.append(raw[i])
            i += 1
    return "".join(out)


def normalize_glob(raw_glob: str, repo_root: Path | None = None, cwd: Path | None = None) -> str:
    """Validate and normalize a display-only glob pattern.

    - Supports `./` and `../` relative to `cwd` (resolving sibling paths like `../tests/**/*.py`).
    - When run from a subdirectory without `./` or `../`, checks cwd-relative first if it matches
      existing repo files, otherwise keeps repo-relative so `src/auth/**` works from `tests/`.
    - Escapes literal bracketed directories (e.g. `app/[id]/**`, `app/[user-id]/*.tsx`) that exist on disk.
    """
    cleaned = _normalize_glob_slashes(raw_glob.strip())
    if not cleaned or "\x00" in cleaned:
        raise ValidationError(f"invalid glob pattern: {raw_glob!r}")
    ensure_valid_utf8(cleaned, "glob pattern", as_validation=True)
    if cleaned.startswith("/"):
        raise ValidationError(
            f"glob pattern must be repo-relative: '{raw_glob}'",
            example='git ctx note howto "Run integration tests with -k auth" --at "src/auth/**"',
        )

    explicit_rel = cleaned.startswith("./") or cleaned.startswith("../")
    rel_cwd = ""
    if repo_root is not None and cwd is not None:
        try:
            rc = cwd.resolve().relative_to(repo_root.resolve()).as_posix()
            rel_cwd = "" if rc == "." else rc
        except ValueError:
            rel_cwd = ""

    if explicit_rel:
        base_parts = rel_cwd.split("/") if rel_cwd else []
        merged = list(base_parts)
        for part in cleaned.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not merged:
                    raise ValidationError(
                        f"glob pattern escapes repository root: '{raw_glob}'",
                        example='git ctx note howto "Run tests" --at "tests/**/*.py"',
                    )
                merged.pop()
            else:
                merged.append(part)
        cleaned = "/".join(merged)
    else:
        if ".." in cleaned.split("/"):
            raise ValidationError(
                f"glob pattern must not contain '..' mid-path: '{raw_glob}'",
                example='git ctx note howto "Run tests" --at "src/auth/**"',
            )
        cleaned = _clean_glob_segments(cleaned)
        if repo_root is not None and rel_cwd and not cleaned.startswith("**/"):
            escaped_cwd = "/".join(_escape_literal_brackets(p) for p in rel_cwd.split("/"))
            cwd_candidate = f"{escaped_cwd}/{cleaned}"
            repo_candidate = _escape_existing_bracket_dirs(cleaned, repo_root)
            cwd_candidate = _escape_existing_bracket_dirs(cwd_candidate, repo_root)
            from .anchor import glob_matches

            repo_files, _ = list_repo_files(repo_root, limit=None)
            cwd_has_match = any(glob_matches(cwd_candidate, f) for f in repo_files)
            repo_has_match = any(glob_matches(repo_candidate, f) for f in repo_files)
            if cwd_has_match:
                cleaned = cwd_candidate
            elif repo_has_match:
                cleaned = repo_candidate
            else:
                cleaned = cwd_candidate if "/" not in cleaned else repo_candidate

    if not cleaned:
        raise ValidationError(f"invalid glob pattern: {raw_glob!r}")

    if repo_root is not None:
        cleaned = _escape_existing_bracket_dirs(cleaned, repo_root)

    err = validate_glob_syntax(cleaned)
    if err:
        raise ValidationError(
            err,
            example='git ctx note howto "Run auth tests" --at "src/auth/**"',
        )
    return cleaned
