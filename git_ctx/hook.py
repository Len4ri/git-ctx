"""Fail-open Claude Code and Codex hook adapters with PreToolUse, location ranking, and prefilled Stop."""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from .anchor import FileCache
from .model import CtxError, ValidationError
from .render import render_brief_text, render_context_text, sanitize_text
from .repo import RepoInfo, assert_safe_private_dir, discover_repo, normalize_repo_path
from .select import filter_unshown, mark_shown, select_for_brief_with_meta, select_for_paths
from .store import (
    SessionState,
    load_all_notes,
    prune_old_sessions,
    redact_secrets,
    repo_trusts_shared_notes,
    update_session_state,
)

_NOTE_CMD_RE = re.compile(r"\bgit(?:[- ]ctx)\s+note\b")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update File|Add File|Delete File|Move to):\s+(.+?)\s*$", re.MULTILINE)
_LINE_SUFFIX_RE = re.compile(r"^(.+?):\d+(?:-\d+)?$")
_SHELL_INPLACE_EDIT_RE = re.compile(r"\b(?:sed\s+(?:-[a-zA-Z]*i|--in-place\b|-E\s+-[a-zA-Z]*i)|perl\s+-[a-zA-Z]*i|tee\b|mv\b|apply_patch\b)")
_READONLY_CMD_RE = re.compile(r"^\s*(?:grep|egrep|fgrep|rg|ag|cat|head|tail|less|more|sed\s+-n|awk|git\s+(?:log|show|diff|grep|status))\b")
_EXPLICIT_EXIT_ZERO_RE = re.compile(r"(?m)(?:^Process exited with code 0\b|^Exit code:?\s*0\b|^exited with status 0\b)")
_EXPLICIT_EXIT_FAIL_RE = re.compile(r"(?m)(?:^Process exited with code [1-9]\d*|^Exit code:?\s*[1-9]\d*|^exited with status [1-9]\d*)")
_STR_FAILURE_RE = re.compile(
    r"(?m)(?:^Process exited with code [1-9]\d*|^Exit code:?\s*[1-9]\d*|^exited with status [1-9]\d*|"
    r"^Command failed|^Traceback \(most recent call last\):|^FAILED\b)"
)
_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||\||&|;|\n)")
_HEREDOC_START_RE = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z0-9_.-]+)\1")
_QUOTED_STR_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")

_CLAUDE_READ_TOOLS = frozenset({"Read"})
_CLAUDE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_SHELL_TOOLS = frozenset({"Bash", "shell", "shell_command", "exec_command"})
_MAX_HOOK_LOG_BYTES = 256 * 1024
_MAX_SHELL_SCAN_CHARS = 8192
_MAX_SHELL_TOKENS = 200
_MAX_GLOB_VISITED = 200


def _log_hook_error(cwd: Path | None, exc: BaseException) -> None:
    try:
        import traceback

        repo = discover_repo(cwd)
        assert_safe_private_dir(repo, for_write=True)
        log_path = repo.private_ctx_dir / "hook.log"
        if log_path.is_symlink():
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > _MAX_HOOK_LOG_BYTES:
            log_path.write_text("", encoding="utf-8")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"--- hook error: {exc!r} ---\n")
            f.write(traceback.format_exc())
    except Exception:
        pass


def _extract_claude_paths(tool_input: Any) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    paths: list[str] = []
    for key in ("file_path", "path", "notebook_path"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict) and isinstance(item.get("file_path"), str):
                paths.append(item["file_path"].strip())
    return paths


def _extract_read_focus_range(tool_input: Any) -> tuple[int, int] | None:
    """Extract (start_line, end_line) from Claude Read's optional offset/limit parameters."""
    if not isinstance(tool_input, dict):
        return None
    offset = tool_input.get("offset")
    limit = tool_input.get("limit")
    if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 1:
        span = limit if (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1) else 200
        return (offset, offset + span - 1)
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1:
        return (1, limit)
    return None


def _extract_patch_paths(tool_input: Any) -> list[str]:
    text = ""
    if isinstance(tool_input, str):
        text = tool_input
    elif isinstance(tool_input, dict):
        for key in ("command", "input", "patch", "diff", "content"):
            val = tool_input.get(key)
            if isinstance(val, str) and "*** " in val:
                text = val
                break
    if not text:
        return []
    out: list[str] = []
    for m in _PATCH_FILE_RE.finditer(text):
        p = m.group(1).strip()
        if p and p not in out:
            out.append(p)
    return out


def _extract_shell_command(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if isinstance(tool_input, dict):
        for key in ("command", "cmd"):
            val = tool_input.get(key)
            if isinstance(val, str):
                return val
            if isinstance(val, list):
                return " ".join(str(x) for x in val)
    return ""


def _unwrap_shell_wrapper(command: str) -> str:
    """Unwrap `bash -lc '...'` / `sh -c "..."` BEFORE heredoc stripping (Opus H1)."""
    m = re.match(r"^\s*(?:/usr/bin/|/bin/)?(?:ba|z)?sh\s+-[a-zA-Z]*c\s+(['\"])(.*)\1\s*$", command, re.DOTALL)
    return m.group(2) if m else command


def _is_quoted_at(line: str, pos: int) -> bool:
    """Accurately check whether `pos` in `line` lies inside single or double quotes."""
    in_s = False
    in_d = False
    i = 0
    while i < pos:
        ch = line[i]
        if in_s:
            if ch == "'":
                in_s = False
        elif in_d:
            if ch == "\\" and i + 1 < pos:
                i += 2
                continue
            if ch == '"':
                in_d = False
        else:
            if ch == "\\" and i + 1 < pos:
                i += 2
                continue
            if ch == "'":
                in_s = True
            elif ch == '"':
                in_d = True
        i += 1
    return in_s or in_d


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies ONLY when a matching terminator line exists; ignore `<<<` and quoted `<<`."""
    if "<<" not in command:
        return command[:_MAX_SHELL_SCAN_CHARS]
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    total = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        total += len(line) + 1
        delims = [
            m.group(2)
            for m in _HEREDOC_START_RE.finditer(line)
            if not _is_quoted_at(line, m.start())
        ]
        if delims:
            # Handle single or multiple heredocs on one line by advancing past each terminator in order.
            scan_idx = i + 1
            advanced = False
            for delim in delims:
                found_at: int | None = None
                for j in range(scan_idx, len(lines)):
                    if lines[j].strip() == delim:
                        found_at = j
                        break
                if found_at is not None:
                    scan_idx = found_at + 1
                    advanced = True
            if advanced:
                i = scan_idx
                if total >= _MAX_SHELL_SCAN_CHARS:
                    break
                continue
        i += 1
        if total >= _MAX_SHELL_SCAN_CHARS:
            break
    return "\n".join(out)[:_MAX_SHELL_SCAN_CHARS]


def _is_pure_readonly_command(command: str) -> bool:
    unquoted = _QUOTED_STR_RE.sub(" ", command)
    return bool(_READONLY_CMD_RE.search(command)) and not bool(_COMPOUND_OP_RE.search(unquoted))


def _command_is_shell_edit(command: str) -> bool:
    """Detect file-mutating shell commands on heredoc-stripped, unquoted input."""
    stripped = _strip_heredocs(_unwrap_shell_wrapper(command))
    unquoted = _QUOTED_STR_RE.sub(" ", stripped)
    if _SHELL_INPLACE_EDIT_RE.search(unquoted):
        return True
    for m in re.finditer(r"(?<![0-9<>=!-])>{1,2}\s*([^\s;&|]+)", unquoted):
        target = m.group(1)
        if target in ("/dev/null", "&1", "&2"):
            continue
        return True
    return False


def _response_indicates_failure(payload: dict[str, Any], *, client: str = "", command: str = "") -> bool:
    event = payload.get("hook_event_name")
    if event == "PostToolUseFailure":
        return True
    if payload.get("is_error") is True or payload.get("error"):
        return True
    for key in ("exit_code", "exitCode", "returncode"):
        val = payload.get(key)
        if isinstance(val, int) and val != 0:
            return True

    resp = payload.get("tool_response")
    if isinstance(resp, dict):
        for key in ("exit_code", "exitCode", "returncode", "code"):
            val = resp.get(key)
            if isinstance(val, int) and val != 0:
                return True
        if resp.get("is_error") is True or resp.get("interrupted") is True:
            return True
        if client == "claude" and event == "PostToolUse":
            return False
        text_blobs = [resp.get(k) for k in ("stderr", "stdout", "output") if isinstance(resp.get(k), str)]
        combined = "\n".join(text_blobs)
    elif isinstance(resp, str) and resp:
        if client == "claude" and event == "PostToolUse":
            return False
        combined = resp
    else:
        return False

    if not combined:
        return False
    if _EXPLICIT_EXIT_ZERO_RE.search(combined):
        return False
    if _EXPLICIT_EXIT_FAIL_RE.search(combined):
        return True
    if _NOTE_CMD_RE.search(command) or _is_pure_readonly_command(command):
        return False
    return bool(_STR_FAILURE_RE.search(combined))


def _tokenize_shell_preserving_quotes(command: str) -> list[tuple[str, bool]]:
    """Return [(token, was_quoted), ...] splitting on shell ops (incl. <, >) and unquoted newlines."""
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    quoted = False
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    def _flush() -> None:
        nonlocal quoted
        if buf:
            tokens.append(("".join(buf), quoted))
            buf.clear()
            quoted = False

    while i < n and len(tokens) < _MAX_SHELL_TOKENS * 2:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue

        if ch == "\\" and i + 1 < n:
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            quoted = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            quoted = True
            i += 1
            continue
        if ch == "#" and not buf:
            nl = command.find("\n", i)
            if nl == -1:
                break
            tokens.append(("\n", False))
            i = nl + 1
            continue
        if ch == "\n":
            _flush()
            tokens.append(("\n", False))
            i += 1
            continue
        if ch in " \t\r":
            _flush()
            i += 1
            continue
        if ch in ("|", "&", ";", "(", ")", "<", ">"):
            _flush()
            if ch in ("|", "&", "<", ">") and i + 1 < n and command[i + 1] == ch:
                if ch == "<" and i + 2 < n and command[i + 2] == "<":
                    tokens.append(("<<<", False))
                    i += 3
                else:
                    tokens.append((ch + ch, False))
                    i += 2
            else:
                tokens.append((ch, False))
                i += 1
            continue
        buf.append(ch)
        i += 1

    _flush()
    return tokens


def _shell_tokens_with_cwd(command: str, initial_cwd: Path) -> list[tuple[str, Path]]:
    """Split shell pipelines/chains/unquoted newlines/subshells, preserving subshell cwd scope (Opus H4)."""
    unwrapped = _unwrap_shell_wrapper(command)
    cleaned = _strip_heredocs(unwrapped)
    raw_tokens = _tokenize_shell_preserving_quotes(cleaned)

    cur_cwd = initial_cwd
    cwd_stack: list[Path] = []
    out: list[tuple[str, Path]] = []
    cur_seg: list[tuple[str, bool]] = []

    def _flush_seg() -> None:
        nonlocal cur_cwd
        if not cur_seg:
            return
        if cur_seg[0][0] == "cd" and len(cur_seg) >= 2:
            target = cur_seg[1][0]
            if not any(len(part.encode("utf-8", errors="ignore")) > 255 for part in target.split("/")):
                try:
                    cand = (cur_cwd / target).resolve() if not Path(target).is_absolute() else Path(target).resolve()
                    if cand.is_dir():
                        cur_cwd = cand
                except (OSError, ValueError):
                    pass
        else:
            for tok, is_q in cur_seg:
                if is_q and "\n" in tok:
                    continue
                out.append((tok, cur_cwd))
                if len(out) >= _MAX_SHELL_TOKENS:
                    break
        cur_seg.clear()

    for tok, is_q in raw_tokens:
        if len(out) >= _MAX_SHELL_TOKENS:
            break
        if not is_q and tok == "(":
            _flush_seg()
            cwd_stack.append(cur_cwd)
        elif not is_q and tok == ")":
            _flush_seg()
            if cwd_stack:
                cur_cwd = cwd_stack.pop()
        elif not is_q and tok in ("|", "||", "&&", ";", "&", "\n"):
            _flush_seg()
        elif not is_q and tok in ("<", ">", ">>", "<<", "<<<"):
            # Redirection operators separate file tokens without ending the current command.
            continue
        else:
            cur_seg.append((tok, is_q))
    _flush_seg()
    return out[:_MAX_SHELL_TOKENS]


def _bounded_glob_files(base_dir: Path, pattern: str, max_matches: int = 5, max_visited: int = _MAX_GLOB_VISITED) -> list[Path]:
    """Expand a non-recursive glob with a hard cap on visited filesystem entries (Opus M4/Low)."""
    if "**" in pattern or pattern.count("*") + pattern.count("?") > 4:
        return []
    matches: list[Path] = []
    visited = 0
    try:
        for cand in base_dir.glob(pattern):
            visited += 1
            if visited > max_visited:
                break
            if cand.is_file():
                matches.append(cand)
                if len(matches) >= max_matches:
                    break
    except (OSError, ValueError):
        return []
    return matches


def extract_existing_repo_paths_from_shell(command: str, repo_root: Path, cwd: Path) -> list[str]:
    """Best-effort extraction of existing repository file paths mentioned in a shell command."""
    if not command or not command.strip():
        return []

    found: list[str] = []
    seen: set[str] = set()
    for raw_tok, seg_cwd in _shell_tokens_with_cwd(command, cwd):
        tok = raw_tok.strip().strip("'\"`,;()[]{}")
        if not tok or tok.startswith("-") or len(tok) > 1024:
            continue
        if any(len(part.encode("utf-8", errors="ignore")) > 255 for part in tok.replace("\\", "/").split("/")):
            continue
        try:
            if "=" in tok and not (seg_cwd / tok).exists() and not (repo_root / tok).exists():
                _, rhs = tok.split("=", 1)
                tok = rhs.strip("'\"")
        except (OSError, ValueError):
            continue

        m = _LINE_SUFFIX_RE.match(tok)
        if m:
            tok = m.group(1)
        if not tok or tok in (".", "..", "/"):
            continue

        if ("*" in tok or "?" in tok) and not tok.startswith("/"):
            for match in _bounded_glob_files(seg_cwd, tok):
                try:
                    rel = normalize_repo_path(repo_root, str(match), cwd=seg_cwd)
                    if rel not in seen:
                        seen.add(rel)
                        found.append(rel)
                except (ValidationError, OSError, ValueError):
                    continue
            continue

        try:
            rel = normalize_repo_path(repo_root, tok, cwd=seg_cwd)
            full = repo_root / rel
            if full.is_file() and rel not in seen:
                seen.add(rel)
                found.append(rel)
        except (ValidationError, OSError, ValueError):
            continue
    return found


def _normalize_valid_paths(raw_paths: list[str], repo: RepoInfo, cwd: Path) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        try:
            rel = normalize_repo_path(repo.root, raw, cwd=cwd)
        except (ValidationError, OSError, ValueError):
            continue
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return out


def _session_key_from_payload(payload: dict[str, Any]) -> str | None:
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid.strip():
        return None
    key = sid.strip()
    for agent_field in ("agent_id", "subagent_id"):
        aid = payload.get(agent_field)
        if isinstance(aid, str) and aid.strip():
            return f"{key}:{aid.strip()}"
    return key


def _repo_has_project_claude_hooks(repo: RepoInfo) -> bool:
    """Parse project Claude settings (both settings.local.json and settings.json) to prevent double-firing."""
    from .install import _is_git_ctx_hook_cmd

    for rel in (".claude/settings.local.json", ".claude/settings.json"):
        p = repo.root / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        hooks = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(hooks, dict):
            continue
        for entries in hooks.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    if any(_is_git_ctx_hook_cmd(h, "claude") for h in entry["hooks"]):
                        return True
    return False


def _summarize_safe_command(cmd: str) -> str | None:
    """Extract only program + first safe non-secret argument for Stop prefill (Opus M6/M7)."""
    if not cmd or not cmd.strip():
        return None
    unwrapped = _unwrap_shell_wrapper(cmd)
    tokens = _tokenize_shell_preserving_quotes(unwrapped)
    parts: list[str] = []
    for tok, _ in tokens:
        if tok in ("|", "||", "&&", ";", "&", "\n", "(", ")", "<", ">", ">>"):
            if parts:
                break
            continue
        # Skip leading env var assignments like TOKEN=... or DB_PASS=...
        if not parts and "=" in tok and not tok.startswith("-"):
            continue
        if len(parts) == 0:
            parts.append(tok)
        elif len(parts) == 1:
            # Never include flag values that might be credentials or URLs with credentials.
            low = tok.lower()
            if tok.startswith("-") or "=" in tok or "://" in tok or any(
                k in low for k in ("pass", "token", "secret", "key", "auth", "bearer")
            ):
                break
            parts.append(tok)
            break
    if not parts:
        return None
    joined = " ".join(parts)[:256]
    return sanitize_text(redact_secrets(joined))[:80] or None


def _try_update_session(repo: RepoInfo, session_key: str, fn: Any) -> tuple[bool, Any]:
    """Run locked session update; degrade gracefully (False, None) if session dir is unwritable/unsafe (Opus M-f / L1)."""
    try:
        _, res = update_session_state(repo, session_key, fn)
        return True, res
    except (OSError, CtxError):
        return False, None


def _build_prefilled_stop_reason(state: SessionState) -> str:
    """Build a shell-safe prefilled Stop reminder using shlex.quote (Opus M6/M7)."""
    path_hint = shlex.quote(state.last_edited_paths[0]) if state.last_edited_paths else "<file:start-end>"
    if state.last_failed_cmd:
        why_arg = shlex.quote(f"{state.last_failed_cmd} failed: <observed>")
        cmd_example = f'git ctx note dead_end "<what you tried>" --why {why_arg} --at {path_hint}'
    else:
        cmd_example = f'git ctx note <dead_end|decision|howto> "<text>" --why "<reason>" --at {path_hint}'
    return (
        "git-ctx: You edited files and hit a command failure without recording a note. "
        f"If you learned something non-obvious, save it with:\n  {cmd_example}\n"
        "(saving nothing is completely fine if nothing is worth keeping)"
    )


def process_hook_payload(
    client: str,
    payload: dict[str, Any],
    default_cwd: Path | None = None,
    *,
    user_level: bool = False,
) -> dict[str, Any] | None:
    """Process one parsed hook JSON payload and return an optional JSON response object."""
    cwd_raw = payload.get("cwd")
    cwd = Path(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else (default_cwd or Path.cwd())
    repo = discover_repo(cwd)

    if user_level and client == "claude" and _repo_has_project_claude_hooks(repo):
        return None

    # Security boundary (Opus H5): user-level hooks load ONLY private notes by default
    # unless the user explicitly opted this clone into shared notes outside the working tree.
    allow_shared = (not user_level) or repo_trusts_shared_notes(repo)

    # Silent-when-empty promise (Opus H3): user-level hooks exit immediately on ALL events
    # (never creating .git/ctx/sessions/ or blocking Stop) in repos with 0 allowed notes.
    if user_level:
        allowed_loaded = load_all_notes(repo, include_shared=allow_shared)
        if not allowed_loaded.notes:
            return None

    event_name = payload.get("hook_event_name") or payload.get("event") or ""
    if not isinstance(event_name, str) or not event_name:
        return None

    session_key = _session_key_from_payload(payload)

    if event_name == "SessionStart":
        prune_old_sessions(repo)
        source = payload.get("source")
        loaded = load_all_notes(repo, include_shared=allow_shared)
        if user_level and not loaded.notes:
            return None

        cache = FileCache(repo.root)
        items, gone_count = select_for_brief_with_meta(loaded.notes, repo, stale_only=False, cache=cache)
        empty_hint = (not user_level) and (len(loaded.notes) == 0)

        text: str | None = None
        if session_key is not None:
            def _apply_start(state: SessionState) -> str | None:
                if source == "compact":
                    state.shown_brief.clear()
                    state.shown_files.clear()
                to_show = filter_unshown(items, state.shown_brief)
                if not to_show and not empty_hint and gone_count == 0:
                    return None
                rendered, included = render_brief_text(
                    to_show,
                    repo,
                    max_chars=1200,
                    empty_hint=empty_hint,
                    gone_count=gone_count,
                )
                mark_shown(included, state.shown_brief)
                return rendered or None

            ok, text = _try_update_session(repo, session_key, _apply_start)
            if not ok:
                text, _ = render_brief_text(items, repo, max_chars=1200, empty_hint=empty_hint, gone_count=gone_count)
        else:
            if not items and not empty_hint and gone_count == 0:
                return None
            text, _ = render_brief_text(items, repo, max_chars=1200, empty_hint=empty_hint, gone_count=gone_count)

        if not text:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": text,
            }
        }

    if event_name == "PreToolUse":
        tool_name = str(payload.get("tool_name") or "")
        if tool_name not in _CLAUDE_EDIT_TOOLS:
            return None
        target_paths = _normalize_valid_paths(_extract_claude_paths(payload.get("tool_input")), repo, cwd)
        if not target_paths:
            return None
        loaded = load_all_notes(repo, target_paths=target_paths, include_shared=allow_shared)
        if not loaded.notes:
            return None
        items = select_for_paths(loaded.notes, repo, target_paths, cache=FileCache(repo.root))
        if not items:
            return None

        text = None
        if session_key is not None:
            def _apply_pre(state: SessionState) -> str | None:
                to_show = filter_unshown(items, state.shown_files)
                rendered, included = render_context_text(
                    to_show,
                    target_paths,
                    max_items=3,
                    max_chars=800,
                    edited_warning=False,
                    include_anchor=True,
                )
                mark_shown(included, state.shown_files)
                return rendered or None

            ok, text = _try_update_session(repo, session_key, _apply_pre)
            if not ok:
                text, _ = render_context_text(items, target_paths, max_items=3, max_chars=800, include_anchor=True)
        else:
            text, _ = render_context_text(items, target_paths, max_items=3, max_chars=800, include_anchor=True)

        if not text:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": text,
            }
        }

    if event_name == "PostToolUseFailure":
        tool_name = str(payload.get("tool_name") or "")
        if session_key is not None and tool_name in _SHELL_TOOLS:
            cmd = _extract_shell_command(payload.get("tool_input"))
            safe_cmd = _summarize_safe_command(cmd)

            def _mark_fail(state: SessionState) -> None:
                state.command_failed = True
                if safe_cmd:
                    state.last_failed_cmd = safe_cmd

            _try_update_session(repo, session_key, _mark_fail)
        return None

    if event_name == "PostToolUse":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input")
        is_edit = False
        mark_failed = False
        mark_note_saved = False
        failed_cmd_snippet: str | None = None
        target_paths: list[str] = []
        focus_range: tuple[int, int] | None = None

        if tool_name in _CLAUDE_READ_TOOLS:
            target_paths = _normalize_valid_paths(_extract_claude_paths(tool_input), repo, cwd)
            focus_range = _extract_read_focus_range(tool_input)
        elif tool_name in _CLAUDE_EDIT_TOOLS:
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_claude_paths(tool_input), repo, cwd)
        elif tool_name == "apply_patch":
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_patch_paths(tool_input), repo, cwd)
        elif tool_name in _SHELL_TOOLS:
            cmd = _extract_shell_command(tool_input)
            failed = _response_indicates_failure(payload, client=client, command=cmd)
            if failed:
                mark_failed = True
                failed_cmd_snippet = _summarize_safe_command(cmd)
            elif _NOTE_CMD_RE.search(cmd):
                mark_note_saved = True

            patch_paths = _extract_patch_paths(tool_input)
            if patch_paths:
                is_edit = True
                target_paths = _normalize_valid_paths(patch_paths, repo, cwd)
            elif not _NOTE_CMD_RE.search(cmd):
                if _command_is_shell_edit(cmd):
                    is_edit = True
                target_paths = extract_existing_repo_paths_from_shell(cmd, repo.root, cwd)

        def _record_flags_only(state: SessionState) -> None:
            if is_edit:
                state.edited_files = True
                for p in target_paths:
                    if p not in state.last_edited_paths:
                        state.last_edited_paths = ([p] + state.last_edited_paths)[:3]
            if mark_failed:
                state.command_failed = True
                if failed_cmd_snippet:
                    state.last_failed_cmd = failed_cmd_snippet
            if mark_note_saved:
                state.note_saved = True

        if not target_paths:
            if session_key is not None and (is_edit or mark_failed or mark_note_saved):
                _try_update_session(repo, session_key, _record_flags_only)
            return None

        loaded = load_all_notes(repo, target_paths=target_paths, include_shared=allow_shared)
        cache = FileCache(repo.root)
        items = select_for_paths(loaded.notes, repo, target_paths, cache=cache, focus_range=focus_range)

        text = None
        if session_key is not None:
            def _apply_post_tool(state: SessionState) -> str | None:
                _record_flags_only(state)
                newly_stale = {
                    ev.note.id
                    for ev in items
                    if ev.validity == "needs_check"
                    and state.shown_files.get(ev.note.id) != "needs_check"
                    and state.shown_brief.get(ev.note.id) != "needs_check"
                }
                to_show = filter_unshown(items, state.shown_files)
                rendered, included = render_context_text(
                    to_show,
                    target_paths,
                    max_items=3,
                    max_chars=800,
                    edited_warning=is_edit,
                    newly_stale_ids=newly_stale,
                    include_anchor=True,
                )
                mark_shown(included, state.shown_files)
                return rendered or None

            ok, text = _try_update_session(repo, session_key, _apply_post_tool)
            if not ok:
                text, _ = render_context_text(
                    items,
                    target_paths,
                    max_items=3,
                    max_chars=800,
                    edited_warning=is_edit,
                    include_anchor=True,
                )
        else:
            text, _ = render_context_text(
                items,
                target_paths,
                max_items=3,
                max_chars=800,
                edited_warning=is_edit,
                include_anchor=True,
            )

        if not text:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": text,
            }
        }

    if event_name == "Stop":
        if payload.get("stop_hook_active"):
            return None
        if session_key is None:
            return None

        def _check_stop(state: SessionState) -> str | None:
            if (
                state.edited_files
                and state.command_failed
                and not state.note_saved
                and not state.stop_reminded
            ):
                state.stop_reminded = True
                return _build_prefilled_stop_reason(state)
            return None

        ok, reason = _try_update_session(repo, session_key, _check_stop)
        if ok and reason:
            return {"decision": "block", "reason": reason}
        return None

    return None


def run_hook_stdin(client: str, *, user_level: bool = False) -> int:
    """Fail-open entry point reading hook JSON from stdin and writing JSON to stdout."""
    cwd_hint: Path | None = None
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        if isinstance(payload.get("cwd"), str) and payload["cwd"]:
            cwd_hint = Path(payload["cwd"])
        response = process_hook_payload(client, payload, user_level=user_level)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            sys.stdout.flush()
    except Exception as exc:
        _log_hook_error(cwd_hint, exc)
    return 0
