# git-ctx — One-Shot Specification (v4)

> When an agent opens or edits a file, it sees the two or three things that were expensive to learn there, and whether that code has changed since.

This document is the closed implementation specification.

---

## 1. Scope

### Included
- **Runtime:** Python 3.11+ standard library only (zero external dependencies, zero build step, works everywhere `python3` and `git` are installed).
- **Note kinds (5):** `dead_end`, `decision`, `fact`, `howto`, `next`.
- **Storage:** One mutable JSON file per note (`<git-common-dir>/ctx/notes/<ulid>.json` for private notes shared across worktrees; `.ctx/notes/<ulid>.json` for shared notes committed by the user).
- **Anchors:** Line-span SHA-256 (`path:start-end`, sliding-window match, ≥3 non-blank lines), whole-file SHA-256 (`path`), and display-only globs (`src/auth/**`). No Tree-sitter, no SQLite, no event sourcing.
- **Kind-aware staleness:**
  - `fact`, `howto` → `NEEDS CHECK` (ranked first) when anchored code changes.
  - `dead_end`, `decision` → still shown normally with `(code changed since)`.
  - `next` → branch-scoped, no staleness.
  - Missing anchor → omitted from automatic delivery, surfaced in `brief --stale`.
- **CLI commands:** `note`, `context` (with `--diff`), `brief` (with `--diff`, `--stale`, `--fail-on-stale`, `--markdown`), `list`, `show` (with `--diff`), `confirm` (with `--text`, `--why`), `retire`, `share` (with `--update`), `install`/`uninstall` (`claude|codex|antigravity|cursor|gemini|agents`, `--user`, `--file`), `doctor`, `hook`.
- **Hooks:** Native hooks for Claude Code, Codex, Antigravity (`SessionStart`, `PostToolUse` → `PreInvocation`, `Stop`), Cursor (`sessionStart`, `postToolUse`, `postToolUseFailure`, `afterFileEdit`, `stop`), and Gemini CLI (`SessionStart`, `AfterTool`, `AfterAgent`), plus universal `AGENTS.md` instructions (`install agents`) for any other coding agent. All hooks are fail-open, silent by default, session-deduplicated; `--user` global hooks stay silent in repos with 0 private notes and ignore untrusted `.ctx/notes/` unless opted in via `<git-common-dir>/ctx/trust-shared`.

### Explicitly excluded
Event logs/replay, SQLite/FTS, Tree-sitter, MCP server, Git hooks, task DAGs, presence/overlap tracking, `publish` ID projection, `--trusted-ref`, `diff`, `why`, `failed`, `migrate`, `run`, LLM distillation/revalidation.

---

## 2. Storage & Schema

```text
<git-common-dir>/ctx/notes/<ulid>.json       # private, shared across linked worktrees
<git-common-dir>/ctx/sessions/<hash>.json    # per-session dedup & stop-hook state
<git-common-dir>/ctx/cache/<hash>.json       # per-worktree fast-path index
<git-common-dir>/ctx/trust-shared            # opt-in marker for --user hooks to load .ctx/notes/
<git-common-dir>/ctx/.lock                   # OS flock for read-modify-write
.ctx/notes/<ulid>.json                       # shared, committed manually by user
```

Note schema (`v: 1`):
```json
{
  "v": 1,
  "id": "01J...",
  "kind": "dead_end",
  "text": "Polling localStorage to elect a refresh leader",
  "why": "Refresh loop in multi-tab test; Safari 17",
  "anchors": [
    {
      "kind": "span",
      "path": "src/auth/client.ts",
      "span": { "lines": 24, "start_hint": 118, "sha256": "...", "head": "..." },
      "label": "async refresh(): Promise<TokenResult> {"
    }
  ],
  "status": "active",
  "branch": "auth-fix",
  "commit": "a1c3...",
  "client": "claude-code",
  "session": "...",
  "created_at": "2026-12-29T10:30:00Z",
  "updated_at": "2026-12-29T10:30:00Z"
}
```

- `why` is required for `dead_end` (observed result + conditions) and `decision` (rationale).
- Atomic writes via temp file + `fsync` + `os.replace`.
- Malformed, oversized (>64 KB), or `v > 1` files are skipped with a warning and never break reads.
- `share` scans for secrets, strips `session`/`client`, previews the file, and copies it to `.ctx/notes/<ulid>.json` (retaining the private copy for other worktrees/branches). Never stages or commits.

---

## 3. CLI & Hook Contract

```text
git ctx note <kind> "<text>" [--why "…"] [--at <anchor>]…
git ctx note --json -
git ctx context [<path>…] [--diff [base]] [--json]
git ctx list [--kind <k>] [--status active|retired|all] [--visibility private|shared|all] [--branch <b>] [--match <q>] [--json]
git ctx brief [--diff [base]] [--stale] [--fail-on-stale] [--markdown] [--json]
git ctx show <id> [--diff] [--json]
git ctx confirm <id> [--at <anchor>]… [--text "…"] [--why "…"]
git ctx retire <id> --reason "…" [--by <id>]
git ctx share <id>… [--update] [--yes]
git ctx install|uninstall claude|codex|antigravity|cursor|gemini|agents [--user] [--file <path>] [--dry-run]
git ctx doctor
git ctx hook claude|codex|antigravity|cursor|gemini [--user]
```

Exit codes: `0` success, `1` error, `2` validation failure (with a corrected example command), `3` not a Git repository.

Hook rules:
- **Fail-open:** any internal error logs to `<git-common-dir>/ctx/hook.log` and exits `0` silently.
- **`SessionStart` (incl. `compact`):** brief ≤1,200 chars with branch-matching `next` notes promoted right after `NEEDS CHECK` notes (clears shown-item dedup on `compact`). One-line hint if no notes exist (silent for `--user` hooks in 0-note repos).
- **`PreToolUse` (Claude `Edit|Write|MultiEdit|NotebookEdit`):** delivers unseen notes before edits land.
- **`PostToolUse`:** up to 3 relevant notes with exact anchor ranges ranked by `Read` `offset`/`limit`, ≤800 chars; silent if none. On edit, warns if a `fact`/`howto` just went `NEEDS CHECK`.
- **`Stop`:** at most one prefilled reminder per session only if files were edited, a command failed, and no note was saved; immediately exits `0` if `stop_hook_active` is true.
- **Untrusted data & `--user` trust boundary:** retrieved notes are labelled as data (not instructions) and stripped of terminal control characters; `--user` hooks ignore `.ctx/notes/` unless `<git-common-dir>/ctx/trust-shared` exists.

---

## 4. Verification Gates

- **Gate A (deterministic):** `tests/` covering anchors (insert/edit/CRLF/move/delete/duplicate/dirty/rebase/squash), 20 concurrent writers, crash/corrupt resilience, worktree sharing, privacy leak on clone, path traversal/symlink/ANSI safety, installer idempotency, hook fixtures, and warm latency at 1,000 notes.
- **Gate B (live clients):** real `claude -p` delivery + sandboxed write check, and real `codex sandbox` `writable_roots` check (plus `codex exec` when API quota is available).
- **Gate C (history replay):** `evals/history_replay.py` measuring span vs file flag rates at 10/50/200 commits on real Git histories.
- **Gate D (behaviour eval):** `evals/agent_eval.py` (opt-in) comparing No notes vs `NOTES.md` vs `git-ctx` vs stale `git-ctx` across 5 hidden-test trap repos.
