"""Fail-open Claude Code and Codex hook adapters."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from .anchor import FileCache
from .model import ValidationError
from .render import render_brief_text, render_context_text
from .repo import RepoInfo, discover_repo, normalize_repo_path
from .select import filter_unshown, mark_shown, select_for_brief, select_for_paths
from .store import SessionState, load_all_notes, prune_old_sessions, update_session_state

_NOTE_CMD_RE = re.compile(r"\bgit(?:[- ]ctx)\s+note\b")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update File|Add File|Delete File|Move to):\s+(.+?)\s*$", re.MULTILINE)
_LINE_SUFFIX_RE = re.compile(r"^(.+?):\d+(?:-\d+)?$")
# Match actual shell write operations, ignoring `->`, `> /dev/null`, and quoted `awk`/`grep` comparisons (M-3).
_SHELL_INPLACE_EDIT_RE = re.compile(r"\b(?:sed\s+-[a-zA-Z]*i|perl\s+-[a-zA-Z]*i|tee\b|apply_patch\b)")
_READONLY_CMD_RE = re.compile(r"^\s*(?:grep|egrep|fgrep|rg|ag|cat|head|tail|less|more|sed\s+-n|awk|git\s+(?:log|show|diff|grep|status))\b")
_STR_FAILURE_RE = re.compile(
    r"(?m)(?:^Process exited with code [1-9]\d*|^Exit code:?\s*[1-9]\d*|^exited with status [1-9]\d*|"
    r"^Command failed|^Traceback \(most recent call last\):|^FAILED\b)"
)

_CLAUDE_READ_TOOLS = frozenset({"Read"})
_CLAUDE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_SHELL_TOOLS = frozenset({"Bash", "shell", "shell_command", "exec_command"})
_MAX_HOOK_LOG_BYTES = 256 * 1024


def _log_hook_error(cwd: Path | None, exc: BaseException) -> None:
    try:
        import traceback

        repo = discover_repo(cwd)
        log_path = repo.private_ctx_dir / "hook.log"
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


def _extract_patch_paths(tool_input: Any) -> list[str]:
    """Extract target file paths from apply_patch payloads.

    Supports Codex 0.180 (`tool_input.command`), plus `input`, `patch`, `diff`, `content`,
    or raw string payloads, including `*** Move to:` rename targets.
    """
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


_MAX_SHELL_SCAN_CHARS = 8192
_MAX_SHELL_TOKENS = 200
_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||;|\n)")
_HEREDOC_START_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies so large inline files/scripts don't waste hook time (M4)."""
    if "<<" not in command:
        return command[:_MAX_SHELL_SCAN_CHARS]
    lines = command.split("\n")
    out: list[str] = []
    delim: str | None = None
    total = 0
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        m = _HEREDOC_START_RE.search(line)
        if m:
            delim = m.group(2)
        out.append(line)
        total += len(line) + 1
        if total >= _MAX_SHELL_SCAN_CHARS:
            break
    return "\n".join(out)[:_MAX_SHELL_SCAN_CHARS]


def _is_pure_readonly_command(command: str) -> bool:
    """True only if command is a single read-only command with no compound chains (L2)."""
    return bool(_READONLY_CMD_RE.search(command)) and not bool(_COMPOUND_OP_RE.search(command))
def _command_is_shell_edit(command: str) -> bool:
    """Detect genuine file-mutating shell commands without false-triggering on `grep '->'`, `> /dev/null`, or `awk '$1 > 5'`."""
    if _SHELL_INPLACE_EDIT_RE.search(command):
        return True
    # Strip single/double quoted literals before checking for unquoted file redirections (`>` / `>>`).
    unquoted = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", " ", command)
    for m in re.finditer(r"(?<![0-9<>=!-])>{1,2}\s*([^\s;&|]+)", unquoted):
        target = m.group(1)
        if target in ("/dev/null", "&1", "&2"):
            continue
        return True
    return False


def _response_indicates_failure(payload: dict[str, Any], command: str = "") -> bool:
    if payload.get("hook_event_name") == "PostToolUseFailure":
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
        # Never apply string heuristics to `git ctx note` or pure read-only search commands (M-2, L2).
        if _NOTE_CMD_RE.search(command) or _is_pure_readonly_command(command):
            return False
        for text_key in ("stderr", "stdout", "output"):
            tval = resp.get(text_key)
            if isinstance(tval, str) and _STR_FAILURE_RE.search(tval):
                return True
    elif isinstance(resp, str) and resp:
        if _NOTE_CMD_RE.search(command) or _is_pure_readonly_command(command):
            return False
        if _STR_FAILURE_RE.search(resp):
            return True
    return False


def _shell_tokens_with_cwd(command: str, initial_cwd: Path) -> list[tuple[str, Path]]:
    """Split shell pipelines/chains (|, ;, &&, ||, unquoted newlines), unwrap `bash -lc '...'`, track `cd`."""
    import shlex

    command = _strip_heredocs(command)
    m_wrap = re.match(r"^\s*(?:/usr/bin/|/bin/)?(?:ba|z)?sh\s+-[a-zA-Z]*c\s+(['\"])(.*)\1\s*$", command, re.DOTALL)
    if m_wrap:
        command = _strip_heredocs(m_wrap.group(2))

    cur_cwd = initial_cwd
    out: list[tuple[str, Path]] = []
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.whitespace = " \t\r"
        raw_tokens: list[str] = []
        for tok in lex:
            # Split unquoted tokens containing embedded newlines when shlex keeps them attached.
            if "\n" in tok and not (tok.startswith("'") or tok.startswith('"')):
                parts = tok.split("\n")
                for idx, part in enumerate(parts):
                    if part:
                        raw_tokens.append(part)
                    if idx < len(parts) - 1:
                        raw_tokens.append("\n")
            else:
                raw_tokens.append(tok)
            if len(raw_tokens) >= _MAX_SHELL_TOKENS * 2:
                break
    except ValueError:
        raw_tokens = re.split(r"[ \t\r]+", command)[: _MAX_SHELL_TOKENS * 2]

    segments: list[list[str]] = [[]]
    for tok in raw_tokens:
        if tok in ("|", "||", "&&", ";", "&", "\n"):
            if segments[-1]:
                segments.append([])
        else:
            segments[-1].append(tok)

    for seg in segments:
        if not seg:
            continue
        if seg[0] == "cd" and len(seg) >= 2:
            target = seg[1]
            if not any(len(part.encode("utf-8", errors="ignore")) > 255 for part in target.split("/")):
                try:
                    cand = (cur_cwd / target).resolve() if not Path(target).is_absolute() else Path(target).resolve()
                    if cand.is_dir():
                        cur_cwd = cand
                except (OSError, ValueError):
                    pass
            continue
        for tok in seg:
            out.append((tok, cur_cwd))
            if len(out) >= _MAX_SHELL_TOKENS:
                return out
    return out


def extract_existing_repo_paths_from_shell(command: str, repo_root: Path, cwd: Path) -> list[str]:
    """Best-effort extraction of existing repository file paths mentioned in a shell command.

    Handles pipes, chains, unquoted newlines, `cd <dir>`, `bash -lc '...'`, non-recursive globs,
    strips heredoc bodies, caps tokens at 200, and skips `**` globs to keep hooks fast (M4, M5).
    """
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

        # Expand strictly non-recursive globs (skip `**` so large trees are never walked, M4).
        if ("*" in tok or "?" in tok) and not tok.startswith("/"):
            if "**" in tok:
                continue
            try:
                count = 0
                for match in seg_cwd.glob(tok):
                    if match.is_file():
                        rel = normalize_repo_path(repo_root, str(match), cwd=seg_cwd)
                        if rel not in seen:
                            seen.add(rel)
                            found.append(rel)
                        count += 1
                        if count >= 5:
                            break
            except (ValidationError, OSError, ValueError):
                pass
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
        except ValidationError:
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


def process_hook_payload(client: str, payload: dict[str, Any], default_cwd: Path | None = None) -> dict[str, Any] | None:
    """Process one parsed hook JSON payload and return an optional JSON response object."""
    cwd_raw = payload.get("cwd")
    cwd = Path(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else (default_cwd or Path.cwd())
    repo = discover_repo(cwd)

    event_name = payload.get("hook_event_name") or payload.get("event") or ""
    if not isinstance(event_name, str) or not event_name:
        return None

    session_key = _session_key_from_payload(payload)

    if event_name == "SessionStart":
        prune_old_sessions(repo)
        source = payload.get("source")
        loaded = load_all_notes(repo)
        cache = FileCache(repo.root)
        items = select_for_brief(loaded.notes, repo, stale_only=False, cache=cache)
        empty_hint = len(loaded.notes) == 0

        if session_key is not None:
            def _apply_start(state: SessionState) -> str | None:
                if source == "compact":
                    state.shown_brief.clear()
                    state.shown_files.clear()
                to_show = filter_unshown(items, state.shown_brief)
                if not to_show and not empty_hint:
                    return None
                text, included = render_brief_text(
                    to_show,
                    repo,
                    max_chars=1200,
                    empty_hint=empty_hint,
                )
                mark_shown(included, state.shown_brief)
                return text

            _, text = update_session_state(repo, session_key, _apply_start)
        else:
            if not items and not empty_hint:
                return None
            text, _ = render_brief_text(items, repo, max_chars=1200, empty_hint=empty_hint)

        if not text:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": text,
            }
        }

    if event_name == "PostToolUseFailure":
        tool_name = str(payload.get("tool_name") or "")
        if session_key is not None and tool_name in _SHELL_TOOLS:
            def _mark_fail(state: SessionState) -> None:
                state.command_failed = True

            update_session_state(repo, session_key, _mark_fail)
        return None

    if event_name == "PostToolUse":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input")
        is_edit = False
        mark_failed = False
        mark_note_saved = False
        target_paths: list[str] = []

        if tool_name in _CLAUDE_READ_TOOLS:
            target_paths = _normalize_valid_paths(_extract_claude_paths(tool_input), repo, cwd)
        elif tool_name in _CLAUDE_EDIT_TOOLS:
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_claude_paths(tool_input), repo, cwd)
        elif tool_name == "apply_patch":
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_patch_paths(tool_input), repo, cwd)
        elif tool_name in _SHELL_TOOLS:
            cmd = _extract_shell_command(tool_input)
            failed = _response_indicates_failure(payload, command=cmd)
            if failed:
                mark_failed = True
            elif _NOTE_CMD_RE.search(cmd):
                mark_note_saved = True

            # Handle apply_patch passed inside shell command, or regular shell file access/edits.
            patch_paths = _extract_patch_paths(tool_input)
            if patch_paths:
                is_edit = True
                target_paths = _normalize_valid_paths(patch_paths, repo, cwd)
            elif not _NOTE_CMD_RE.search(cmd):
                if _command_is_shell_edit(cmd):
                    is_edit = True
                target_paths = extract_existing_repo_paths_from_shell(cmd, repo.root, cwd)

        if not target_paths:
            if session_key is not None and (is_edit or mark_failed or mark_note_saved):
                def _mark_flags(state: SessionState) -> None:
                    if is_edit:
                        state.edited_files = True
                    if mark_failed:
                        state.command_failed = True
                    if mark_note_saved:
                        state.note_saved = True

                update_session_state(repo, session_key, _mark_flags)
            return None

        loaded = load_all_notes(repo, target_paths=target_paths)
        cache = FileCache(repo.root)
        items = select_for_paths(loaded.notes, repo, target_paths, cache=cache)

        if session_key is not None:
            def _apply_post_tool(state: SessionState) -> str | None:
                if is_edit:
                    state.edited_files = True
                if mark_failed:
                    state.command_failed = True
                if mark_note_saved:
                    state.note_saved = True

                # Only emit "you just changed code" for notes that were NOT already known stale.
                newly_stale = {
                    ev.note.id
                    for ev in items
                    if ev.validity == "needs_check"
                    and state.shown_files.get(ev.note.id) != "needs_check"
                    and state.shown_brief.get(ev.note.id) != "needs_check"
                }
                to_show = filter_unshown(items, state.shown_files)
                text, included = render_context_text(
                    to_show,
                    target_paths,
                    max_items=3,
                    max_chars=800,
                    edited_warning=is_edit,
                    newly_stale_ids=newly_stale,
                )
                mark_shown(included, state.shown_files)
                return text or None

            text = update_session_state(repo, session_key, _apply_post_tool)[1]
        else:
            text, _ = render_context_text(
                items,
                target_paths,
                max_items=3,
                max_chars=800,
                edited_warning=is_edit,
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

        def _check_stop(state: SessionState) -> bool:
            if (
                state.edited_files
                and state.command_failed
                and not state.note_saved
                and not state.stop_reminded
            ):
                state.stop_reminded = True
                return True
            return False

        _, should_remind = update_session_state(repo, session_key, _check_stop)
        if should_remind:
            return {
                "decision": "block",
                "reason": (
                    "git-ctx: You edited files and hit a command failure without recording a note. "
                    'If you learned a non-obvious dead end, decision, or howto, save it with '
                    '`git ctx note <kind> "<text>" --why "<reason>" --at <file:start-end>` '
                    "(saving nothing is completely fine if nothing is worth keeping)."
                ),
            }
        return None

    return None


def run_hook_stdin(client: str) -> int:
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
        response = process_hook_payload(client, payload)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except Exception as exc:
        _log_hook_error(cwd_hint, exc)
    return 0
