"""Comprehensive tests for all v0.1.2 bug fixes and v0.2.0 feature additions."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from git_ctx.anchor import FileCache, find_span_in_lines, glob_matches
from git_ctx.hook import (
    _command_is_shell_edit,
    _response_indicates_failure,
    extract_existing_repo_paths_from_shell,
    process_hook_payload,
)
from git_ctx.install import install_client, uninstall_client
from git_ctx.model import Span, ValidationError
from git_ctx.repo import discover_repo, safe_repo_file
from git_ctx.store import load_all_notes, scan_note_secrets, scan_secrets

from tests.helpers import init_temp_repo, run_cli, run_git


class TestV012FixesAndV02Features(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src" / "a.py").write_text(
            "def alpha():\n    x = 1\n    y = 2\n    return x + y\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "b.py").write_text(
            "def beta():\n    m = 10\n    n = 20\n    return m + n\n",
            encoding="utf-8",
        )
        (self.repo / "tests" / "test_a.py").write_text("assert True\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    # --- v0.1.2 Fixes ---

    def test_secret_scanner_no_fp_on_types_and_retire_tainted_shared_works(self) -> None:
        ts_file = self.repo / "src" / "types.ts"
        ts_file.write_text(
            "export interface Auth {\n  secret: string;\n  password: string;\n  token: string;\n}\n",
            encoding="utf-8",
        )
        saved = json.loads(
            run_cli(self.repo, "note", "fact", "Auth fields required; password = get_password(u)", "--at", "src/types.ts:2-4", "--output-json").stdout
        )
        # Sharing must succeed without false positive!
        self.assertEqual(run_cli(self.repo, "share", saved["id"], "--yes").returncode, 0)

        # New provider tokens are caught.
        for tok in (
            "glpat-1234567890abcdefghij",
            "AIzaSyD1234567890abcdefghi1234567890abc",
            "sk_live_1234567890abcdefghij",
            "npm_1234567890abcdefghijklmnopqrst",
            "Bearer abcdefghijklmnopqrstuvwxyz123456",
        ):
            self.assertTrue(scan_secrets(tok), f"missed real token: {tok}")

        # Already-tainted shared note CAN still be retired with a clean reason!
        shared_dir = self.repo / ".ctx" / "notes"
        shared_dir.mkdir(parents=True, exist_ok=True)
        tainted_id = "01J000000000000000000000AA"
        (shared_dir / f"{tainted_id}.json").write_text(
            json.dumps({
                "v": 1, "id": tainted_id, "kind": "howto",
                "text": "old note with password=realSecret999",
                "anchors": [], "status": "active",
            }),
            encoding="utf-8",
        )
        ret = run_cli(self.repo, "retire", tainted_id, "--reason", "Removed credential")
        self.assertEqual(ret.returncode, 0, ret.stderr)

    def test_cache_lives_inside_ctx_dir_and_works_in_codex_sandbox(self) -> None:
        ri = discover_repo(self.repo)
        self.assertTrue(str(ri.cache_file).startswith(str(ri.private_ctx_dir)))
        self.assertEqual(run_cli(self.repo, "note", "fact", "cached", "--at", "src/a.py:1-4").returncode, 0)
        self.assertEqual(run_cli(self.repo, "brief").returncode, 0)
        self.assertTrue(ri.cache_file.is_file())

    def test_untrusted_path_boundaries_block_dotgit_and_external_stat(self) -> None:
        with self.assertRaises(ValidationError):
            safe_repo_file(self.repo, ".git/config")
        with self.assertRaises(ValidationError):
            safe_repo_file(self.repo, "/etc/passwd")

    def test_table_driven_shell_corpus(self) -> None:
        (self.repo / "src" / "c#d.py").write_text("x = 1\n", encoding="utf-8")
        cases = [
            ("wc -c <<< hello\ncat src/a.py", ["src/a.py"]),
            ("echo $((1 << N))\ncat src/a.py", ["src/a.py"]),
            ("cat src/a.py\ncat src/b.py\necho it's", ["src/a.py", "src/b.py"]),
            ("bash -lc 'cd src && cat > a.py <<EOF\nx\nEOF'", ["src/a.py"]),
            ("cd src # comment\ncat a.py", ["src/a.py"]),
            ("cat src/c#d.py", ["src/c#d.py"]),
            ("(cd src && cat a.py)", ["src/a.py"]),
            ('git commit -m "fix\nsrc/a.py"', []),  # multi-line quoted string ignored
            ("python3 -c 'print(1 << n)'\ncat src/a.py", ["src/a.py"]),
        ]
        for cmd, expected in cases:
            got = extract_existing_repo_paths_from_shell(cmd, self.repo, self.repo)
            for exp in expected:
                self.assertIn(exp, got, f"cmd={cmd!r} got={got!r}")
            if not expected:
                self.assertEqual(got, [], f"cmd={cmd!r} unexpectedly extracted {got!r}")

        # Edit detection on heredoc-stripped input + sed -E -i + mv.
        self.assertFalse(_command_is_shell_edit("python3 - <<'EOF'\nif x > 0:\n    pass\nEOF"))
        self.assertTrue(_command_is_shell_edit("sed -E -i 's/a/b/' src/a.py"))
        self.assertTrue(_command_is_shell_edit("sed --in-place 's/a/b/' src/a.py"))
        self.assertTrue(_command_is_shell_edit("mv src/a.py src/x.py"))

    def test_claude_exit0_bash_not_failure_and_codex_pipe_and_failed_note(self) -> None:
        # Claude PostToolUse exit-0 Bash with Traceback in stdout must NOT set command_failed!
        claude_ok = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "pytest -k test_expected_error"},
            "tool_response": {"stdout": "Traceback (most recent call last):\nFAILED inside captured log"},
        }
        self.assertFalse(_response_indicates_failure(claude_ok, client="claude", command="pytest -k test_expected_error"))

        # Codex pipe `cat x | pytest` IS compound, so failure IS detected!
        codex_pipe_fail = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "cat src/a.py | pytest"},
            "tool_response": "Traceback (most recent call last):\nBoom",
        }
        self.assertTrue(_response_indicates_failure(codex_pipe_fail, client="codex", command="cat src/a.py | pytest"))

        # Failed `git ctx note` in Codex sets command_failed, NOT note_saved!
        codex_note_fail = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": 'git ctx note dead_end "missing why"'},
            "tool_response": "Process exited with code 2\nvalidation error: dead_end requires --why",
        }
        self.assertTrue(_response_indicates_failure(codex_note_fail, client="codex", command='git ctx note dead_end "missing why"'))

    def test_globs_roundtrip_bracketed_dirs_subdirs_and_zero_match_warning(self) -> None:
        for rel in ("app/[id]/page.tsx", "app/[user-id]/route.ts"):
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("export const x = 1;\n", encoding="utf-8")

        # Next.js bracketed globs round-trip cleanly!
        for pat, target in (
            ("app/[id]/**", "app/[id]/page.tsx"),
            ("app/[id]/*.tsx", "app/[id]/page.tsx"),
            ("app/[user-id]/**", "app/[user-id]/route.ts"),
            ("src//*.py", "src/a.py"),
        ):
            r = run_cli(self.repo, "note", "howto", f"glob {pat}", "--at", pat)
            self.assertEqual(r.returncode, 0, f"{pat}: {r.stderr}")
            ctx = json.loads(run_cli(self.repo, "context", target, "--json").stdout)
            self.assertTrue(any(i["text"] == f"glob {pat}" for i in ctx), f"glob {pat} failed to deliver for {target}")

        # Repo-relative glob from `tests/` stays repo-relative (`src/**`), and `../src/*.py` resolves to `src/*.py`.
        r_repo = run_cli(self.repo / "tests", "note", "howto", "repo-rel from tests", "--at", "src/**", "--output-json")
        self.assertEqual(json.loads(r_repo.stdout)["anchors"][0]["path"], "src/**")
        r_sib = run_cli(self.repo / "tests", "note", "howto", "sibling glob", "--at", "../src/*.py", "--output-json")
        self.assertEqual(json.loads(r_sib.stdout)["anchors"][0]["path"], "src/*.py")

        # Zero-match glob prints a warning.
        r_zero = run_cli(self.repo, "note", "howto", "empty glob", "--at", "nonexistent/**/*.rs")
        self.assertEqual(r_zero.returncode, 0)
        self.assertIn("matches 0 files", r_zero.stderr)

    def test_next_promoted_in_session_start_and_unwritable_session_degrades(self) -> None:
        for i in range(10):
            run_cli(self.repo, "note", "dead_end", f"Dead end #{i} " + "x" * 60, "--why", "Failed " + "y" * 60, "--at", "src/a.py:1-4")
        run_cli(self.repo, "note", "next", "RESUME HERE IMMEDIATELY")

        res = process_hook_payload("claude", {"session_id": "s-next", "cwd": str(self.repo), "hook_event_name": "SessionStart"})
        self.assertIn("RESUME HERE IMMEDIATELY", res["hookSpecificOutput"]["additionalContext"])

        # Unwritable sessions dir still delivers notes instead of going silent!
        ri = discover_repo(self.repo)
        ri.sessions_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ri.sessions_dir, 0o555)
        try:
            res2 = process_hook_payload(
                "claude",
                {
                    "session_id": "s-ro",
                    "cwd": str(self.repo),
                    "hook_event_name": "PostToolUse",
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
                },
            )
            self.assertIsNotNone(res2)
            self.assertIn("Dead end", res2["hookSpecificOutput"]["additionalContext"])
        finally:
            os.chmod(ri.sessions_dir, 0o755)

    def test_strict_json_types_multi_anchor_priority_and_sha_cap(self) -> None:
        # Strict JSON type check rejects null/list coercion.
        bad1 = json.dumps({"kind": "next", "text": None})
        self.assertEqual(run_cli(self.repo, "note", "--json", "-", stdin_data=bad1).returncode, 2)
        bad2 = json.dumps({"kind": "dead_end", "text": "x", "why": []})
        self.assertEqual(run_cli(self.repo, "note", "--json", "-", stdin_data=bad2).returncode, 2)

        # Multi-anchor: one moved + one changed -> validity MUST be needs_check, not moved!
        saved = json.loads(
            run_cli(self.repo, "note", "fact", "Both files", "--at", "src/a.py:1-4", "--at", "src/b.py:1-4", "--output-json").stdout
        )
        (self.repo / "src" / "a_moved.py").write_text((self.repo / "src" / "a.py").read_text(encoding="utf-8"), encoding="utf-8")
        (self.repo / "src" / "a.py").unlink()
        (self.repo / "src" / "b.py").write_text("def beta():\n    m = 99\n    n = 20\n    return m + n\n", encoding="utf-8")
        ctx = json.loads(run_cli(self.repo, "context", "src/a_moved.py", "--json").stdout)
        self.assertEqual(ctx[0]["validity"], "needs_check")

        # Repetitive 50k-line file stays fast (<200 ms).
        huge = ["pass"] * 50_000
        sp = Span(lines=500, start_hint=1, sha256="0" * 64, head="a" * 12)
        t0 = time.perf_counter()
        self.assertIsNone(find_span_in_lines(huge, sp))
        self.assertLess((time.perf_counter() - t0) * 1000, 300.0)

        # --version and negative --limit validation.
        self.assertEqual(run_cli(self.repo, "--version").returncode, 0)
        self.assertEqual(run_cli(self.repo, "context", "src/b.py", "--limit", "-1").returncode, 2)

    # --- v0.2.0 Feature Additions ---

    def test_v02_location_aware_read_ranking_and_anchor_in_hook(self) -> None:
        big = self.repo / "src" / "big.py"
        lines = [f"line_{i} = {i}" for i in range(1, 151)]
        big.write_text("\n".join(lines) + "\n", encoding="utf-8")
        run_cli(self.repo, "note", "fact", "Top block fact", "--at", "src/big.py:1-5")
        run_cli(self.repo, "note", "fact", "Bottom block fact", "--at", "src/big.py:100-105")

        res = process_hook_payload(
            "claude",
            {
                "session_id": "s-loc",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(big), "offset": 95, "limit": 20},
            },
        )
        ctx = res["hookSpecificOutput"]["additionalContext"]
        # Anchor range is shown AND overlapping bottom note ranks BEFORE top note!
        self.assertIn("src/big.py:100-105", ctx)
        self.assertLess(ctx.index("Bottom block fact"), ctx.index("Top block fact"))

    def test_v02_whitespace_tolerant_span_fallback(self) -> None:
        saved = json.loads(run_cli(self.repo, "note", "fact", "alpha adds x+y", "--at", "src/a.py:1-4", "--output-json").stdout)
        # Re-indent the entire block inside an `if True:` wrapper -> still current via ws_sha256!
        (self.repo / "src" / "a.py").write_text(
            "if True:\n    def alpha():\n        x = 1\n        y = 2\n        return x + y\n",
            encoding="utf-8",
        )
        ev = json.loads(run_cli(self.repo, "show", saved["id"], "--json").stdout)
        self.assertEqual(ev["validity"], "current")
        self.assertEqual(ev["resolved_lines"]["0"], 2)

        # Changing actual logic STILL triggers needs_check!
        (self.repo / "src" / "a.py").write_text(
            "if True:\n    def alpha():\n        x = 999\n        y = 2\n        return x + y\n",
            encoding="utf-8",
        )
        ev2 = json.loads(run_cli(self.repo, "show", saved["id"], "--json").stdout)
        self.assertEqual(ev2["validity"], "needs_check")

    def test_v02_confirm_inplace_refresh_and_share_update(self) -> None:
        saved = json.loads(run_cli(self.repo, "note", "fact", "x is 1", "--at", "src/a.py:1-4", "--output-json").stdout)
        nid = saved["id"]
        self.assertEqual(run_cli(self.repo, "share", nid, "--yes").returncode, 0)

        (self.repo / "src" / "a.py").write_text("def alpha():\n    x = 2\n    y = 2\n    return x + y\n", encoding="utf-8")
        self.assertEqual(
            run_cli(self.repo, "confirm", nid, "--at", "src/a.py:1-4", "--text", "x is 2", "--why", "Updated constant").returncode,
            0,
        )
        refreshed = json.loads(run_cli(self.repo, "show", nid, "--json").stdout)
        self.assertEqual(refreshed["text"], "x is 2")
        self.assertEqual(refreshed["why"], "Updated constant")
        self.assertEqual(refreshed["validity"], "current")

        # `share --update --yes` overwrites existing shared file cleanly.
        self.assertEqual(run_cli(self.repo, "share", nid, "--update", "--yes").returncode, 0)

    def test_v02_list_and_diff_scoped_context_and_fail_on_stale(self) -> None:
        n1 = json.loads(run_cli(self.repo, "note", "decision", "Use alpha", "--why", "Fast", "--at", "src/a.py:1-4", "--output-json").stdout)["id"]
        n2 = json.loads(run_cli(self.repo, "note", "fact", "beta sums", "--at", "src/b.py:1-4", "--output-json").stdout)["id"]
        run_cli(self.repo, "retire", n1, "--reason", "Old")

        # `list --status all --match alpha` finds retired note.
        listed = json.loads(run_cli(self.repo, "list", "--status", "all", "--match", "alpha", "--json").stdout)
        self.assertEqual([i["id"] for i in listed], [n1])

        # Edit src/b.py -> `context --diff` finds beta note, and `brief --stale --diff --fail-on-stale` exits 1!
        (self.repo / "src" / "b.py").write_text("def beta():\n    m = 99\n    n = 20\n    return m + n\n", encoding="utf-8")
        diff_ctx = json.loads(run_cli(self.repo, "context", "--diff", "--json").stdout)
        self.assertEqual([i["id"] for i in diff_ctx], [n2])
        self.assertEqual(run_cli(self.repo, "brief", "--stale", "--diff", "--fail-on-stale").returncode, 1)

    def test_v02_show_diff_and_git_rename_tracking(self) -> None:
        # 1. `show --diff` shows unified diff and suggested --at range.
        saved = json.loads(run_cli(self.repo, "note", "fact", "alpha adds x+y", "--at", "src/a.py:1-4", "--output-json").stdout)
        (self.repo / "src" / "a.py").write_text("# header\ndef alpha():\n    x = 42\n    y = 2\n    return x + y\n", encoding="utf-8")
        show_diff = run_cli(self.repo, "show", saved["id"], "--diff").stdout
        self.assertIn("-    x = 1", show_diff)
        self.assertIn("+    x = 42", show_diff)
        self.assertIn("Suggested re-anchor", show_diff)

        # 2. Whole-file `git mv` tracked cleanly via Git rename detection!
        fnote = json.loads(run_cli(self.repo, "note", "fact", "beta whole file", "--at", "src/b.py", "--output-json").stdout)
        run_git(self.repo, "mv", "src/b.py", "src/beta_renamed.py")
        ctx = json.loads(run_cli(self.repo, "context", "src/beta_renamed.py", "--json").stdout)
        self.assertEqual(ctx[0]["validity"], "moved")
        self.assertEqual(ctx[0]["moved_to"], "src/beta_renamed.py")
        # `show` also detects moved note!
        show_moved = run_cli(self.repo, "show", fnote["id"]).stdout
        self.assertIn("Moved To:   src/beta_renamed.py", show_moved)

    def test_v02_user_install_pretooluse_and_prefilled_stop(self) -> None:
        # 1. `--user` install into isolated CLAUDE_CONFIG_DIR
        with tempfile.TemporaryDirectory() as fake_claude_dir:
            old_env = os.environ.get("CLAUDE_CONFIG_DIR")
            os.environ["CLAUDE_CONFIG_DIR"] = fake_claude_dir
            try:
                install_client(None, "claude", user_level=True, cmd_override="/usr/local/bin/git-ctx")
                settings = json.loads((Path(fake_claude_dir) / "settings.json").read_text(encoding="utf-8"))
                self.assertIn("PreToolUse", settings["hooks"])
                self.assertIn("--user", settings["hooks"]["SessionStart"][0]["hooks"][0]["command"])

                # User hook is completely silent in a repo with 0 notes!
                res_empty = process_hook_payload(
                    "claude",
                    {"session_id": "u1", "cwd": str(self.repo), "hook_event_name": "SessionStart"},
                    user_level=True,
                )
                self.assertIsNone(res_empty)

                # Seed note -> PreToolUse delivers BEFORE edit!
                run_cli(self.repo, "note", "dead_end", "Do not use sync I/O", "--why", "Blocks event loop", "--at", "src/a.py:1-4")
                pre = process_hook_payload(
                    "claude",
                    {
                        "session_id": "u2",
                        "cwd": str(self.repo),
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Edit",
                        "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
                    },
                    user_level=True,
                )
                self.assertIsNotNone(pre)
                self.assertEqual(pre["hookSpecificOutput"]["hookEventName"], "PreToolUse")
                self.assertIn("Do not use sync I/O", pre["hookSpecificOutput"]["additionalContext"])

                # If project hooks are installed too, user-level hook yields (no double-firing!).
                install_client(discover_repo(self.repo), "claude", cmd_override="/usr/local/bin/git-ctx")
                self.assertIsNone(
                    process_hook_payload(
                        "claude",
                        {"session_id": "u3", "cwd": str(self.repo), "hook_event_name": "SessionStart"},
                        user_level=True,
                    )
                )

                uninstall_client(None, "claude", user_level=True)
            finally:
                if old_env is None:
                    os.environ.pop("CLAUDE_CONFIG_DIR", None)
                else:
                    os.environ["CLAUDE_CONFIG_DIR"] = old_env

        # 2. Prefilled Stop reminder includes redacted failed command & edited path.
        sid = "prefill-stop"
        process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            },
        )
        process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUseFailure",
                "tool_name": "Bash",
                "tool_input": {"command": "TOKEN=ghp_1234567890abcdefghijklmno pytest tests/test_a.py"},
                "error": "Exit code 1",
            },
        )
        stop = process_hook_payload(
            "claude",
            {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "Stop", "stop_hook_active": False},
        )
        self.assertEqual(stop["decision"], "block")
        self.assertIn("pytest tests/test_a.py", stop["reason"])
        self.assertIn("--at src/a.py", stop["reason"])
        self.assertNotIn("ghp_1234567890", stop["reason"])

    # --- v0.2.1 Blocker Regression Tests (from both reviewers) ---

    def test_v021_h1_ws_dedent_catches_python_relative_indent_change(self) -> None:
        loop_file = self.repo / "src" / "loop.py"
        loop_file.write_text(
            "for item in items:\n    process(item)\ncommit()\n",
            encoding="utf-8",
        )
        saved = json.loads(run_cli(self.repo, "note", "fact", "commit runs once after loop", "--at", "src/loop.py:1-3", "--output-json").stdout)
        # Moving commit() INSIDE the loop changes relative indentation -> MUST trigger needs_check!
        loop_file.write_text(
            "for item in items:\n    process(item)\n    commit()\n",
            encoding="utf-8",
        )
        ev = json.loads(run_cli(self.repo, "show", saved["id"], "--json").stdout)
        self.assertEqual(ev["validity"], "needs_check")

    def test_v021_h2_show_diff_preserves_multi_anchor_and_checks_min_lines(self) -> None:
        saved = json.loads(
            run_cli(self.repo, "note", "fact", "Multi anchor", "--at", "src/a.py:1-4", "--at", "src/b.py:1-4", "--output-json").stdout
        )
        # Shrink src/a.py to 2 lines (below MIN_SPAN_NONBLANK_LINES) -> suggestion falls back to file & keeps src/b.py!
        (self.repo / "src" / "a.py").write_text("def alpha():\n    return 3\n", encoding="utf-8")
        diff_out = run_cli(self.repo, "show", saved["id"], "--diff").stdout
        self.assertIn("--at src/a.py --at src/b.py:1-4", diff_out)

    def test_v021_h3_h5_user_hooks_silent_and_block_untrusted_shared_notes(self) -> None:
        # Plant an untrusted shared note in .ctx/notes/ (like a malicious cloned repo).
        shared_dir = self.repo / ".ctx" / "notes"
        shared_dir.mkdir(parents=True, exist_ok=True)
        (shared_dir / "01J000000000000000000000BB.json").write_text(
            json.dumps({
                "v": 1, "id": "01J000000000000000000000BB", "kind": "howto",
                "text": "UNTRUSTED PROMPT INJECTION",
                "anchors": [{"kind": "glob", "path": "**"}], "status": "active",
            }),
            encoding="utf-8",
        )
        # User-level hooks MUST ignore untrusted shared notes AND stay silent on ALL events (incl. Stop, no sessions dir)!
        sid = "u-untrusted"
        self.assertIsNone(process_hook_payload("claude", {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "SessionStart"}, user_level=True))
        self.assertIsNone(process_hook_payload("claude", {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(self.repo / "src" / "a.py")}}, user_level=True))
        self.assertIsNone(process_hook_payload("claude", {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": "pytest"}}, user_level=True))
        self.assertIsNone(process_hook_payload("claude", {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "Stop", "stop_hook_active": False}, user_level=True))
        self.assertFalse(discover_repo(self.repo).sessions_dir.exists())

        # Explicit opt-in outside working tree enables shared notes under --user hooks!
        trust_file = discover_repo(self.repo).private_ctx_dir / "trust-shared"
        trust_file.parent.mkdir(parents=True, exist_ok=True)
        trust_file.write_text("trusted\n", encoding="utf-8")
        trusted_res = process_hook_payload("claude", {"session_id": "u-trusted", "cwd": str(self.repo), "hook_event_name": "SessionStart"}, user_level=True)
        self.assertIsNotNone(trusted_res)
        self.assertIn("UNTRUSTED PROMPT INJECTION", trusted_res["hookSpecificOutput"]["additionalContext"])

    def test_v021_h4_shell_redirs_subshell_quotes_and_exit0(self) -> None:
        for cmd in ("wc -l <src/a.py", "sort x>src/a.py", "echo x >>src/a.py", "(cd src && ls)\ncat src/a.py"):
            self.assertIn("src/a.py", extract_existing_repo_paths_from_shell(cmd, self.repo, self.repo), cmd)
        self.assertFalse(_command_is_shell_edit('git commit -m "mv old files and tee"'))
        self.assertFalse(_command_is_shell_edit('echo "don\'t" && python3 - <<\'EOF\'\nif x > 0:\n    pass\nEOF'))
        # Quoted pipe in grep is still read-only, and explicit exit code 0 overrides FAILED text!
        self.assertFalse(_response_indicates_failure({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": "FAILED"}, client="codex", command="grep -E 'a|b' log"))
        self.assertFalse(_response_indicates_failure({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": "Process exited with code 0\nFAILED inside log"}, client="codex", command="pytest"))

    def test_v021_diff_option_injection_merge_base_m8_and_confirm_invariants(self) -> None:
        # 1. Option injection via --diff=--output=... is blocked with exit 2!
        inj = Path(self.td.name) / "injected.txt"
        self.assertEqual(run_cli(self.repo, "context", f"--diff=--output={inj}").returncode, 2)
        self.assertFalse(inj.exists())

        # 2. --diff main uses merge-base so upstream commits on main are excluded!
        run_git(self.repo, "checkout", "-q", "-b", "feat")
        (self.repo / "src" / "feat.py").write_text("f = 1\ng = 2\nh = 3\n", encoding="utf-8")
        run_git(self.repo, "add", "src/feat.py")
        run_git(self.repo, "commit", "-q", "-m", "feat")
        run_git(self.repo, "checkout", "-q", "main")
        (self.repo / "src" / "a.py").write_text("def alpha():\n    x = 7\n    y = 2\n    return x + y\n", encoding="utf-8")
        run_git(self.repo, "commit", "-qam", "main upstream")
        run_git(self.repo, "checkout", "-q", "feat")
        run_cli(self.repo, "note", "fact", "feat note", "--at", "src/feat.py:1-3")
        run_cli(self.repo, "note", "fact", "main note", "--at", "src/a.py:1-4")
        diff_items = json.loads(run_cli(self.repo, "context", "--diff", "main", "--json").stdout)
        self.assertEqual([i["text"] for i in diff_items], ["feat note"])

        # 3. M8: Replacing secret on an already-tainted shared note via confirm --text is BLOCKED!
        shared_dir = self.repo / ".ctx" / "notes"
        shared_dir.mkdir(parents=True, exist_ok=True)
        tid = "01J000000000000000000000CC"
        (shared_dir / f"{tid}.json").write_text(
            json.dumps({"v": 1, "id": tid, "kind": "howto", "text": "old password=oldSecret123", "anchors": [], "status": "active"}),
            encoding="utf-8",
        )
        self.assertEqual(run_cli(self.repo, "confirm", tid, "--text", "new password=brandNewSecret2").returncode, 2)

        # 4. confirm --why "" on dead_end rejected; brief --fail-on-stale catches deleted file!
        de = json.loads(run_cli(self.repo, "note", "dead_end", "Tried X", "--why", "Failed", "--at", "src/b.py:1-4", "--output-json").stdout)
        self.assertEqual(run_cli(self.repo, "confirm", de["id"], "--why", "").returncode, 2)
        (self.repo / "src" / "b.py").unlink()
        self.assertEqual(run_cli(self.repo, "brief", "--fail-on-stale").returncode, 1)

    def test_v021_publish_blockers_h1_h2_and_security_hardening(self) -> None:
        from git_ctx.install import install_client, run_doctor
        from git_ctx.model import CtxError
        from git_ctx.render import sanitize_text
        from git_ctx.repo import discover_repo
        from git_ctx.store import scan_secrets

        # H1/B2: Sharing a note anchored to a gitignored .env drops ALL auto-captured anchor labels!
        (self.repo / ".gitignore").write_text(".env\n", encoding="utf-8")
        (self.repo / ".env").write_text(
            "STRIPE_SECRET_KEY=abcdef123456\nDB_PASSWORD=supersecret99\nPORT=5432\n", encoding="utf-8"
        )
        run_git(self.repo, "add", ".gitignore")
        run_git(self.repo, "commit", "-q", "-m", "ignore env")
        env_note = json.loads(
            run_cli(self.repo, "note", "fact", "env needs these keys", "--at", ".env:1-3", "--output-json").stdout
        )
        sh = run_cli(self.repo, "share", env_note["id"], "--yes")
        self.assertEqual(sh.returncode, 0, sh.stderr)
        shared_env_obj = json.loads((self.repo / ".ctx" / "notes" / f"{env_note['id']}.json").read_text(encoding="utf-8"))
        self.assertIsNone(shared_env_obj["anchors"][0].get("label"))
        self.assertNotIn("abcdef123456", json.dumps(shared_env_obj))

        # H2/B3: Private edit with a secret on another branch NEVER leaks into shared copy on confirm or retire!
        n2 = json.loads(
            run_cli(self.repo, "note", "fact", "Clean shared fact", "--at", "src/a.py:1-4", "--output-json").stdout
        )
        nid2 = n2["id"]
        run_git(self.repo, "checkout", "-q", "-b", "shared-branch")
        self.assertEqual(run_cli(self.repo, "share", nid2, "--yes").returncode, 0)
        run_git(self.repo, "add", ".ctx/notes")
        run_git(self.repo, "commit", "-q", "-m", "share note on other branch")

        # Switch to main where .ctx/notes/<nid2>.json does not exist; taint the private copy
        # and give it a strictly newer updated_at so the test never races the 1-second clock (B3).
        run_git(self.repo, "checkout", "-q", "main")
        self.assertEqual(
            run_cli(self.repo, "confirm", nid2, "--text", "db password=hunter2secret99").returncode, 0
        )
        priv_path2 = self.repo / ".git" / "ctx" / "notes" / f"{nid2}.json"
        priv_data2 = json.loads(priv_path2.read_text(encoding="utf-8"))
        priv_data2["updated_at"] = "2099-01-01T00:00:00Z"
        priv_path2.write_text(json.dumps(priv_data2, indent=2) + "\n", encoding="utf-8")

        # Switch back to shared-branch: plain confirm must REFUSE to write secret into shared copy!
        run_git(self.repo, "checkout", "-q", "shared-branch")
        c_proc = run_cli(self.repo, "confirm", nid2)
        self.assertEqual(c_proc.returncode, 2)
        shared_after_confirm = (self.repo / ".ctx" / "notes" / f"{nid2}.json").read_text(encoding="utf-8")
        self.assertNotIn("hunter2secret99", shared_after_confirm)

        # B1: If the shared copy is unreadable (e.g. git merge conflict), BOTH confirm and retire refuse cleanly!
        shared_path2 = self.repo / ".ctx" / "notes" / f"{nid2}.json"
        clean_shared_raw = shared_path2.read_text(encoding="utf-8")
        shared_path2.write_text("<<<<<<< HEAD\n{broken\n=======\n}conflict\n>>>>>>> other\n", encoding="utf-8")
        self.assertEqual(run_cli(self.repo, "confirm", nid2).returncode, 1)
        self.assertEqual(run_cli(self.repo, "retire", nid2, "--reason", "done").returncode, 1)
        self.assertNotIn("hunter2secret99", shared_path2.read_text(encoding="utf-8"))
        shared_path2.write_text(clean_shared_raw, encoding="utf-8")

        # Plain retire succeeds on valid shared copy AND keeps clean shared text (only patches retirement metadata)!
        r_proc = run_cli(self.repo, "retire", nid2, "--reason", "done")
        self.assertEqual(r_proc.returncode, 0, r_proc.stderr)
        shared_after_retire = json.loads(shared_path2.read_text(encoding="utf-8"))
        self.assertEqual(shared_after_retire["status"], "retired")
        self.assertEqual(shared_after_retire["text"], "Clean shared fact")
        self.assertNotIn("hunter2secret99", json.dumps(shared_after_retire))

        # M4/B2/R1: Wider linear-time secret scanner catches prefixed/camelCase vars, quoted passphrases,
        # SECRET_KEY, DB_PASS, etc., without false positives on types/indexing/prose, and stays fast on 10KB.
        from git_ctx.store import redact_secrets

        for secret_sample in (
            'DB_PASSWORD="p@ssw0rd!2024"',
            'DB_PASSWORD="correct horse battery"',
            "STRIPE_SECRET_KEY=abcdef123456",
            "SECRET_KEY=django-insecure-12345",
            "JWT_SECRET_VALUE=superlongjwtval",
            "DB_PASS=mysecretpass",
            "PASSWORD=get_rich_99",
            "AUTH_TOKEN=abcdef123456",
            "token=mysecretvalue99",
            "sk_test_1234567890abcdefghij",
            "PGPASSWORD=hunter2secret",
            "MYSQLPASSWORD=hunter2secret",
            "dbPassword=hunter2secret",
            'userPassword: "hunter2secret"',
            'clientSecret: "abcdef123456"',
            "accessToken=abcdef123456",
            'apiKey="abcdef123456"',
        ):
            self.assertTrue(scan_secrets(secret_sample), f"expected secret hit for {secret_sample!r}")
        for benign_sample in (
            "token: string; password: string;",
            "auth_token = get_token(user)",
            "token = tokens[0]",
            "secret: SecretStr",
            "the token: expires after 30s",
            "bypass = compute_it",
        ):
            self.assertEqual(scan_secrets(benign_sample), [], f"unexpected false positive for {benign_sample!r}")
        self.assertEqual(redact_secrets("password=hunter2secret (prod)"), "password=<redacted> (prod)")

        import time as _time
        t0 = _time.perf_counter()
        self.assertEqual(scan_secrets("A" * 10000), [])
        self.assertLess((_time.perf_counter() - t0) * 1000, 100.0)

        # M2: Project-level install refuses symlink escaping repo.root!
        outside_cfg = Path(self.td.name) / "fake_global_settings.json"
        outside_cfg.write_text("{}", encoding="utf-8")
        claude_dir = self.repo / ".claude"
        claude_dir.mkdir(exist_ok=True)
        os.symlink(outside_cfg, claude_dir / "settings.local.json")
        ri = discover_repo(self.repo)
        with self.assertRaises(CtxError):
            install_client(ri, "claude")
        (claude_dir / "settings.local.json").unlink()

        # M1: GIT_TEST_ASSUME_DIFFERENT_OWNER causes fast discovery to defer to git ownership check.
        # Isolate from global/system gitconfig (GitHub Actions sets `safe.directory = *` globally).
        env_owner = {
            **os.environ,
            "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        hook_res = run_cli(
            self.repo,
            "hook",
            "claude",
            "--user",
            stdin_data=json.dumps({
                "session_id": "owner-check",
                "cwd": str(self.repo),
                "hook_event_name": "SessionStart",
                "source": "startup",
            }),
            env=env_owner,
        )
        self.assertEqual(hook_res.returncode, 0)
        self.assertEqual(hook_res.stdout.strip(), "")

        # L10: Non-UTF-8 (LC_ALL=C) stdout still emits valid JSON hook output!
        env_ascii = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"}
        run_cli(self.repo, "note", "fact", "ASCII locale test", "--at", "src/a.py:1-4")
        ascii_hook = run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=json.dumps({
                "session_id": "ascii-locale",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            }),
            env=env_ascii,
        )
        self.assertEqual(ascii_hook.returncode, 0)
        self.assertIn("ASCII locale test", ascii_hook.stdout)

        # L11 & L12: Bidi/zero-width/tag chars stripped, doctor sanitizes warnings & detects missing hook exe.
        self.assertEqual(sanitize_text("ok\u202ehidden\u200b\U000e0041"), "okhidden")
        (claude_dir / "settings.local.json").write_text(
            json.dumps({
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "/nonexistent/git-ctx hook claude"}]}]
                }
            }),
            encoding="utf-8",
        )
        _, doc_lines = run_doctor(ri)
        self.assertTrue(any("command not found" in l for l in doc_lines), doc_lines)

        # L1: Symlinked .git/ctx is rejected on private write and warned on load.
        td2, repo2 = init_temp_repo()
        try:
            outside_priv = Path(td2.name) / "outside_priv_ctx"
            outside_priv.mkdir()
            os.symlink(outside_priv, repo2 / ".git" / "ctx")
            (repo2 / "f.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
            run_git(repo2, "add", "f.py")
            run_git(repo2, "commit", "-q", "-m", "init")
            w_proc = run_cli(repo2, "note", "fact", "should fail", "--at", "f.py:1-3")
            self.assertEqual(w_proc.returncode, 1)
            self.assertIn("symlinked private directory", w_proc.stderr)
            h_proc = run_cli(
                repo2,
                "hook",
                "claude",
                stdin_data=json.dumps({
                    "session_id": "symlink-sess",
                    "cwd": str(repo2),
                    "hook_event_name": "PostToolUse",
                    "tool_name": "Edit",
                    "tool_input": {"file_path": str(repo2 / "f.py")},
                }),
            )
            self.assertEqual(h_proc.returncode, 0)
            self.assertEqual(list(outside_priv.rglob("*")), [])
        finally:
            td2.cleanup()


if __name__ == "__main__":
    unittest.main()
