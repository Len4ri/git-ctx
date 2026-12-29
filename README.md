<img src="assets/icon.svg" width="64" height="64" alt="">

# git-ctx

**When an agent opens or edits a file, it sees the two or three things that were expensive to learn there, and whether that code has changed since.**

`git-ctx` is a zero-dependency Python 3.11+ CLI that stores short engineering notes (`dead_end`, `decision`, `fact`, `howto`, `next`) anchored to code spans, files, or globs, automatically flags changed evidence, and delivers just-in-time context to **Claude Code** and **Codex** via native hooks.

---

## Install

Requires only **Python 3.11+** and **Git** (no external packages, no build step).

```bash
# Option 1: symlink onto PATH (immediately enables `git ctx ...`)
ln -sf "$(pwd)/bin/git-ctx" ~/.local/bin/git-ctx

# Option 2: editable install via pip / pipx / uv
pip install -e .
```

Install hooks once across all repos & worktrees (Claude Code), or per project:

```bash
git ctx install claude --user   # global ~/.claude/settings.json (silent in repos with 0 notes)
git ctx install claude          # project-local .claude/settings.local.json
git ctx install codex           # project-local .codex/hooks.json + writable_roots
git ctx doctor
```

---

## Quickstart

```bash
# Record a dead end anchored to a line span (survives insertions, indents, rebases, and moves)
git ctx note dead_end "Polling localStorage to elect a refresh leader" \
  --why "Refresh loop in multi-tab test (Safari 17)" \
  --at src/auth/client.ts:118-141

# Query context for paths or your current branch diff
git ctx context src/auth/client.ts
git ctx context --diff [base]

# Search/filter notes, view brief, or generate a Markdown handoff
git ctx list --kind dead_end --status all --match refresh
git ctx brief
git ctx brief --markdown
git ctx brief --stale --diff --fail-on-stale

# Inspect what changed on a stale note, refresh in place, or retire
git ctx show <id> --diff
git ctx confirm <id> [--at <file:start-end>] [--text "..."] [--why "..."]
git ctx retire <id> --reason "Replaced by Web Locks API"

# Share selected private notes into .ctx/notes/ for PR review (never auto-commits)
git ctx share <id> --yes
git ctx share <id> --update --yes
```

---

## How it works

- **Private by default, shared across worktrees:** Private notes live in `<git-common-dir>/ctx/notes/<ulid>.json` (never dirtying your working tree). Shared notes live in `.ctx/notes/<ulid>.json`.
- **Language-agnostic, indentation-tolerant span anchoring:** `file:start-end` hashes exact lines plus a stripped-whitespace fallback (`ws_sha256`), matching via a sliding window—survives insertions above, formatting/indentation wraps, rebases, squashes, and `git mv` renames without Tree-sitter.
- **Kind-aware staleness:**
  - `fact` and `howto` flip to `NEEDS CHECK` when their anchored code changes.
  - `dead_end` and `decision` still render normally with `(code changed since)`.
  - `next` is branch-scoped with no staleness and promoted in `SessionStart` briefs.
- **Location-aware, fail-open hooks:** `SessionStart` delivers a brief (≤1,200 chars), Claude `PreToolUse` delivers unseen notes *before* edits land, `PostToolUse` delivers up to 3 notes with exact line ranges ranked by `Read` `offset`/`limit` (≤800 chars, silent if none, session-deduplicated), and `Stop` offers at most one prefilled reminder per session only when files were edited, a command failed, and no note was saved.

---

## Verification & Evals

```bash
# Gate A: deterministic + regression test suite
python3 -m unittest discover -s tests -v

# Gate C: Git history replay (measure span vs file staleness noise on any Git repo)
python3 evals/history_replay.py --repo /path/to/repo

# Gate D: simulated multi-session eval (opt-in; compares no-notes vs NOTES.md vs git-ctx vs stale)
python3 evals/agent_eval.py --dry-run
```

Previous design specifications are archived in [docs/archive/](docs/archive/).
