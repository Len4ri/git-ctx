"""Surgical, idempotent hook and AGENTS.md installation, uninstallation, and diagnostics across coding clients."""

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
from .repo import RepoInfo, _resolve_preserving_nonexistent
from .select import select_for_brief
from .store import atomic_write_bytes, atomic_write_json, load_all_notes

try:
    import tomllib  # Python 3.11+ stdlib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

INSTALL_CLIENTS = ("claude", "codex", "antigravity", "cursor", "gemini", "agents")
USER_LEVEL_CLIENTS = ("claude", "antigravity", "cursor", "gemini")

_HOOK_MARKER_RE = re.compile(r"(?:git-ctx|git_ctx)['\"]?\s+hook\s+(claude|codex|antigravity|cursor|gemini)\b")
_CODEX_TOML_BEGIN = "# --- git-ctx:begin ---"
_CODEX_TOML_END = "# --- git-ctx:end ---"
_AGENTS_MD_BEGIN = "<!-- git-ctx:begin -->"
_AGENTS_MD_END = "<!-- git-ctx:end -->"
_HOOK_TIMEOUT_SECONDS = 10
_HOOK_TIMEOUT_MS = 10000

_AGENTS_MD_SNIPPET = f"""{_AGENTS_MD_BEGIN}
## git-ctx (Code-Anchored Engineering Notes)

This repository uses `git-ctx` for private, code-anchored engineering notes.

- At the start of a task (or when working on unfamiliar modules), run `git ctx brief` or `git ctx context <path>...` to see non-obvious gotchas and dead ends for those files.
- When a note is flagged `NEEDS CHECK`, verify it against the current code and run `git ctx confirm <id> [--at <path:start-end>] [--text "..."]` or `git ctx retire <id> --reason "..."`.
- When you discover a non-obvious failure/dead end, subtle invariant, or deliberate trade-off, record it (anchored to a >=3-line span whenever possible):
  ```bash
  git ctx note <dead_end|decision|fact|howto|next> "<concise takeaway>" [--why "<reason / observed result>"] [--at <path:start-end>]
  ```
- Keep notes private by default (do not run `git ctx share` or create `.ctx/` unless asked). Stay quiet on routine edits and never store secrets.
{_AGENTS_MD_END}
"""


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
        if _is_git_ctx_hook_cmd(entry, client):
            continue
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


def _desired_antigravity_hook_spec(cmd_prefix: str, *, user_level: bool = False) -> dict[str, Any]:
    suffix = " --user" if user_level else ""
    handler = {"type": "command", "command": f"{cmd_prefix} hook antigravity{suffix}", "timeout": _HOOK_TIMEOUT_SECONDS}
    tool_matcher = (
        "read_file|view_file|edit_file|write_file|replace_file_content|"
        "multi_replace_file_content|write_to_file|run_command"
    )
    return {
        "SessionStart": [dict(handler)],
        "PostToolUse": [{"matcher": tool_matcher, "hooks": [dict(handler)]}],
        "PreInvocation": [dict(handler)],
        "Stop": [dict(handler)],
    }


def _desired_cursor_hooks(cmd_prefix: str, *, user_level: bool = False) -> dict[str, list[dict[str, Any]]]:
    suffix = " --user" if user_level else ""
    entry = {"command": f"{cmd_prefix} hook cursor{suffix}"}
    return {
        "sessionStart": [dict(entry)],
        "postToolUse": [dict(entry)],
        "postToolUseFailure": [dict(entry)],
        "afterFileEdit": [dict(entry)],
        "stop": [dict(entry)],
    }


def _desired_gemini_hooks(cmd_prefix: str, *, user_level: bool = False) -> dict[str, list[dict[str, Any]]]:
    suffix = " --user" if user_level else ""
    hook_cmd = {
        "name": "git-ctx",
        "type": "command",
        "command": f"{cmd_prefix} hook gemini{suffix}",
        "timeout": _HOOK_TIMEOUT_MS,
    }
    return {
        "SessionStart": [{"matcher": "*", "hooks": [dict(hook_cmd)]}],
        "AfterTool": [
            {
                "matcher": "read_file|write_file|replace|run_shell_command",
                "hooks": [dict(hook_cmd)],
            }
        ],
        "AfterAgent": [{"matcher": "*", "hooks": [dict(hook_cmd)]}],
    }


def _merge_hooks_config(
    existing: dict[str, Any],
    desired: dict[str, list[dict[str, Any]]],
    client: str,
    *,
    extra_top_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Strip any prior git-ctx hooks across ALL events for `client` so upgrades drop deprecated events cleanly.
    merged = _remove_hooks_config(existing, client)
    if extra_top_level:
        for k, v in extra_top_level.items():
            merged.setdefault(k, v)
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
            filtered = list(current_list)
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
    if client == "cursor" and set(updated.keys()) == {"version"}:
        updated.clear()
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


def _assert_balanced_agents_markers(text: str) -> None:
    """Refuse to rewrite AGENTS.md when begin/end markers are unbalanced so user text is never deleted (M3)."""
    begins = [m.start() for m in re.finditer(re.escape(_AGENTS_MD_BEGIN), text)]
    ends = [m.start() for m in re.finditer(re.escape(_AGENTS_MD_END), text)]
    if len(begins) != len(ends) or any(e < b for b, e in zip(begins, ends)):
        raise CtxError(
            "unbalanced `<!-- git-ctx:begin -->` / `<!-- git-ctx:end -->` markers; "
            "please fix them manually before running install/uninstall"
        )


def _update_agents_md(existing_text: str) -> str:
    _assert_balanced_agents_markers(existing_text)
    eol = "\r\n" if "\r\n" in existing_text else "\n"
    normalized = existing_text.replace("\r\n", "\n")
    block_re = re.compile(
        rf"\n*{re.escape(_AGENTS_MD_BEGIN)}.*?{re.escape(_AGENTS_MD_END)}\n*",
        re.DOTALL,
    )
    cleaned = block_re.sub("\n\n", normalized).strip("\n")
    out = f"{cleaned}\n\n{_AGENTS_MD_SNIPPET}" if cleaned else _AGENTS_MD_SNIPPET
    return out.replace("\n", eol) if eol == "\r\n" else out


def _remove_agents_md(existing_text: str) -> str:
    _assert_balanced_agents_markers(existing_text)
    eol = "\r\n" if "\r\n" in existing_text else "\n"
    normalized = existing_text.replace("\r\n", "\n")
    block_re = re.compile(
        rf"\n*{re.escape(_AGENTS_MD_BEGIN)}.*?{re.escape(_AGENTS_MD_END)}\n*",
        re.DOTALL,
    )
    updated = block_re.sub("\n\n", normalized).strip("\n")
    if not updated:
        return ""
    out = updated + "\n"
    return out.replace("\n", eol) if eol == "\r\n" else out


def _user_claude_settings_path() -> Path:
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    return claude_dir / "settings.json"


def _user_antigravity_hooks_path() -> Path:
    agy_dir = Path(os.environ.get("ANTIGRAVITY_CONFIG_DIR") or (Path.home() / ".gemini" / "config"))
    return agy_dir / "hooks.json"


def _user_cursor_hooks_path() -> Path:
    cursor_dir = Path(os.environ.get("CURSOR_CONFIG_DIR") or (Path.home() / ".cursor"))
    return cursor_dir / "hooks.json"


def _user_gemini_settings_path() -> Path:
    gemini_dir = Path(os.environ.get("GEMINI_CONFIG_DIR") or (Path.home() / ".gemini"))
    return gemini_dir / "settings.json"


def _assert_safe_project_config_path(repo: RepoInfo, target: Path) -> None:
    """Ensure a project-level config path (and its ancestors up to repo.root) never symlinks outside repo.root (M2)."""
    root_resolved = repo.root.resolve()
    cur = target
    checked: list[Path] = []
    while True:
        checked.append(cur)
        if cur == repo.root or cur.parent == cur:
            break
        cur = cur.parent
    for p in checked:
        if p.exists() or p.is_symlink():
            try:
                p.resolve().relative_to(root_resolved)
            except ValueError as exc:
                raise CtxError(
                    f"refusing to write project config through symlink escaping repository root: {p}"
                ) from exc


def _resolve_agents_target(repo: RepoInfo, file_override: str | None) -> Path:
    if file_override is not None and not file_override.strip():
        raise ValidationError(
            "`--file` cannot be empty; provide a repository-relative path (e.g. `AGENTS.md`)",
            example="git ctx install agents --file AGENTS.md",
        )
    rel = (file_override or "AGENTS.md").strip()
    if Path(rel).is_absolute():
        raise ValidationError(
            "`--file` must be a repository-relative path (e.g. `AGENTS.md` or `CLAUDE.local.md`)",
            example="git ctx install agents --file AGENTS.md",
        )
    parts = Path(rel).parts
    if not parts or any(p == ".." for p in parts) or any(p.lower() in (".git", ".ctx") for p in parts):
        raise ValidationError(f"invalid `--file` target: {rel!r}")
    target = repo.root / rel
    _assert_safe_project_config_path(repo, target)

    # Also resolve through symlinks and reject anything targeting the real Git dir or `.git`/`.ctx` components (Opus M).
    root_resolved = repo.root.resolve()
    resolved = _resolve_preserving_nonexistent(target)
    try:
        resolved_rel = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise CtxError(f"refusing to write agent instructions outside repository root: {target}") from exc
    if any(p.lower() in (".git", ".ctx") for p in resolved_rel.parts):
        raise CtxError(f"refusing to write agent instructions into .git or .ctx: {target}")
    for protected_dir in (repo.git_dir.resolve(), repo.common_dir.resolve()):
        try:
            resolved.relative_to(protected_dir)
            raise CtxError(f"refusing to write agent instructions inside git directory: {target}")
        except ValueError:
            pass
    return target


def install_client(
    repo: RepoInfo | None,
    client: str,
    dry_run: bool = False,
    cmd_override: str | None = None,
    user_level: bool = False,
    file_override: str | None = None,
) -> list[str]:
    """Install hooks (claude/codex/antigravity/cursor/gemini) or universal AGENTS.md instructions (`agents`)."""
    if client not in INSTALL_CLIENTS:
        raise ValidationError(
            f"unsupported client '{client}'; expected one of: {', '.join(INSTALL_CLIENTS)}",
            example="git ctx install claude",
        )
    if user_level and client not in USER_LEVEL_CLIENTS:
        raise ValidationError(
            f"`--user` installation is supported for: {', '.join(USER_LEVEL_CLIENTS)}",
            example="git ctx install claude --user",
        )
    if file_override and client != "agents":
        raise ValidationError("`--file` is only supported with `git ctx install agents`")

    cmd_prefix = cmd_override or resolve_git_ctx_command()
    messages: list[str] = []

    if client == "agents":
        assert repo is not None
        target = _resolve_agents_target(repo, file_override)
        existing_md = target.read_bytes().decode("utf-8") if target.exists() else ""
        updated_md = _update_agents_md(existing_md)
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(updated_md.rstrip())
        else:
            atomic_write_bytes(target, updated_md.encode("utf-8"), fsync=True, follow_symlink=True)
            messages.append(f"Installed universal git-ctx agent instructions into {target}")
            messages.append(
                "Works with Grok CLI, Aider, Windsurf, OpenCode, Copilot, Cursor, Codex, and Antigravity."
            )
        return messages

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

    if client == "antigravity":
        if user_level:
            target = _user_antigravity_hooks_path()
        else:
            assert repo is not None
            target = repo.root / ".agents" / "hooks.json"
            _assert_safe_project_config_path(repo, target)
        existing = _read_json_file(target)
        merged = json.loads(json.dumps(existing))
        merged["git-ctx"] = _desired_antigravity_hook_spec(cmd_prefix, user_level=user_level)
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(json.dumps(merged, indent=2, ensure_ascii=False))
        else:
            atomic_write_json(target, merged, follow_symlink=True)
            scope_lbl = "user-level (all repos, silent when no notes)" if user_level else "project-level"
            messages.append(f"Installed {scope_lbl} Antigravity hooks into {target}")
            if not user_level:
                messages.append(
                    "Note: `.agents/hooks.json` holds machine-local paths — add it to `.git/info/exclude` if you want it private."
                )
        return messages

    if client == "cursor":
        if user_level:
            target = _user_cursor_hooks_path()
        else:
            assert repo is not None
            target = repo.root / ".cursor" / "hooks.json"
            _assert_safe_project_config_path(repo, target)
        existing = _read_json_file(target)
        merged = _merge_hooks_config(
            existing,
            _desired_cursor_hooks(cmd_prefix, user_level=user_level),
            "cursor",
            extra_top_level={"version": 1},
        )
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(json.dumps(merged, indent=2, ensure_ascii=False))
        else:
            atomic_write_json(target, merged, follow_symlink=True)
            scope_lbl = "user-level (all repos, silent when no notes)" if user_level else "project-level"
            messages.append(f"Installed {scope_lbl} Cursor hooks into {target}")
            if not user_level:
                messages.append(
                    "Note: `.cursor/hooks.json` holds machine-local paths — add it to `.git/info/exclude` if you want it private."
                )
        return messages

    if client == "gemini":
        if user_level:
            target = _user_gemini_settings_path()
        else:
            assert repo is not None
            target = repo.root / ".gemini" / "settings.json"
            _assert_safe_project_config_path(repo, target)
        existing = _read_json_file(target)
        merged = _merge_hooks_config(existing, _desired_gemini_hooks(cmd_prefix, user_level=user_level), "gemini")
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(json.dumps(merged, indent=2, ensure_ascii=False))
        else:
            atomic_write_json(target, merged, follow_symlink=True)
            scope_lbl = "user-level (all repos, silent when no notes)" if user_level else "project-level"
            messages.append(f"Installed {scope_lbl} Gemini CLI hooks into {target}")
            if not user_level:
                messages.append(
                    "Note: `.gemini/settings.json` holds machine-local paths — add it to `.git/info/exclude` if you want it private."
                )
        return messages

    # Codex (project-local hooks.json + writable_roots in config.toml)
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
    file_override: str | None = None,
) -> list[str]:
    """Remove only git-ctx entries from client hook configs or AGENTS.md."""
    if client not in INSTALL_CLIENTS:
        raise ValidationError(
            f"unsupported client '{client}'; expected one of: {', '.join(INSTALL_CLIENTS)}",
            example="git ctx uninstall claude",
        )
    if user_level and client not in USER_LEVEL_CLIENTS:
        raise ValidationError(f"`--user` uninstallation is supported for: {', '.join(USER_LEVEL_CLIENTS)}")
    if file_override and client != "agents":
        raise ValidationError("`--file` is only supported with `git ctx uninstall agents`")

    messages: list[str] = []

    if client == "agents":
        assert repo is not None
        target = _resolve_agents_target(repo, file_override)
        if not target.exists():
            return [f"Nothing to uninstall: {target} does not exist"]
        existing_md = target.read_bytes().decode("utf-8")
        if _AGENTS_MD_BEGIN not in existing_md and _AGENTS_MD_END not in existing_md:
            return [f"Nothing to uninstall: no git-ctx block found in {target}"]
        updated_md = _remove_agents_md(existing_md)
        if dry_run:
            messages.append(f"[dry-run] would update {target}:")
            messages.append(updated_md.rstrip() or "(empty - would remove)")
        else:
            if not updated_md.strip() and not target.is_symlink():
                target.unlink()
                messages.append(f"Removed empty {target}")
            else:
                atomic_write_bytes(target, updated_md.encode("utf-8"), fsync=True, follow_symlink=True)
                messages.append(f"Removed git-ctx block from {target}")
        return messages

    if client == "antigravity":
        target = _user_antigravity_hooks_path() if user_level else (repo.root / ".agents" / "hooks.json")  # type: ignore[union-attr]
        if not user_level:
            assert repo is not None
            _assert_safe_project_config_path(repo, target)
        if not target.exists():
            return [f"Nothing to uninstall: {target} does not exist"]
        existing = _read_json_file(target)
        updated = json.loads(json.dumps(existing))
        updated.pop("git-ctx", None)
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

    if client in ("claude", "cursor", "gemini"):
        if client == "claude":
            target = _user_claude_settings_path() if user_level else (repo.root / ".claude" / "settings.local.json")  # type: ignore[union-attr]
        elif client == "cursor":
            target = _user_cursor_hooks_path() if user_level else (repo.root / ".cursor" / "hooks.json")  # type: ignore[union-attr]
        else:
            target = _user_gemini_settings_path() if user_level else (repo.root / ".gemini" / "settings.json")  # type: ignore[union-attr]
        if not user_level:
            assert repo is not None
            _assert_safe_project_config_path(repo, target)
        if not target.exists():
            return [f"Nothing to uninstall: {target} does not exist"]
        existing = _read_json_file(target)
        updated = _remove_hooks_config(existing, client)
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

    # Codex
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

    events: list[str] = []
    missing_exes: list[str] = []

    if client == "antigravity":
        for spec in data.values():
            if not isinstance(spec, dict) or spec.get("enabled", True) is False:
                continue
            for ev, entries in spec.items():
                if not isinstance(entries, list):
                    continue
                matched_event = False
                for e in entries:
                    if _is_git_ctx_hook_cmd(e, "antigravity"):
                        matched_event = True
                        missing = _hook_command_executable_missing(e.get("command", ""))
                        if missing and missing not in missing_exes:
                            missing_exes.append(missing)
                    elif isinstance(e, dict) and isinstance(e.get("hooks"), list):
                        for h in e["hooks"]:
                            if _is_git_ctx_hook_cmd(h, "antigravity"):
                                matched_event = True
                                missing = _hook_command_executable_missing(h.get("command", ""))
                                if missing and missing not in missing_exes:
                                    missing_exes.append(missing)
                if matched_event and ev not in events:
                    events.append(ev)
    else:
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return False, "no hooks section"
        for ev, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            matched_event = False
            for e in entries:
                if _is_git_ctx_hook_cmd(e, client):
                    matched_event = True
                    missing = _hook_command_executable_missing(e.get("command", ""))
                    if missing and missing not in missing_exes:
                        missing_exes.append(missing)
                elif isinstance(e, dict) and isinstance(e.get("hooks"), list):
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

    for label, path, client_id in (
        ("Antigravity project hooks", repo.root / ".agents" / "hooks.json", "antigravity"),
        ("Antigravity user hooks", _user_antigravity_hooks_path(), "antigravity"),
        ("Cursor project hooks", repo.root / ".cursor" / "hooks.json", "cursor"),
        ("Cursor user hooks", _user_cursor_hooks_path(), "cursor"),
        ("Gemini CLI project hooks", repo.root / ".gemini" / "settings.json", "gemini"),
        ("Gemini CLI user hooks", _user_gemini_settings_path(), "gemini"),
    ):
        h_ok, h_msg = _has_installed_hooks(path, client_id)
        if h_ok or path.exists():
            display_path = path.relative_to(repo.root) if str(path).startswith(str(repo.root) + os.sep) else path
            lines.append(f"[{'OK' if h_ok else 'INFO'}] {label} ({display_path}): {h_msg}")

    agents_md = repo.root / "AGENTS.md"
    if agents_md.is_file():
        has_snippet = _AGENTS_MD_BEGIN in agents_md.read_text(encoding="utf-8", errors="replace")
        if has_snippet:
            lines.append("[OK]   Universal AGENTS.md instructions: installed")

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
