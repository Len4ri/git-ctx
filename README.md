<img src="assets/icon.svg" width="64" height="64" alt="">

# git-ctx

**When an agent opens or edits a file, it sees the two or three things that were expensive to learn there, and whether that code has changed since.**

`git-ctx` is a zero-dependency Python 3 CLI that stores short engineering notes (`dead_end`, `decision`, `fact`, `howto`, `next`) anchored to code spans, files, or globs, automatically flags changed evidence, and delivers just-in-time context to **Claude Code** and **Codex** via native hooks.

---

## Install

Requires only **Python 3.11+** and **Git** (no external packages, no build step).

```bash
# Option 1: symlink onto PATH (immediately enables `git ctx ...`)
ln -sf "$(pwd)/bin/git-ctx" ~/.local/bin/git-ctx

# Option 2: editable install via pip / pipx / uv
pip install -e .
```

Verify with:

```bash
git ctx doctor
```

---

## Quickstart

```bash
# Record a dead end anchored to a line span (survives insertions above, rebases, and file moves)
git ctx note dead_end "Polling localStorage to elect a refresh leader" \
  --why "Refresh loop in multi-tab test (Safari 17)" \
  --at src/auth/client.ts:118-141

# Record a decision or fact
git ctx note decision "Use BroadcastChannel for tab coordination" \
  --why "Per-tab locks cannot coordinate across tabs" \
  --at src/auth/client.ts

# Query context for a path or get a branch brief / Markdown handoff
git ctx context src/auth/client.ts
git ctx brief
git ctx brief --markdown

# Revalidate or retire stale notes
git ctx brief --stale
git ctx confirm <id>
git ctx retire <id> --reason "Replaced by Web Locks API"

# Share selected private notes into .ctx/notes/ for PR review (never auto-commits)
git ctx share <id> --yes

# Wire up Claude Code or Codex hooks in the current repo
git ctx install claude
git ctx install codex
```

---

## How it works

- **Private by default, shared across worktrees:** Private notes live in `<git-common-dir>/ctx/notes/<ulid>.json` (never dirtying your working tree). Shared notes live in `.ctx/notes/<ulid>.json`.
- **Language-agnostic span anchoring:** `file:start-end` hashes the span's lines (CRLF-normalized, ≥3 non-blank lines) and matches via a sliding window—no Tree-sitter grammars needed, works across rebases, squashes, insertions above, and file moves.
- **Kind-aware staleness:**
  - `fact` and `howto` flip to `NEEDS CHECK` when their anchored code changes.
  - `dead_end` and `decision` still render normally with `(code changed since)` (since a dead end is typically recorded right before the real fix edits that code).
  - `next` is branch-scoped with no staleness.
- **Fail-open hooks:** `SessionStart` delivers a brief (≤1,200 chars), `PostToolUse` delivers up to 3 relevant notes (≤800 chars, silent if none, session-deduplicated), and `Stop` reminds at most once per session only when files were edited, a command failed, and no note was saved.

---

## Verification & Evals

```bash
# Gate A: deterministic test suite
python3 -m unittest discover -s tests -v

# Gate C: Git history replay (measure span vs file staleness noise on any Git repo)
python3 evals/history_replay.py --repo /path/to/repo

# Gate D: simulated multi-session eval (opt-in; compares no-notes vs NOTES.md vs git-ctx vs stale)
python3 evals/agent_eval.py --dry-run
```

Previous design specifications are archived in [docs/archive/](docs/archive/).
