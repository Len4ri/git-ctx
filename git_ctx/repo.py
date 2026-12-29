"""Git repository discovery and safe repo-relative path handling."""

from __future__ import annotations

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
    def cache_file(self) -> Path:
        # Per-worktree cache file so linked worktrees on different branches never thrash.
        return self.git_dir / "ctx-notes-cache.json"


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _fast_discover_standard_repo(start: Path) -> RepoInfo | None:
    """Fast-path discovery for standard repos (avoids spawning git subprocesses on hot hook paths).

    Falls back to `git rev-parse` for linked worktrees (.git files), submodules, or unusual layouts.
    """
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return None
    cur = start
    while True:
        dot_git = cur / ".git"
        if dot_git.is_dir():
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
                # Reftable repos store `ref: refs/heads/.invalid` in HEAD -> fall back to git rev-parse (L3).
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
    proc = _run_git(["status", "--porcelain"], repo_root)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def list_repo_files(repo_root: Path, limit: int = 2000) -> list[str]:
    """Return bounded list of UTF-8 tracked + untracked repo-relative paths (skips non-UTF-8 safely)."""
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        try:
            rel = raw_rel.decode("utf-8")
        except UnicodeDecodeError:
            continue
        out.append(rel)
        if len(out) >= limit:
            break
    return out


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
    """Convert a user or tool path into a safe POSIX repo-relative path.

    Handles symlinked workspace roots (e.g. macOS /tmp -> /private/tmp or symlinked
    project dirs) while rejecting path traversal and symlinks escaping repo_root.
    """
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
    """Resolve a stored repo-relative path safely, preventing traversal or symlink escape."""
    if not rel_path or "\x00" in rel_path or rel_path.startswith("/"):
        raise ValidationError(f"unsafe stored path: {rel_path!r}")
    parts = rel_path.replace("\\", "/").split("/")
    if any(p in ("..", "") for p in parts):
        raise ValidationError(f"unsafe stored path: {rel_path!r}")

    root_resolved = repo_root.resolve()
    full = root_resolved.joinpath(*parts)
    resolved = _resolve_preserving_nonexistent(full)
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise ValidationError(f"stored path escapes repository root: {rel_path!r}")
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
        # Also verify resolved target path before mkdir.
        resolved = _resolve_preserving_nonexistent(repo.shared_notes_dir)
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise CtxError(f"shared notes directory escapes repository root: {repo.shared_notes_dir}") from exc


def normalize_glob(raw_glob: str, repo_root: Path | None = None, cwd: Path | None = None) -> str:
    """Validate and normalize a display-only glob pattern, honoring subdirectory cwd and stripping `./`."""
    cleaned = raw_glob.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or "\x00" in cleaned:
        raise ValidationError(f"invalid glob pattern: {raw_glob!r}")
    ensure_valid_utf8(cleaned, "glob pattern", as_validation=True)
    if cleaned.startswith("/") or ".." in cleaned.split("/"):
        raise ValidationError(
            f"glob pattern must be repo-relative without '..': '{raw_glob}'",
            example='git ctx note howto "Run integration tests with -k auth" --at "src/auth/**"',
        )
    if repo_root is not None and cwd is not None and not cleaned.startswith("**/"):
        try:
            rel_cwd = cwd.resolve().relative_to(repo_root.resolve()).as_posix()
            if rel_cwd and rel_cwd != ".":
                prefix = rel_cwd + "/"
                if not cleaned.startswith(prefix):
                    cleaned = prefix + cleaned
        except ValueError:
            pass
    err = validate_glob_syntax(cleaned)
    if err:
        raise ValidationError(
            err,
            example='git ctx note howto "Run auth tests" --at "src/auth/**"',
        )
    return cleaned
