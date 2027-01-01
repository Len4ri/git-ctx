"""Fail-open hook adapters for Claude Code, Codex, Antigravity, Cursor, and Gemini CLI."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

from .anchor import FileCache
from .model import CtxError, ValidationError
from .render import render_brief_text, render_context_text, sanitize_text
from .repo import RepoInfo, _resolve_preserving_nonexistent, assert_safe_private_dir, discover_repo, normalize_repo_path
from .select import filter_unshown, mark_shown, select_for_brief_with_meta, select_for_paths
from .store import (
    SessionState,
    load_all_notes,
    prune_old_sessions,
    redact_secrets,
    repo_trusts_shared_notes,
    update_session_state,
)

HOOK_CLIENTS = ("claude", "codex", "antigravity", "cursor", "gemini")

_NOTE_CMD_RE = re.compile(r"\bgit(?:[- ]ctx)\s+note\b")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update File|Add File|Delete File|Move to):\s+(.+?)\s*$", re.MULTILINE)
_LINE_SUFFIX_RE = re.compile(r"^(.+?):\d+(?:-\d+)?$")
_SHELL_INPLACE_EDIT_RE = re.compile(
    r"\b(?:sed\s+(?:-[a-zA-Z]*i|--in-place\b|-E\s+-[a-zA-Z]*i)|perl\s+-[a-zA-Z]*i|tee\b|mv\b|apply_patch\b)"
)
_READONLY_CMD_RE = re.compile(
    r"^\s*(?:grep|egrep|fgrep|rg|ag|cat|head|tail|less|more|sed\s+-n|awk|git\s+(?:log|show|diff|grep|status))\b"
)
_EXPLICIT_EXIT_ZERO_RE = re.compile(r"(?im)(?:^Process exited with code 0\b|^Exit code:?\s*0\b|^exited with status 0\b)")
_EXPLICIT_EXIT_FAIL_RE = re.compile(
    r"(?im)(?:^Process exited with code [1-9]\d*|^Exit code:?\s*[1-9]\d*|^exited with status [1-9]\d*)"
)
_STR_FAILURE_RE = re.compile(
    r"(?im)(?:^Process exited with code [1-9]\d*|^Exit code:?\s*[1-9]\d*|^exited with status [1-9]\d*|"
    r"^Command failed|^Traceback \(most recent call last\):|^FAILED\b)"
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=.*$", re.DOTALL)
_SHELL_WRAPPER_KEYWORDS = frozenset({
    "do", "then", "else", "elif", "if", "while", "until", "time", "env", "sudo", "xargs", "command", "exec", "nohup",
})
_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||\||&|;|\n)")
_HEREDOC_START_RE = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z0-9_.-]+)\1")
_QUOTED_STR_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")

_READ_TOOLS = frozenset({"Read", "read_file", "view_file", "readFile", "ReadFile"})
_EDIT_TOOLS = frozenset({
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "edit_file",
    "write_file",
    "replace",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "StrReplace",
    "EditFile",
    "WriteFile",
})
_SHELL_TOOLS = frozenset({"Bash", "shell", "shell_command", "exec_command", "run_command", "run_shell_command", "Shell"})
_BOILERPLATE_CMDS = frozenset({"cd", "pushd", "popd", "export", "unset", "source", ".", "set", "ulimit", "umask", "true"})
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


def _extract_tool_paths(tool_input: Any) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    paths: list[str] = []
    for key in ("file_path", "path", "Path", "AbsolutePath", "TargetFile", "notebook_path", "filePath"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                for key in ("file_path", "path", "Path"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        paths.append(val.strip())
    return paths


def _extract_read_focus_range(tool_input: Any) -> tuple[int, int] | None:
    """Extract (start_line, end_line) from Read/read_file/view_file range parameters."""
    if not isinstance(tool_input, dict):
        return None
    # Claude Read / Gemini CLI: offset + limit
    offset = tool_input.get("offset")
    limit = tool_input.get("limit")
    if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 1:
        span = limit if (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1) else 200
        return (offset, offset + span - 1)
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1:
        return (1, limit)
    # Antigravity (StartLine/EndLine) and Gemini CLI (start_line/end_line)
    for sk, ek in (("StartLine", "EndLine"), ("start_line", "end_line")):
        start_line = tool_input.get(sk)
        end_line = tool_input.get(ek)
        if isinstance(start_line, int) and not isinstance(start_line, bool) and start_line >= 1:
            if isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= start_line:
                return (start_line, end_line)
            return (start_line, start_line + 200)
        if isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= 1:
            return (1, end_line)
    return None


def _extract_patch_paths(tool_input: Any) -> list[str]:
    text = ""
    if isinstance(tool_input, str):
        text = tool_input
    elif isinstance(tool_input, dict):
        for key in ("command", "CommandLine", "input", "patch", "diff", "content"):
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
        for key in ("command", "cmd", "CommandLine"):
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
        if ch == "(" and i + 1 < n and command[i + 1] == "(":
            # Consume arithmetic `(( ... ))` or `$(( ... ))` as one token so `<`/`>`/`<<` aren't treated as redirects.
            prefix = "$" if (not quoted and buf == ["$"]) else ""
            if prefix:
                buf.clear()
            else:
                _flush()
            end_idx = command.find("))", i + 2)
            if end_idx != -1:
                tokens.append((prefix + command[i : end_idx + 2], False))
                i = end_idx + 2
                continue
        if ch in ("|", "&", ";", "(", ")", "<", ">"):
            # Drop unquoted FD numbers directly attached to `<` or `>` (e.g. `2>/dev/null`, `2>&1`; B2).
            if ch in ("<", ">") and buf and not quoted and "".join(buf).isdigit():
                buf.clear()
            else:
                _flush()
            if ch == ">" and i + 1 < n and command[i + 1] == "|":
                tokens.append((">|", False))
                i += 2
            elif ch in ("|", "&", "<", ">") and i + 1 < n and command[i + 1] == ch:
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


def _shell_segments_with_cwd(command: str, initial_cwd: Path) -> list[tuple[list[tuple[str, bool]], Path | None]]:
    """Split shell command into per-segment token lists with accurate cd/pushd/popd/subshell cwd tracking (H2)."""
    unwrapped = _unwrap_shell_wrapper(command)
    cleaned = _strip_heredocs(unwrapped)
    raw_tokens = _tokenize_shell_preserving_quotes(cleaned)

    cur_cwd: Path | None = initial_cwd
    cwd_stack: list[Path | None] = []
    dir_stack: list[Path | None] = []
    segments: list[tuple[list[tuple[str, bool]], Path | None]] = []
    cur_seg: list[tuple[str, bool]] = []

    def _resolve_cd_target(target: str) -> Path | None:
        if not target or target.startswith("~") or "$" in target or "`" in target or "*" in target or "?" in target:
            return None
        if any(len(part.encode("utf-8", errors="ignore")) > 255 for part in target.split("/")):
            return None
        try:
            if Path(target).is_absolute():
                cand = Path(target).resolve()
            elif cur_cwd is not None:
                cand = (cur_cwd / target).resolve()
            else:
                return None
            return cand if cand.is_dir() else None
        except (OSError, ValueError):
            return None

    def _flush_seg() -> None:
        nonlocal cur_cwd
        if not cur_seg:
            return
        head_idx = 0
        while head_idx < len(cur_seg) and not cur_seg[head_idx][1] and cur_seg[head_idx][0] in (
            "if", "elif", "then", "else", "do", "{",
        ):
            head_idx += 1
        if head_idx < len(cur_seg):
            head_tok, head_q = cur_seg[head_idx]
            if not head_q and head_tok in ("cd", "pushd"):
                if head_tok == "pushd":
                    dir_stack.append(cur_cwd)
                if head_idx + 1 < len(cur_seg):
                    # Track cd/pushd strictly: if target is dynamic/unknown (e.g. `cd $(mktemp -d)`), cwd becomes None.
                    cur_cwd = _resolve_cd_target(cur_seg[head_idx + 1][0])
                else:
                    # Bare `cd` goes to $HOME (outside repo unless repo is $HOME).
                    cur_cwd = Path.home().resolve()
                cur_seg.clear()
                return
            if not head_q and head_tok == "popd":
                cur_cwd = dir_stack.pop() if dir_stack else None
                cur_seg.clear()
                return
        segments.append((list(cur_seg), cur_cwd))
        cur_seg.clear()

    for tok, is_q in raw_tokens:
        if not is_q and tok == "(":
            _flush_seg()
            cwd_stack.append(cur_cwd)
        elif not is_q and tok == ")":
            _flush_seg()
            if cwd_stack:
                cur_cwd = cwd_stack.pop()
        elif not is_q and tok in ("|", "||", "&&", ";", "&", "\n"):
            _flush_seg()
        else:
            cur_seg.append((tok, is_q))
    _flush_seg()
    return segments


def _extract_shell_edit_targets(command: str, repo_root: Path, cwd: Path) -> list[str]:
    """Return repo-relative paths actually written/mutated by a shell command (ignoring /tmp, /dev/null, etc.)."""
    if not command or not command.strip():
        return []

    root_resolved = repo_root.resolve()
    edited: list[str] = []
    seen: set[str] = set()

    def _add_if_in_repo(raw_target: str, seg_cwd: Path | None, *, require_existing: bool = False) -> None:
        tok = raw_target.strip().strip("'\"")
        if (
            not tok
            or tok in ("/dev/null", "-", ".", "..")
            or tok.startswith(("&", "~"))
            or "$" in tok
            or "`" in tok
            or len(tok) > 1024
        ):
            return
        if any(len(part.encode("utf-8", errors="ignore")) > 255 for part in tok.replace("\\", "/").split("/")):
            return
        # Resolve relative paths strictly against seg_cwd (never fall back to repo_root when seg_cwd is outside/unknown; H2).
        try:
            p = Path(tok)
            if p.is_absolute():
                full = p
            elif seg_cwd is not None:
                full = seg_cwd / p
            else:
                return
            resolved = _resolve_preserving_nonexistent(full)
            rel_path = resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            return
        rel = rel_path.as_posix()
        if not rel or rel == "." or rel == ".git" or rel.startswith(".git/"):
            return
        if require_existing and not (root_resolved / rel).is_file():
            return
        if rel not in seen:
            seen.add(rel)
            edited.append(rel)

    def _add_glob_or_file(raw_target: str, seg_cwd: Path | None, *, require_existing: bool = False) -> None:
        if ("*" in raw_target or "?" in raw_target) and seg_cwd is not None and not raw_target.startswith(("/", "~", "$")):
            for match in _bounded_glob_files(seg_cwd, raw_target):
                _add_if_in_repo(str(match), seg_cwd, require_existing=require_existing)
        else:
            _add_if_in_repo(raw_target, seg_cwd, require_existing=require_existing)

    _cond_prefix = ("if", "elif", "while", "until", "then", "else", "do", "{", "!")
    for seg, seg_cwd in _shell_segments_with_cwd(command, cwd):
        # Skip `>` only when the command word itself (after shell keywords/negation) is `[[`, `[`, or `test`.
        head = next(((t, q) for t, q in seg if q or t not in _cond_prefix), ("", False))
        is_cond = not head[1] and head[0] in ("[[", "[", "test")

        # 1. Output redirections (`>`, `>>`, `>|`) targeting a file inside repo_root.
        cmd_tokens: list[tuple[str, bool]] = []
        i = 0
        while i < len(seg):
            tok, is_q = seg[i]
            if not is_cond and not is_q and tok in (">", ">>", ">|"):
                # Skip fd duplications like `>&1` where next token is `&` or starts with `&`.
                nxt_idx = i + 1
                if nxt_idx < len(seg):
                    nxt, nxt_q = seg[nxt_idx]
                    if nxt_q or nxt not in ("&", "|", "<", ">", ">>", ">|", "<<", "<<<"):
                        if not nxt.startswith("&"):
                            _add_if_in_repo(nxt, seg_cwd)
                        i = nxt_idx + 1
                        continue
                i += 1
                continue
            if not is_cond and not is_q and tok in ("<", "<<", "<<<"):
                i += 2 if i + 1 < len(seg) else 1
                continue
            cmd_tokens.append((tok, is_q))
            i += 1

        # Strip leading shell keywords/wrappers (`do`, `then`, `sudo`, `xargs`, `env`, etc.) and env assignments (H1/M2).
        idx = 0
        while idx < len(cmd_tokens):
            t, q = cmd_tokens[idx]
            if _ENV_ASSIGN_RE.match(t):
                idx += 1
                continue
            if not q and t in _SHELL_WRAPPER_KEYWORDS:
                idx += 1
                # Skip short flags belonging to wrapper commands like `sudo -u root` or `xargs -0`.
                while idx < len(cmd_tokens) and not cmd_tokens[idx][1] and cmd_tokens[idx][0].startswith("-"):
                    flag = cmd_tokens[idx][0]
                    idx += 1
                    if t in ("sudo", "xargs") and flag in ("-u", "-g", "-n", "-I", "-P", "-L") and idx < len(cmd_tokens):
                        idx += 1
                continue
            break

        args = cmd_tokens[idx:]
        if not args:
            continue

        prog = Path(args[0][0]).name if "/" in args[0][0] else args[0][0]
        rest = args[1:]

        if prog == "tee":
            for t, _ in rest:
                if not t.startswith("-"):
                    _add_if_in_repo(t, seg_cwd)
        elif prog == "mv":
            non_flags = [t for t, _ in rest if not t.startswith("-")]
            for t in non_flags:
                _add_if_in_repo(t, seg_cwd)
        elif prog == "cp":
            # Handle `cp -t <dst> <src>...` vs `cp <src>... <dst>`.
            target_dir: str | None = None
            non_flags: list[str] = []
            j = 0
            while j < len(rest):
                t, _ = rest[j]
                if t == "-t" and j + 1 < len(rest):
                    target_dir = rest[j + 1][0]
                    j += 2
                    continue
                if t.startswith("--target-directory="):
                    target_dir = t.split("=", 1)[1]
                    j += 1
                    continue
                if not t.startswith("-"):
                    non_flags.append(t)
                j += 1
            if target_dir is not None:
                for src in non_flags:
                    _add_if_in_repo(str(Path(target_dir) / Path(src).name), seg_cwd)
            elif len(non_flags) >= 2:
                dst = non_flags[-1]
                dst_path = (seg_cwd / dst) if (seg_cwd is not None and not Path(dst).is_absolute()) else Path(dst)
                if dst.endswith("/") or (seg_cwd is not None and dst_path.is_dir()):
                    for src in non_flags[:-1]:
                        _add_if_in_repo(str(Path(dst) / Path(src).name), seg_cwd)
                else:
                    _add_if_in_repo(dst, seg_cwd)
        elif prog == "sed":
            has_inplace = any(
                (not q) and (t == "--in-place" or t.startswith("--in-place=") or re.match(r"^-[a-zA-Z]*i", t))
                for t, q in rest
            )
            if has_inplace:
                for t, _ in rest:
                    if not t.startswith("-"):
                        _add_glob_or_file(t, seg_cwd, require_existing=True)
        elif prog == "perl":
            # Lowercase `-i` / `-pi` only (never match uppercase `-Ilib` include flag!).
            has_inplace = any((not q) and re.match(r"^-[a-z]*i", t) for t, q in rest)
            if has_inplace:
                for t, _ in rest:
                    if not t.startswith("-"):
                        _add_glob_or_file(t, seg_cwd, require_existing=True)
        elif prog == "git":
            # Support `git [-C <dir>] mv|rm ...`.
            g_cwd = seg_cwd
            g_idx = 0
            while g_idx < len(rest):
                t, _ = rest[g_idx]
                if t == "-C" and g_idx + 1 < len(rest):
                    c_target = rest[g_idx + 1][0]
                    try:
                        g_cwd = (g_cwd / c_target).resolve() if (g_cwd and not Path(c_target).is_absolute()) else Path(c_target).resolve()
                    except (OSError, ValueError):
                        g_cwd = None
                    g_idx += 2
                    continue
                if t.startswith("-"):
                    g_idx += 1
                    continue
                break
            if g_idx < len(rest) and rest[g_idx][0] in ("mv", "rm"):
                for t, _ in rest[g_idx + 1 :]:
                    if not t.startswith("-"):
                        _add_if_in_repo(t, g_cwd)

    return edited


def _command_is_shell_edit(
    command: str,
    repo_root: Path | None = None,
    cwd: Path | None = None,
) -> bool:
    """Detect file-mutating shell commands; when repo_root is provided, ignore writes outside the repo (e.g. /tmp)."""
    if repo_root is not None:
        return bool(_extract_shell_edit_targets(command, repo_root, cwd or repo_root))
    stripped = _strip_heredocs(_unwrap_shell_wrapper(command))
    unquoted = _QUOTED_STR_RE.sub(" ", stripped)
    if _SHELL_INPLACE_EDIT_RE.search(unquoted):
        return True
    for m in re.finditer(r"(?<![0-9<>=!-])>{1,2}\s*([^\s;&|]+)", unquoted):
        target = m.group(1)
        if target in ("/dev/null", "&1", "&2") or target.startswith(("/tmp/", "/var/tmp/")):
            continue
        return True
    return False


def _response_indicates_failure(payload: dict[str, Any], *, client: str = "", command: str = "") -> bool:
    event = payload.get("hook_event_name") or payload.get("hookEventName") or ""
    if event in ("PostToolUseFailure", "postToolUseFailure"):
        return True
    if payload.get("is_error") is True or payload.get("error"):
        return True
    for key in ("exit_code", "exitCode", "returncode"):
        val = payload.get(key)
        if isinstance(val, int) and val != 0:
            return True

    resp = payload.get("tool_response")
    if resp is None:
        resp = payload.get("tool_output")
    if resp is None:
        resp = payload.get("result")

    # Cursor may serialize tool_output as a JSON string containing exitCode/error (M1).
    if isinstance(resp, str) and resp.lstrip().startswith("{"):
        try:
            parsed_resp = json.loads(resp)
            if isinstance(parsed_resp, dict):
                resp = parsed_resp
        except Exception:
            pass

    if isinstance(resp, dict):
        for key in ("exit_code", "exitCode", "returncode", "code"):
            val = resp.get(key)
            if isinstance(val, int) and val != 0:
                return True
        if resp.get("is_error") is True or resp.get("interrupted") is True:
            return True
        if client == "claude" and event == "PostToolUse":
            return False
        text_blobs: list[str] = [
            resp.get(k) for k in ("stderr", "stdout", "output", "error") if isinstance(resp.get(k), str)
        ]
        # Gemini CLI puts `Exit Code: 1` inside tool_response.llmContent (str or list of parts; M1).
        llm_content = resp.get("llmContent")
        if isinstance(llm_content, str):
            text_blobs.append(llm_content)
        elif isinstance(llm_content, list):
            for part in llm_content:
                if isinstance(part, str):
                    text_blobs.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    text_blobs.append(part["text"])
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


def _shell_tokens_with_cwd(command: str, initial_cwd: Path) -> list[tuple[str, Path]]:
    """Flatten shell segments into (token, seg_cwd) pairs while preserving subshell cwd scope."""
    out: list[tuple[str, Path]] = []
    for seg, seg_cwd in _shell_segments_with_cwd(command, initial_cwd):
        effective_cwd = seg_cwd if seg_cwd is not None else initial_cwd
        for tok, is_q in seg:
            if not is_q and tok in ("<", ">", ">>", ">|", "<<", "<<<"):
                continue
            if is_q and "\n" in tok:
                continue
            out.append((tok, effective_cwd))
            if len(out) >= _MAX_SHELL_TOKENS:
                return out
    return out


def _bounded_glob_files(
    base_dir: Path,
    pattern: str,
    max_matches: int = 5,
    max_visited: int = _MAX_GLOB_VISITED,
) -> list[Path]:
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


def _cwd_from_payload(payload: dict[str, Any], default_cwd: Path | None) -> Path:
    cwd_raw = payload.get("cwd")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        return Path(cwd_raw)
    for list_key in ("workspacePaths", "workspace_roots"):
        ws = payload.get(list_key)
        if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
            return Path(ws[0])
    gemini_dir = os.environ.get("GEMINI_PROJECT_DIR") or os.environ.get("GEMINI_CWD")
    if gemini_dir:
        return Path(gemini_dir)
    return default_cwd or Path.cwd()


def _session_key_from_payload(payload: dict[str, Any]) -> str | None:
    sid: str | None = None
    for key in ("session_id", "conversationId", "conversation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            sid = val.strip()
            break
    if not sid:
        env_sid = os.environ.get("GEMINI_SESSION_ID")
        if env_sid and env_sid.strip():
            sid = env_sid.strip()
    if not sid:
        return None
    for agent_field in ("agent_id", "subagent_id"):
        aid = payload.get(agent_field)
        if isinstance(aid, str) and aid.strip():
            return f"{sid}:{aid.strip()}"
    return sid


def _repo_has_project_hooks(repo: RepoInfo, client: str) -> bool:
    """Check whether project-level hooks for `client` exist so `--user` hooks don't double-fire."""
    from .install import _is_git_ctx_hook_cmd

    if client == "claude":
        candidates = (".claude/settings.local.json", ".claude/settings.json")
    elif client == "gemini":
        candidates = (".gemini/settings.json",)
    elif client == "cursor":
        candidates = (".cursor/hooks.json",)
    elif client == "antigravity":
        candidates = (".agents/hooks.json", ".agent/hooks.json")
    else:
        return False

    for rel in candidates:
        p = repo.root / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if client == "antigravity":
            for spec_val in data.values():
                if not isinstance(spec_val, dict) or spec_val.get("enabled", True) is False:
                    continue
                for ev_entries in spec_val.values():
                    if not isinstance(ev_entries, list):
                        continue
                    for entry in ev_entries:
                        if _is_git_ctx_hook_cmd(entry, "antigravity"):
                            return True
                        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                            if any(_is_git_ctx_hook_cmd(h, "antigravity") for h in entry["hooks"]):
                                return True
            continue
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            continue
        for entries in hooks.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if _is_git_ctx_hook_cmd(entry, client):
                    return True
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    if any(_is_git_ctx_hook_cmd(h, client) for h in entry["hooks"]):
                        return True
    return False


def _repo_has_project_claude_hooks(repo: RepoInfo) -> bool:
    return _repo_has_project_hooks(repo, "claude")


def _summarize_safe_command(cmd: str) -> str | None:
    """Extract program + first safe arg of the real command, skipping leading `cd`/`export` boilerplate."""
    if not cmd or not cmd.strip():
        return None
    unwrapped = _unwrap_shell_wrapper(cmd)
    tokens = _tokenize_shell_preserving_quotes(unwrapped)

    segments: list[list[tuple[str, bool]]] = []
    cur: list[tuple[str, bool]] = []
    for tok, is_q in tokens:
        if not is_q and tok in ("|", "||", "&&", ";", "&", "\n", "(", ")"):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append((tok, is_q))
    if cur:
        segments.append(cur)

    def _seg_summary(seg: list[tuple[str, bool]]) -> tuple[str | None, list[str]]:
        parts: list[str] = []
        i = 0
        while i < len(seg):
            tok, is_q = seg[i]
            if not is_q and tok in ("<", ">", ">>", ">|", "<<", "<<<"):
                i += 2 if i + 1 < len(seg) else 1
                continue
            if not parts and _ENV_ASSIGN_RE.match(tok):
                i += 1
                continue
            if len(parts) == 0:
                parts.append(tok)
            elif len(parts) == 1:
                low = tok.lower()
                if tok.startswith("-") or "=" in tok or "://" in tok or any(
                    k in low for k in ("pass", "token", "secret", "key", "auth", "bearer")
                ):
                    break
                parts.append(tok)
                break
            i += 1
        prog = (Path(parts[0]).name if "/" in parts[0] else parts[0]) if parts else None
        return prog, parts

    fallback_parts: list[str] | None = None
    chosen_parts: list[str] | None = None
    for seg in segments:
        prog, parts = _seg_summary(seg)
        if not parts:
            continue
        if fallback_parts is None:
            fallback_parts = parts
        if prog and prog not in _BOILERPLATE_CMDS:
            chosen_parts = parts
            break

    final_parts = chosen_parts or fallback_parts
    if not final_parts:
        return None
    joined = " ".join(final_parts)[:256]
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


def _format_context_response(client: str, event_name: str, text: str) -> dict[str, Any]:
    if client == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    if client == "cursor":
        return {"additional_context": text}
    if client == "gemini":
        return {"hookSpecificOutput": {"additionalContext": text}}
    return {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": text,
        }
    }


def _format_stop_response(client: str, reason: str) -> dict[str, Any]:
    if client == "antigravity":
        return {"decision": "continue", "reason": reason}
    if client == "cursor":
        return {"followup_message": reason}
    if client == "gemini":
        return {"decision": "deny", "reason": reason}
    return {"decision": "block", "reason": reason}


def _extract_tool_name_and_input(client: str, payload: dict[str, Any]) -> tuple[str, Any]:
    if client == "antigravity" and isinstance(payload.get("toolCall"), dict):
        tc = payload["toolCall"]
        return str(tc.get("name") or ""), tc.get("args")
    return str(payload.get("tool_name") or ""), payload.get("tool_input")


def process_hook_payload(
    client: str,
    payload: dict[str, Any],
    default_cwd: Path | None = None,
    *,
    user_level: bool = False,
) -> dict[str, Any] | None:
    """Process one parsed hook JSON payload and return an optional JSON response object."""
    cwd = _cwd_from_payload(payload, default_cwd)
    repo = discover_repo(cwd)

    if user_level and _repo_has_project_hooks(repo, client):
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

    event_name = payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event") or ""
    if not isinstance(event_name, str) or not event_name:
        return None

    session_key = _session_key_from_payload(payload)

    # --- Antigravity PreInvocation: drain any notes queued by PostToolUse ---
    if client == "antigravity" and event_name == "PreInvocation":
        if session_key is None:
            return None

        def _drain_pending(state: SessionState) -> list[str]:
            if not state.pending_inject:
                return []
            drained = list(state.pending_inject)
            state.pending_inject.clear()
            return drained

        ok, drained = _try_update_session(repo, session_key, _drain_pending)
        if ok and drained:
            return _format_context_response(client, event_name, "\n\n".join(drained))
        return None

    # --- SessionStart / sessionStart ---
    if event_name in ("SessionStart", "sessionStart"):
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
                if source in ("compact", "clear"):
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
        return _format_context_response(client, event_name, text)

    # --- PreToolUse (Claude Code only; Cursor delivers via postToolUse so notes are never lost or overriding permissions; H3) ---
    if event_name == "PreToolUse" and client == "claude":
        tool_name, tool_input = _extract_tool_name_and_input(client, payload)
        if tool_name not in _EDIT_TOOLS:
            return None
        target_paths = _normalize_valid_paths(_extract_tool_paths(tool_input), repo, cwd)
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
        return _format_context_response(client, event_name, text)

    # --- PostToolUseFailure / postToolUseFailure (Claude Code & Cursor; M1) ---
    if event_name in ("PostToolUseFailure", "postToolUseFailure"):
        tool_name, tool_input = _extract_tool_name_and_input(client, payload)
        if session_key is not None and tool_name in _SHELL_TOOLS:
            cmd = _extract_shell_command(tool_input)
            safe_cmd = _summarize_safe_command(cmd)

            def _mark_fail(state: SessionState) -> None:
                state.command_failed = True
                if safe_cmd:
                    state.last_failed_cmd = safe_cmd

            _try_update_session(repo, session_key, _mark_fail)
        return None

    # --- Cursor afterFileEdit (observational edit tracking) ---
    if event_name == "afterFileEdit":
        raw_fp = payload.get("file_path")
        edit_paths = _normalize_valid_paths([raw_fp], repo, cwd) if isinstance(raw_fp, str) and raw_fp.strip() else []
        if session_key is not None and edit_paths:
            def _mark_cursor_edit(state: SessionState) -> None:
                state.edited_files = True
                for p in edit_paths:
                    if p not in state.last_edited_paths:
                        state.last_edited_paths = ([p] + state.last_edited_paths)[:3]

            _try_update_session(repo, session_key, _mark_cursor_edit)
        return None

    # --- PostToolUse / postToolUse / AfterTool ---
    if event_name in ("PostToolUse", "postToolUse", "AfterTool"):
        tool_name, tool_input = _extract_tool_name_and_input(client, payload)
        is_edit = False
        mark_failed = False
        mark_note_saved = False
        failed_cmd_snippet: str | None = None
        target_paths: list[str] = []
        edited_paths: list[str] = []
        focus_range: tuple[int, int] | None = None

        if tool_name in _READ_TOOLS:
            target_paths = _normalize_valid_paths(_extract_tool_paths(tool_input), repo, cwd)
            focus_range = _extract_read_focus_range(tool_input)
        elif tool_name in _EDIT_TOOLS:
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_tool_paths(tool_input), repo, cwd)
            edited_paths = list(target_paths)
        elif tool_name == "apply_patch":
            is_edit = True
            target_paths = _normalize_valid_paths(_extract_patch_paths(tool_input), repo, cwd)
            edited_paths = list(target_paths)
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
                edited_paths = list(target_paths)
            elif not _NOTE_CMD_RE.search(cmd):
                edited_paths = _extract_shell_edit_targets(cmd, repo.root, cwd)
                is_edit = bool(edited_paths)
                target_paths = extract_existing_repo_paths_from_shell(cmd, repo.root, cwd)
                for ep in edited_paths:
                    if ep not in target_paths and (repo.root / ep).is_file():
                        target_paths.append(ep)

        def _record_flags_only(state: SessionState) -> None:
            if is_edit:
                state.edited_files = True
                for p in edited_paths or target_paths:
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
                if rendered and client == "antigravity":
                    # Antigravity PostToolUse only supports overwriteResult; queue for PreInvocation.
                    state.pending_inject = (state.pending_inject + [rendered])[-2:]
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

        if client == "antigravity":
            return None
        if not text:
            return None
        return _format_context_response(client, event_name, text)

    # --- Stop / stop / AfterAgent ---
    if event_name in ("Stop", "stop", "AfterAgent"):
        if payload.get("stop_hook_active") or payload.get("continuationActive"):
            return None
        if client == "antigravity":
            tr = payload.get("terminationReason")
            if isinstance(tr, str) and tr and tr != "NO_TOOL_CALL":
                return None
        if client == "cursor":
            st = payload.get("status")
            if isinstance(st, str) and st and st != "completed":
                return None
            lc = payload.get("loop_count")
            if isinstance(lc, int) and lc > 0:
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
            return _format_stop_response(client, reason)
        return None

    return None


def run_hook_stdin(client: str, *, user_level: bool = False) -> int:
    """Fail-open entry point reading hook JSON from stdin and writing JSON to stdout."""
    cwd_hint: Path | None = None
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            if client in ("antigravity", "cursor", "gemini"):
                sys.stdout.write("{}\n")
                sys.stdout.flush()
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            if client in ("antigravity", "cursor", "gemini"):
                sys.stdout.write("{}\n")
                sys.stdout.flush()
            return 0
        cwd_hint = _cwd_from_payload(payload, None)
        response = process_hook_payload(client, payload, user_level=user_level)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            sys.stdout.flush()
        elif client in ("antigravity", "cursor", "gemini"):
            sys.stdout.write("{}\n")
            sys.stdout.flush()
    except Exception as exc:
        _log_hook_error(cwd_hint, exc)
        if client in ("antigravity", "cursor", "gemini"):
            with open(os.devnull, "w"):
                pass
            try:
                sys.stdout.write("{}\n")
                sys.stdout.flush()
            except Exception:
                pass
    return 0
