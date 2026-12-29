"""Surgical, idempotent Claude Code (project + --user) and Codex hook installation, uninstallation, and diagnostics."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .anchor import FileCache
from .model import CtxError, ValidationError
from .render import sanitize_text
from .repo import RepoInfo
from .select import select_for_brief
from .store import atomic_write_bytes, atomic_write_json, load_all_notes

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

_HOOK_MARKER_RE = re.compile(r"(?:git-ctx|git_ctx)['\"]?\s+hook\s+(claude|codex)\b")
_CODEX_TOML_BEGIN = "# --- git-ctx:begin ---"
_CODEX_TOML_END = "# --- git-ctx:end ---"
_HOOK_TIMEOUT_SECONDS = 10


def resolve_git_ctx_command() -> str:
    """Return a stable command prefix honoring explicit sys.argv[0] while preserving symlinks (Neon M4)."""
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and Path(argv0).name == "git-ctx":
        p0 = Path(argv0).absolute()
        if p0.is_file() and os.access(p0, os.X_OK):
            return shlex.quote(str(p0))

    on_path = shutil.which("git-ctx")
    if on_path and os.access(on_path, os.X_OK):
        return shlex.quote(str(Path(on_path).absolute()))

    pkg_root = Path(__file__).resolve().parent.parent
    local_bin = pkg_root / "bin" / "git-ctx"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return shlex.quote(str(local_bin))

    return f"{shlex.quote(sys.executable)} -m git_ctx"


def _is_git_ctx_hook_cmd(hook_obj: Any, client: str) -> bool:
    if not isinstance(hook_obj, dict):
        return False
    cmd = hook_obj.get("command")
    if not isinstance(cmd, str):
        return False
    m = _HOOK_MARKER_RE.search(cmd)
    return bool(m and m.group(1) == client)


def _strip_git_ctx_hooks_from_list(entries: list[Any], client: str) -> list[Any]:
    cleaned: list[Any] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            cleaned.append(entry)
            continue
        kept_cmds = [h for h in entry["hooks"] if not _is_git_ctx_hook_cmd(h, client)]
        if kept_cmds:
            new_entry = dict(entry)
            new_entry["hooks"] = kept_cmds
            cleaned.append(new_entry)
    return cleaned


def _desired_claude_hooks(cmd_prefix: str, *, user_level: bool = False) -> dict[str, list[dict[str, Any]]]:
    suffix = " --user" if user_level else ""
    hook_cmd = {"type": "command", "command": f"{cmd_prefix} hook claude{suffix}", "timeout": _HOOK_TIMEOUT_SECONDS}
    return {
        "SessionStart": [{"hooks": [dict(hook_cmd)]}],
        "PreToolUse": [
            {
                "matcher": "Edit|Write|MultiEdit|NotebookEdit",
                "hooks": [dict(hook_cmd)],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "Read|Edit|Write|MultiEdit|NotebookEdit|Bash",
                "hooks": [dict(hook_cmd)],
            }
        ],
        "PostToolUseFailure": [
            {
                "matcher": "Bash",
                "hooks": [dict(hook_cmd)],
            }
        ],
        "Stop": [{"hooks": [dict(hook_cmd)]}],
    }


def _desired_codex_hooks(cmd_prefix: str) -> dict[str, list[dict[str, Any]]]:
    hook_cmd = {"type": "command", "command": f"{cmd_prefix} hook codex", "timeout": _HOOK_TIMEOUT_SECONDS}
    return {
        "SessionStart": [{"hooks": [dict(hook_cmd)]}],
        "PostToolUse": [{"hooks": [dict(hook_cmd)]}],
        "Stop": [{"hooks": [dict(hook_cmd)]}],
    }


def _merge_hooks_config(
    existing: dict[str, Any],
    desired: dict[str, list[dict[str, Any]]],
    client: str,
) -> dict[str, Any]:
    merged = json.loads(json.dumps(existing))
    hooks_obj = merged.get("hooks")
    if hooks_obj is None:
        hooks_obj = {}
    elif not isinstance(hooks_obj, dict):
        raise CtxError("existing settings file has non-object 'hooks' field")

    for event_name, new_entries in desired.items():
        current_list = hooks_obj.get(event_name)
        if current_list is None:
            filtered: list[Any] = []
        elif isinstance(current_list, list):
            filtered = _strip_git_ctx_hooks_from_list(current_list, client)
        else:
            raise CtxError(f"existing hooks.{event_name} is not a list")
        filtered.extend(new_entries)
        hooks_obj[event_name] = filtered

    merged["hooks"] = hooks_obj
    return merged


def _remove_hooks_config(existing: dict[str, Any], client: str) -> dict[str, Any]:
    updated = json.loads(json.dumps(existing))
    hooks_obj = updated.get("hooks")
    if not isinstance(hooks_obj, dict):
        return updated

    empty_events: list[str] = []
    for event_name, entries in hooks_obj.items():
        if not isinstance(entries, list):
            continue
        kept = _strip_git_ctx_hooks_from_list(entries, client)
        if kept:
            hooks_obj[event_name] = kept
        else:
            empty_events.append(event_name)

    for ev in empty_events:
        hooks_obj.pop(ev, None)
    if not hooks_obj:
        updated.pop("hooks", None)
    return updated


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise CtxError(f"could not parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CtxError(f"{path} must contain a JSON object")
    return data


def _toml_string(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_toml_strict(text: str, label: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    if tomllib is None:  # pragma: no cover
        return {}
    try:
        return tomllib.loads(text)
    except Exception as exc:
        raise CtxError(f"invalid TOML in {label}: {exc}") from exc


def _read_global_codex_writable_roots() -> list[str]:
    if tomllib is None:
        return []
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    global_toml = codex_home / "config.toml"
    if not global_toml.is_file():
        return []
    try:
        data = tomllib.loads(global_toml.read_text(encoding="utf-8"))
    except Exception:
        return []
    sw = data.get("sandbox_workspace_write")
    if isinstance(sw, dict) and isinstance(sw.get("writable_roots"), list):
        return [r for r in sw["writable_roots"] if isinstance(r, str)]
    return []


def _update_codex_config_toml(existing_text: str, ctx_dir: Path) -> str:
    _parse_toml_strict(existing_text, ".codex/config.toml")

    block_re = re.compile(
        rf"\n*{re.escape(_CODEX_TOML_BEGIN)}.*?{re.escape(_CODEX_TOML_END)}\n*",
        re.DOTALL,
    )
    cleaned = block_re.sub("\n", existing_text).strip("\n")
    cleaned_parsed = _parse_toml_strict(cleaned, ".codex/config.toml")

    ctx_str = str(ctx_dir)
    global_roots = _read_global_codex_writable_roots()
    desired_roots: list[str] = []
    for r in [*global_roots, ctx_str]:
        if r not in desired_roots:
            desired_roots.append(r)

    if "sandbox_workspace_write" in cleaned_parsed:
        sw = cleaned_parsed["sandbox_workspace_write"]
        existing_roots = sw.get("writable_roots", []) if isinstance(sw, dict) else []
        if isinstance(existing_roots, list) and ctx_str in existing_roots:
            return (cleaned + "\n") if cleaned else ""
        raise CtxError(
            "existing [sandbox_workspace_write] section found in .codex/config.toml; "
            f"please add {_toml_string(ctx_str)} to its `writable_roots` list manually so git-ctx does not corrupt your TOML"
        )

    roots_lit = ", ".join(_toml_string(r) for r in desired_roots)
    block = (
        f"{_CODEX_TOML_BEGIN}\n"
        f"[sandbox_workspace_write]\n"
        f"writable_roots = [{roots_lit}]\n"
        f"{_CODEX_TOML_END}\n"
    )
    candidate = f"{cleaned}\n\n{block}" if cleaned else block
    parsed_out = _parse_toml_strict(candidate, "generated .codex/config.toml")
    if tomllib is not None:
        out_roots = parsed_out.get("sandbox_workspace_write", {}).get("writable_roots", [])
        if ctx_str not in out_roots:
            raise CtxError("internal error: generated .codex/config.toml did not contain expected writable_roots")
    return candidate


def _remove_codex_config_toml(existing_text: str) -> str:
    block_re = re.compile(
        rf"\n*{re.escape(_CODEX_TOML_BEGIN)}.*?{re.escape(_CODEX_TOML_END)}\n*",
        re.DOTALL,
    )
    updated = block_re.sub("\n", existing_text).strip("\n")
    if updated:
        _parse_toml_strict(updated + "\n", "updated .codex/config.toml")
        return updated + "\n"
    return ""


def _user_claude_settings_path() -> Path:
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    return claude_dir / "settings.json"


def _assert_safe_project_config_path(repo: RepoInfo, target: Path) -> None:
    """Ensure a project-level hook config path (and its parent dir) never symlinks outside repo.root (M2)."""
    root_resolved = repo.root.resolve()
    for p in (target.parent, target):
        if p.exists() or p.is_symlink():
            try:
                p.resolve().relative_to(root_resolved)
            except ValueError as exc:
                raise CtxError(
                    f"refusing to write project hook config through symlink escaping repository root: {p}"
                ) from exc


def install_client(
    repo: RepoInfo | None,
    client: str,
    dry_run: bool = False,
    cmd_override: str | None = None,
    user_level: bool = False,
) -> list[str]:
    """Install hooks for claude (project or --user) or codex (project)."""
    if client not in ("claude", "codex"):
        raise ValidationError(
            f"unsupported client '{client}'; expected 'claude' or 'codex'",
            example="git ctx install claude",
        )
    if user_level and client != "claude":
        raise ValidationError(
            "`--user` installation is currently supported only for `claude` (Codex requires per-repo `writable_roots`)",
            example="git ctx install claude --user",
        )

    cmd_prefix = cmd_override or resolve_git_ctx_command()
    messages: list[str] = []

    if client == "claude":
        if user_level:
            target = _user_claude_settings_path()
        else:
            assert repo is not None
            target = repo.root / ".claude" / "settings.local.json"
            _assert_safe_project_config_path(repo, target)
        existing = _read_json_file(target)
        merged = _merge_hooks_config(existing, _desired_claude_hooks(cmd_prefix, user_level=user_level), "claude")
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(json.dumps(merged, indent=2, ensure_ascii=False))
        else:
            atomic_write_json(target, merged, follow_symlink=True)
            scope_lbl = "user-level (all repos & worktrees, silent when no notes)" if user_level else "project-level"
            messages.append(f"Installed {scope_lbl} Claude Code hooks into {target}")
            if not user_level:
                messages.append(
                    "Note: `.claude/settings.local.json` holds machine-local paths — add it to `.git/info/exclude` if untracked."
                )
        return messages

    assert repo is not None
    hooks_path = repo.root / ".codex" / "hooks.json"
    _assert_safe_project_config_path(repo, hooks_path)
    existing_hooks = _read_json_file(hooks_path)
    merged_hooks = _merge_hooks_config(existing_hooks, _desired_codex_hooks(cmd_prefix), "codex")

    toml_path = repo.root / ".codex" / "config.toml"
    _assert_safe_project_config_path(repo, toml_path)
    existing_toml = toml_path.read_text(encoding="utf-8") if toml_path.exists() else ""
    updated_toml = _update_codex_config_toml(existing_toml, repo.private_ctx_dir)

    if dry_run:
        messages.append(f"[dry-run] would update {hooks_path}:")
        messages.append(json.dumps(merged_hooks, indent=2, ensure_ascii=False))
        messages.append(f"[dry-run] would update {toml_path}:")
        messages.append(updated_toml.rstrip())
    else:
        repo.private_ctx_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(hooks_path, merged_hooks, follow_symlink=True)
        atomic_write_bytes(toml_path, updated_toml.encode("utf-8"), fsync=True, follow_symlink=True)
        messages.append(f"Installed Codex hooks into {hooks_path}")
        messages.append(f"Configured writable_roots for {repo.private_ctx_dir} in {toml_path}")
        messages.append(
            "Note: `.codex/config.toml` contains machine-local paths — add `.codex/` to `.git/info/exclude` "
            "so it is not committed accidentally."
        )
        messages.append(
            "Note: Codex requires trusting project hooks via `/hooks` and trusting the repo "
            "before hooks execute. Run `git ctx doctor` to verify."
        )
    return messages


def uninstall_client(
    repo: RepoInfo | None,
    client: str,
    dry_run: bool = False,
    user_level: bool = False,
) -> list[str]:
    """Remove only git-ctx entries from Claude (project or --user) or Codex config files."""
    if client not in ("claude", "codex"):
        raise ValidationError(
            f"unsupported client '{client}'; expected 'claude' or 'codex'",
            example="git ctx uninstall claude",
        )
    if user_level and client != "claude":
        raise ValidationError("`--user` uninstallation is supported only for `claude`")

    messages: list[str] = []
    if client == "claude":
        target = _user_claude_settings_path() if user_level else (repo.root / ".claude" / "settings.local.json")  # type: ignore[union-attr]
        if not user_level:
            assert repo is not None
            _assert_safe_project_config_path(repo, target)
        if not target.exists():
            return [f"Nothing to uninstall: {target} does not exist"]
        existing = _read_json_file(target)
        updated = _remove_hooks_config(existing, "claude")
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(json.dumps(updated, indent=2, ensure_ascii=False))
        else:
            if not updated and not target.is_symlink() and not user_level:
                target.unlink()
                messages.append(f"Removed empty {target}")
            else:
                atomic_write_json(target, updated, follow_symlink=True)
                messages.append(f"Removed git-ctx hooks from {target}")
        return messages

    assert repo is not None
    hooks_path = repo.root / ".codex" / "hooks.json"
    toml_path = repo.root / ".codex" / "config.toml"
    _assert_safe_project_config_path(repo, hooks_path)
    _assert_safe_project_config_path(repo, toml_path)
    if hooks_path.exists():
        existing_hooks = _read_json_file(hooks_path)
        updated_hooks = _remove_hooks_config(existing_hooks, "codex")
        if dry_run:
            messages.append(f"[dry-run] would update {hooks_path}:")
            messages.append(json.dumps(updated_hooks, indent=2, ensure_ascii=False))
        else:
            if not updated_hooks and not hooks_path.is_symlink():
                hooks_path.unlink()
                messages.append(f"Removed empty {hooks_path}")
            else:
                atomic_write_json(hooks_path, updated_hooks, follow_symlink=True)
                messages.append(f"Removed git-ctx hooks from {hooks_path}")
    else:
        messages.append(f"No Codex hooks file at {hooks_path}")

    if toml_path.exists():
        existing_toml = toml_path.read_text(encoding="utf-8")
        updated_toml = _remove_codex_config_toml(existing_toml)
        if dry_run:
            messages.append(f"[dry-run] would update {toml_path}:")
            messages.append(updated_toml.rstrip() or "(empty - would remove)")
        else:
            if not updated_toml.strip() and not toml_path.is_symlink():
                toml_path.unlink()
                messages.append(f"Removed empty {toml_path}")
            else:
                atomic_write_bytes(toml_path, updated_toml.encode("utf-8"), fsync=True, follow_symlink=True)
                messages.append(f"Removed git-ctx block from {toml_path}")

    return messages


def _hook_command_executable_missing(cmd: str) -> str | None:
    """Return the missing executable name/path if a hook command's binary cannot be found, else None."""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    if not tokens:
        return None
    exe = tokens[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return None if os.path.isfile(exe) and os.access(exe, os.X_OK) else exe
    return None if shutil.which(exe) else exe


def _has_installed_hooks(path: Path, client: str) -> tuple[bool, str]:
    if not path.exists():
        return False, "not installed"
    try:
        data = _read_json_file(path)
    except CtxError as exc:
        return False, f"invalid JSON ({exc})"
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False, "no hooks section"
    events: list[str] = []
    missing_exes: list[str] = []
    for ev, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        matched_event = False
        for e in entries:
            if not isinstance(e, dict) or not isinstance(e.get("hooks"), list):
                continue
            for h in e["hooks"]:
                if _is_git_ctx_hook_cmd(h, client):
                    matched_event = True
                    cmd = h.get("command", "") if isinstance(h, dict) else ""
                    missing = _hook_command_executable_missing(cmd)
                    if missing and missing not in missing_exes:
                        missing_exes.append(missing)
        if matched_event:
            events.append(ev)
    if not events:
        return False, "git-ctx hooks not present"
    if missing_exes:
        return False, f"installed ({', '.join(sorted(events))}) but command not found: {sanitize_text(missing_exes[0])}"
    return True, f"installed ({', '.join(sorted(events))})"


def _codex_toml_has_writable_root(toml_path: Path, ctx_dir: Path) -> bool:
    if not toml_path.is_file():
        return False
    try:
        text = toml_path.read_text(encoding="utf-8")
        if tomllib is not None:
            data = tomllib.loads(text)
            roots = data.get("sandbox_workspace_write", {}).get("writable_roots", [])
            return isinstance(roots, list) and str(ctx_dir) in roots
        return str(ctx_dir) in text
    except Exception:
        return False


def run_doctor(repo: RepoInfo) -> tuple[int, list[str]]:
    """Run environment, store, and honest client hook/sandbox diagnostics without leaving side-effect dirs."""
    lines: list[str] = []
    ok = True

    lines.append(f"Repository:    {repo.root}")
    lines.append(f"Git dir:       {repo.git_dir}")
    lines.append(f"Common dir:    {repo.common_dir}")
    lines.append(f"Branch / HEAD: {repo.branch or 'detached'} @ {repo.head or 'unborn'}")
    lines.append(f"Executable:    {resolve_git_ctx_command()}")
    lines.append(f"Python:        {sys.version.split()[0]}")

    probe_dir = repo.private_ctx_dir if repo.private_ctx_dir.exists() else repo.common_dir
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".doctor-probe-", dir=str(probe_dir))
        os.close(fd)
        os.unlink(tmp_name)
        lines.append(f"[OK]   Private store writable: {repo.private_notes_dir}")
    except OSError as exc:
        ok = False
        lines.append(f"[FAIL] Private store not writable ({repo.private_notes_dir}): {exc}")

    loaded = load_all_notes(repo, use_cache=False)
    priv_count = sum(1 for s in loaded.notes if s.visibility == "private" and s.note.status == "active")
    shared_count = sum(1 for s in loaded.notes if s.visibility == "shared" and s.note.status == "active")
    stale = select_for_brief(loaded.notes, repo, stale_only=True, cache=FileCache(repo.root))
    lines.append(
        f"[OK]   Notes: {priv_count} private, {shared_count} shared, {len(stale)} stale/changed"
    )
    for w in loaded.warnings:
        lines.append(f"[WARN] {sanitize_text(w)}")

    claude_proj = repo.root / ".claude" / "settings.local.json"
    c_ok, c_msg = _has_installed_hooks(claude_proj, "claude")
    lines.append(f"[{'OK' if c_ok else 'INFO'}] Claude Code project hooks ({claude_proj.relative_to(repo.root)}): {c_msg}")

    claude_user = _user_claude_settings_path()
    cu_ok, cu_msg = _has_installed_hooks(claude_user, "claude")
    lines.append(f"[{'OK' if cu_ok else 'INFO'}] Claude Code user hooks ({claude_user}): {cu_msg}")

    codex_hooks = repo.root / ".codex" / "hooks.json"
    codex_toml = repo.root / ".codex" / "config.toml"
    x_ok, x_msg = _has_installed_hooks(codex_hooks, "codex")
    lines.append(f"[{'OK' if x_ok else 'INFO'}] Codex hooks ({codex_hooks.relative_to(repo.root)}): {x_msg}")

    has_root = _codex_toml_has_writable_root(codex_toml, repo.private_ctx_dir) or (
        str(repo.private_ctx_dir) in _read_global_codex_writable_roots()
    )
    lines.append(
        f"[{'OK' if has_root else 'INFO'}] Codex writable_roots for {repo.private_ctx_dir}: "
        f"{'configured' if has_root else 'not configured'}"
    )

    if shutil.which("codex") and (x_ok or has_root):
        probe_file = repo.private_ctx_dir / ".codex-sandbox-probe"
        cmd = [
            "codex",
            "sandbox",
            "-c",
            'sandbox_mode="workspace-write"',
            "--",
            sys.executable,
            "-c",
            f"import pathlib; p = pathlib.Path({str(probe_file)!r}); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('ok'); p.unlink()",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo.root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0:
                lines.append("[OK]   Codex sandbox write test (actual config): passed")
            else:
                lines.append(
                    f"[WARN] Codex sandbox write test (actual config) blocked (exit {proc.returncode}); "
                    "ensure repo is trusted and `.codex/config.toml` sets `writable_roots`"
                )
        except subprocess.TimeoutExpired:
            lines.append("[WARN] Codex sandbox write test timed out after 10s")
        lines.append("[INFO] Codex project hook trust: unverified (approve manually via `/hooks` in Codex)")

    return (0 if ok else 1), lines
