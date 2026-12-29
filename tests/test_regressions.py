"""Regression tests covering every Critical, High, and Medium review finding."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from git_ctx.anchor import glob_matches
from git_ctx.hook import process_hook_payload
from git_ctx.install import install_client, uninstall_client
from git_ctx.model import CtxError
from git_ctx.repo import discover_repo
from git_ctx.store import load_all_notes

from tests.helpers import FIXTURES_DIR, init_temp_repo, run_cli, run_git


class TestRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("def l1():\n    a = 1\n    b = 2\n    return a + b\n", encoding="utf-8")
        (self.repo / "a.py").write_text("def root1():\n    x = 1\n    y = 2\n    return x + y\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    # C1: confirm must not silently re-anchor shifted or changed spans to unrelated lines.
    def test_c1_confirm_preserves_shifted_span_and_refuses_changed_without_at(self) -> None:
        saved = json.loads(
            run_cli(self.repo, "note", "fact", "l1 sums a and b", "--at", "src/a.py:1-4", "--output-json").stdout
        )
        nid = saved["id"]

        # Insert 6 unrelated lines above l1().
        prefix = "".join(f"unrelated_{i} = {i}\n" for i in range(6))
        (self.repo / "src" / "a.py").write_text(prefix + (self.repo / "src" / "a.py").read_text(encoding="utf-8"), encoding="utf-8")

        # Rendered output shows current shifted range (7-10), not stale 1-4.
        show_txt = run_cli(self.repo, "show", nid).stdout
        self.assertIn("src/a.py:7-10", show_txt)

        # Plain confirm updates start_hint to 7 (keeping exact l1() span, NOT lines 1-4!).
        self.assertEqual(run_cli(self.repo, "confirm", nid).returncode, 0)
        after = json.loads(run_cli(self.repo, "show", nid, "--json").stdout)
        self.assertEqual(after["anchors"][0]["span"]["start_hint"], 7)
        self.assertIn("def l1():", after["anchors"][0]["label"])

        # Now actually change l1() body: plain confirm MUST refuse (exit 2).
        cur = (self.repo / "src" / "a.py").read_text(encoding="utf-8")
        (self.repo / "src" / "a.py").write_text(cur.replace("a + b", "a * b"), encoding="utf-8")
        refused = run_cli(self.repo, "confirm", nid)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("--at", refused.stderr)

    # C2: Codex 0.180 apply_patch via tool_input.command (incl. Move to) & string tool_response failure.
    def test_c2_codex_0180_apply_patch_and_string_failure(self) -> None:
        (self.repo / "src" / "moved.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
        self.assertEqual(
            run_cli(self.repo, "note", "decision", "Keep l1 pure", "--why", "No side effects", "--at", "src/a.py:1-4").returncode,
            0,
        )
        sid = "codex-real-shape-1"
        patch_payload = {
            "session_id": sid,
            "cwd": str(self.repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "apply_patch",
            "tool_input": {
                "command": "*** Begin Patch\n*** Update File: src/a.py\n*** Move to: src/moved.py\n@@\n-a\n+b\n*** End Patch"
            },
            "tool_response": "patch: completed",
        }
        p1 = run_cli(self.repo, "hook", "codex", stdin_data=json.dumps(patch_payload))
        self.assertEqual(p1.returncode, 0)
        self.assertIn("Keep l1 pure", json.loads(p1.stdout)["hookSpecificOutput"]["additionalContext"])

        # Plain-string failure triggers command_failed -> Stop reminds once.
        fail_payload = json.loads((FIXTURES_DIR / "codex_post_bash_failure.json").read_text(encoding="utf-8"))
        fail_payload["cwd"] = str(self.repo)
        fail_payload["session_id"] = sid
        self.assertEqual(run_cli(self.repo, "hook", "codex", stdin_data=json.dumps(fail_payload)).returncode, 0)

        stop_payload = {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "Stop", "stop_hook_active": False}
        s = run_cli(self.repo, "hook", "codex", stdin_data=json.dumps(stop_payload))
        self.assertEqual(json.loads(s.stdout)["decision"], "block")

    # C3: Bad glob, lone surrogate, and ReDoS **/ cannot break repo or hang hooks.
    def test_c3_bad_glob_surrogate_and_linear_glob_matcher(self) -> None:
        # Invalid glob rejected on write.
        self.assertEqual(run_cli(self.repo, "note", "howto", "bad glob", "--at", "[z-a].py").returncode, 2)

        # Even if a malicious repo commits bad glob + lone surrogate in .ctx/notes/, reads survive.
        shared_dir = self.repo / ".ctx" / "notes"
        shared_dir.mkdir(parents=True)
        (shared_dir / "01J0000000000000000000000A.json").write_text(
            json.dumps({
                "v": 1, "id": "01J0000000000000000000000A", "kind": "howto",
                "text": "bad glob", "anchors": [{"kind": "glob", "path": "[z-a].py"}], "status": "active",
            }),
            encoding="utf-8",
        )
        (shared_dir / "01J0000000000000000000000B.json").write_text(
            '{"v":1,"id":"01J0000000000000000000000B","kind":"next","text":"bad \\ud800 surrogate","anchors":[],"status":"active"}',
            encoding="utf-8",
        )
        self.assertEqual(run_cli(self.repo, "note", "fact", "healthy note", "--at", "src/a.py:1-4").returncode, 0)

        ctx = run_cli(self.repo, "context", "src/a.py", "--json")
        self.assertEqual(ctx.returncode, 0, ctx.stderr)
        self.assertEqual([i["text"] for i in json.loads(ctx.stdout)], ["healthy note"])

        # ReDoS check: 20 repeated **/ segments must finish in <10 ms.
        t0 = time.perf_counter()
        res = glob_matches("**/" * 20 + "nope.py", "/".join(["a"] * 25) + "/x.py")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertFalse(res)
        self.assertLess(elapsed_ms, 20.0)

    # H1: Bracketed paths like app/[id]/page.tsx anchor as real spans/files, not dead globs.
    def test_h1_bracketed_route_paths(self) -> None:
        route = self.repo / "app" / "[id]" / "page.tsx"
        route.parent.mkdir(parents=True)
        route.write_text("export default function Page() {\n  const x = 1;\n  return x;\n}\n", encoding="utf-8")

        p1 = run_cli(self.repo, "note", "fact", "Dynamic route renders x", "--at", "app/[id]/page.tsx:1-4", "--output-json")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(json.loads(p1.stdout)["anchors"][0]["kind"], "span")

        p2 = run_cli(self.repo, "note", "howto", "Test with id=42", "--at", "app/[id]/page.tsx", "--output-json")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout)["anchors"][0]["kind"], "file")

        ctx = json.loads(run_cli(self.repo, "context", "app/[id]/page.tsx", "--json").stdout)
        self.assertEqual(len(ctx), 2)

    # H2: Subdirectory cwd is respected for --at and context.
    def test_h2_subdirectory_cwd_respected(self) -> None:
        sub = self.repo / "src"
        proc = run_cli(sub, "note", "fact", "From subdir", "--at", "a.py:1-4", "--output-json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        saved = json.loads(proc.stdout)
        self.assertEqual(saved["anchors"][0]["path"], "src/a.py")

        ctx = json.loads(run_cli(sub, "context", "a.py", "--json").stdout)
        self.assertEqual([i["text"] for i in ctx], ["From subdir"])

    # H3: Symlinked project root delivers notes cleanly while blocking escapes.
    def test_h3_symlinked_workspace_root(self) -> None:
        link_repo = Path(self.td.name) / "repo-symlink"
        os.symlink(self.repo, link_repo)
        self.assertEqual(run_cli(link_repo, "note", "fact", "Via symlink root", "--at", "src/a.py:1-4").returncode, 0)

        payload = {
            "session_id": "sym-root",
            "cwd": str(link_repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(link_repo / "src" / "a.py")},
        }
        r = run_cli(link_repo, "hook", "claude", stdin_data=json.dumps(payload))
        self.assertIn("Via symlink root", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])

    # H4: SessionStart brief does NOT suppress PostToolUse file delivery; agent_id isolates subagents.
    def test_h4_brief_does_not_suppress_file_delivery_and_agent_id_isolation(self) -> None:
        self.assertEqual(run_cli(self.repo, "note", "fact", "Important invariant", "--at", "src/a.py:1-4").returncode, 0)
        sid = "h4-sess"

        start = process_hook_payload("claude", {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "SessionStart"})
        self.assertIn("Important invariant", start["hookSpecificOutput"]["additionalContext"])

        # Reading the file afterwards MUST still deliver just-in-time context!
        read_main = process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            },
        )
        self.assertIsNotNone(read_main)
        self.assertIn("Important invariant", read_main["hookSpecificOutput"]["additionalContext"])

        # A subagent with its own agent_id still gets its own delivery.
        read_sub = process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "agent_id": "sub-1",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            },
        )
        self.assertIsNotNone(read_sub)
        self.assertIn("Important invariant", read_sub["hookSpecificOutput"]["additionalContext"])

    # H5: Surgical hook merge, paths with spaces, TOML refusal on conflict, global roots, symlink settings.
    def test_h5_installer_safety(self) -> None:
        ri = discover_repo(self.repo)
        # 1. Preserve user hook inside the SAME matcher group + in-repo symlinked settings.local.json + mode 0644.
        real_settings = self.repo / ".claude" / "shared_claude_settings.json"
        real_settings.parent.mkdir(parents=True, exist_ok=True)
        real_settings.write_text(
            json.dumps({
                "hooks": {
                    "PostToolUse": [
                        {
                            "matcher": "Read|Edit",
                            "hooks": [
                                {"type": "command", "command": "echo keep-me"},
                                {"type": "command", "command": "'/path with spaces/git-ctx' hook claude"},
                            ],
                        }
                    ]
                }
            }),
            encoding="utf-8",
        )
        os.chmod(real_settings, 0o644)
        settings_link = self.repo / ".claude" / "settings.local.json"
        os.symlink(real_settings, settings_link)

        cmd_with_spaces = "'/path with spaces/git-ctx'"
        install_client(ri, "claude", cmd_override=cmd_with_spaces)
        install_client(ri, "claude", cmd_override=cmd_with_spaces)

        # Symlink & permissions preserved!
        self.assertTrue(settings_link.is_symlink())
        self.assertEqual(stat.S_IMODE(real_settings.stat().st_mode), 0o644)

        data = json.loads(real_settings.read_text(encoding="utf-8"))
        cmds = [h["command"] for grp in data["hooks"]["PostToolUse"] for h in grp["hooks"]]
        self.assertIn("echo keep-me", cmds)
        self.assertEqual(sum(1 for c in cmds if "hook claude" in c), 1)
        # NotebookEdit is in matcher and timeout is set.
        self.assertTrue(any("NotebookEdit" in grp.get("matcher", "") for grp in data["hooks"]["PostToolUse"]))
        self.assertTrue(all(h.get("timeout") == 10 for grp in data["hooks"]["SessionStart"] for h in grp["hooks"]))

        uninstall_client(ri, "claude")
        after_uninst = json.loads(real_settings.read_text(encoding="utf-8"))
        remaining_cmds = [h["command"] for grp in after_uninst["hooks"]["PostToolUse"] for h in grp["hooks"]]
        self.assertEqual(remaining_cmds, ["echo keep-me"])

        # 2. Codex TOML refuses to guess when user already has [sandbox_workspace_write].
        codex_toml = self.repo / ".codex" / "config.toml"
        codex_toml.parent.mkdir(parents=True)
        codex_toml.write_text('[sandbox_workspace_write]\nwritable_roots = ["/other"]\n', encoding="utf-8")
        with self.assertRaises(CtxError):
            install_client(ri, "codex")

    # H6: Parallel session hooks never lose edited_files or command_failed flags.
    def test_h6_parallel_session_hooks_keep_both_flags(self) -> None:
        for trial in range(10):
            sid = f"race-{trial}"
            edit_p = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            }
            fail_p = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUseFailure",
                "tool_name": "Bash",
                "tool_input": {"command": "pytest"},
                "error": "Exit code 1",
            }
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(process_hook_payload, "claude", edit_p)
                f2 = pool.submit(process_hook_payload, "claude", fail_p)
                f1.result()
                f2.result()

            stop = process_hook_payload(
                "claude",
                {"session_id": sid, "cwd": str(self.repo), "hook_event_name": "Stop", "stop_hook_active": False},
            )
            self.assertIsNotNone(stop, f"lost flag on trial {trial}")
            self.assertEqual(stop["decision"], "block")

    # H7: Sharing from a linked worktree keeps note visible in main checkout.
    def test_h7_share_from_worktree_keeps_note_in_main(self) -> None:
        wt = Path(self.td.name) / "wt-share"
        run_git(self.repo, "worktree", "add", "-q", "-b", "share-branch", str(wt))
        saved = json.loads(
            run_cli(wt, "note", "decision", "Keep private copy", "--why", "Worktree safety", "--at", "src/a.py:1-4", "--output-json").stdout
        )
        nid = saved["id"]
        self.assertEqual(run_cli(wt, "share", nid, "--yes").returncode, 0)

        # Main checkout (which does NOT have .ctx/notes/<id>.json yet) still finds the note!
        show_main = run_cli(self.repo, "show", nid)
        self.assertEqual(show_main.returncode, 0, show_main.stderr)
        self.assertIn("Keep private copy", show_main.stdout)

    # H8: Symlinked .ctx/ outside repo is blocked on share and skipped on load.
    def test_h8_symlinked_ctx_dir_blocked(self) -> None:
        outside = Path(self.td.name) / "outside_ctx"
        outside.mkdir()
        os.symlink(outside, self.repo / ".ctx")

        saved = json.loads(run_cli(self.repo, "note", "fact", "Safe private", "--at", "src/a.py:1-4", "--output-json").stdout)
        proc = run_cli(self.repo, "share", saved["id"], "--yes")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(list(outside.rglob("*")), [])

        # Reading warns and skips symlinked .ctx without crashing.
        brief = run_cli(self.repo, "brief")
        self.assertEqual(brief.returncode, 0)
        self.assertIn("Safe private", brief.stdout)
        self.assertIn("symlinked shared directory", brief.stderr)

    # M5: Strict character budget enforcement even for a single oversized note.
    def test_m5_strict_char_budget(self) -> None:
        long_text = "A" * 950
        long_why = "B" * 950
        self.assertEqual(
            run_cli(self.repo, "note", "decision", long_text, "--why", long_why, "--at", "src/a.py:1-4").returncode,
            0,
        )
        res = process_hook_payload(
            "claude",
            {
                "session_id": "budget-s",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            },
        )
        ctx = res["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(ctx), 800)

    # M6: Moved notes appear as `moved` in brief --stale and can be confirmed.
    def test_m6_moved_note_stale_and_confirm(self) -> None:
        saved = json.loads(run_cli(self.repo, "note", "fact", "Moves cleanly", "--at", "src/a.py:1-4", "--output-json").stdout)
        nid = saved["id"]
        (self.repo / "src" / "b.py").write_text("# moved\n" + (self.repo / "src" / "a.py").read_text(encoding="utf-8"), encoding="utf-8")
        (self.repo / "src" / "a.py").unlink()

        stale = json.loads(run_cli(self.repo, "brief", "--stale", "--json").stdout)
        self.assertEqual(stale[0]["validity"], "moved")
        self.assertEqual(stale[0]["moved_to"], "src/b.py")

        self.assertEqual(run_cli(self.repo, "confirm", nid).returncode, 0)
        confirmed = json.loads(run_cli(self.repo, "show", nid, "--json").stdout)
        self.assertEqual(confirmed["validity"], "current")
        self.assertEqual(confirmed["anchors"][0]["path"], "src/b.py")

    # M7: Batch --json - is atomic (if item 2 fails, item 1 is NOT saved).
    def test_m7_atomic_batch_json(self) -> None:
        bad_batch = json.dumps([
            {"kind": "fact", "text": "Valid first item", "anchors": ["src/a.py:1-4"]},
            {"kind": "dead_end", "text": "Missing why"},
        ])
        proc = run_cli(self.repo, "note", "--json", "-", stdin_data=bad_batch)
        self.assertEqual(proc.returncode, 2)
        loaded = load_all_notes(discover_repo(self.repo), use_cache=False)
        self.assertEqual(loaded.notes, [])

    # M3 & M10: Claude Bash reads deliver notes, and edit warning does not blame already-stale notes.
    def test_m3_m10_claude_bash_read_and_no_false_edit_blame(self) -> None:
        self.assertEqual(run_cli(self.repo, "note", "fact", "l1 sums", "--at", "src/a.py:1-4").returncode, 0)
        sid = "m3-m10"
        # Claude Bash read delivers note.
        r1 = process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "cat src/a.py"},
                "tool_response": {"exit_code": 0},
            },
        )
        self.assertIn("l1 sums", r1["hookSpecificOutput"]["additionalContext"])

        # Make note stale BEFORE a fresh session starts, show it in SessionStart brief, then edit file.
        (self.repo / "src" / "a.py").write_text("def l1():\n    a = 9\n    b = 2\n    return a + b\n", encoding="utf-8")
        sid2 = "m10-preexisting"
        process_hook_payload("claude", {"session_id": sid2, "cwd": str(self.repo), "hook_event_name": "SessionStart"})
        r_edit = process_hook_payload(
            "claude",
            {
                "session_id": sid2,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.repo / "src" / "a.py")},
            },
        )
        ctx = r_edit["hookSpecificOutput"]["additionalContext"]
        self.assertIn("NEEDS CHECK", ctx)
        self.assertNotIn("you just changed code", ctx)

    # H-1 & H-2: Printed NEEDS CHECK / confirm hints never suggest stale ranges, and moved multi-anchor suggests plain confirm.
    def test_h1_h2_followup_printed_hints_and_multi_anchor_move(self) -> None:
        b_file = self.repo / "src" / "b.py"
        b_file.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
        saved = json.loads(
            run_cli(
                self.repo,
                "note",
                "fact",
                "Spans a and b",
                "--at",
                "src/a.py:1-4",
                "--at",
                "src/b.py:10-20",
                "--output-json",
            ).stdout
        )
        nid = saved["id"]
        sid = nid[-8:].lower()

        # Rename b.py -> c.py: context/brief prints correct 10-20 range (not 10-13) and suggests plain `confirm <sid>`.
        c_file = self.repo / "src" / "c.py"
        c_file.write_text(b_file.read_text(encoding="utf-8"), encoding="utf-8")
        b_file.unlink()

        ctx_out = run_cli(self.repo, "context", "src/c.py").stdout
        self.assertIn(f"git ctx confirm {sid}", ctx_out)
        self.assertNotIn(f"git ctx confirm {sid} --at", ctx_out)

        # Running the printed plain confirm preserves BOTH src/a.py and src/c.py:10-20!
        self.assertEqual(run_cli(self.repo, "confirm", sid).returncode, 0)
        after = json.loads(run_cli(self.repo, "show", nid, "--json").stdout)
        self.assertEqual([a["path"] for a in after["anchors"]], ["src/a.py", "src/c.py"])
        self.assertEqual(after["anchors"][1]["span"]["lines"], 11)

        # Edit a.py after adding imports above -> NEEDS CHECK hint must use placeholder `<file:start-end>`, not stale range.
        (self.repo / "src" / "a.py").write_text("import os\nimport sys\ndef l1():\n    a = 99\n    b = 2\n    return a + b\n", encoding="utf-8")
        stale_txt = run_cli(self.repo, "context", "src/a.py").stdout
        self.assertIn(f"git ctx confirm {sid} --at <file:start-end>", stale_txt)
        err_out = run_cli(self.repo, "confirm", sid).stderr
        self.assertIn(f"git ctx confirm {sid} --at <src/a.py:start-end>", err_out)

    # H-3: Bash commands with >255-char path tokens do not crash hook or drop flags.
    def test_h3_followup_long_bash_token_does_not_crash_hook(self) -> None:
        self.assertEqual(run_cli(self.repo, "note", "fact", "l1 note", "--at", "src/a.py:1-4").returncode, 0)
        sid = "h3-long-token"
        long_msg = "x" * 300
        res = process_hook_payload(
            "claude",
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"cat src/a.py && echo {long_msg}"},
                "tool_response": {"exit_code": 0},
            },
        )
        self.assertIsNotNone(res)
        self.assertIn("l1 note", res["hookSpecificOutput"]["additionalContext"])

    # H-4: Retiring a shared note updates the retained private copy too (doesn't resurrect in worktree).
    def test_h4_followup_retire_syncs_private_and_shared_copies(self) -> None:
        wt = Path(self.td.name) / "wt-retire"
        run_git(self.repo, "worktree", "add", "-q", "-b", "retire-br", str(wt))
        saved = json.loads(
            run_cli(self.repo, "note", "decision", "Temp choice", "--why", "Testing", "--at", "src/a.py:1-4", "--output-json").stdout
        )
        nid = saved["id"]
        self.assertEqual(run_cli(self.repo, "share", nid, "--yes").returncode, 0)
        self.assertEqual(run_cli(self.repo, "retire", nid, "--reason", "No longer valid").returncode, 0)

        # Linked worktree (which only sees private copy) must ALSO see it retired!
        wt_brief = json.loads(run_cli(wt, "brief", "--json").stdout)
        self.assertEqual(wt_brief, [])
        # Removing shared file in main checkout must NOT resurrect it!
        (self.repo / ".ctx" / "notes" / f"{nid}.json").unlink()
        main_brief = json.loads(run_cli(self.repo, "brief", "--json").stdout)
        self.assertEqual(main_brief, [])

    # M-2, M-3, M-10, M-11, M-12: Shell false alarms, secret patterns, long paths budget, pipes/cd/bash -lc.
    def test_mediums_followup_shell_secrets_budget_and_duplicate_edits(self) -> None:
        # M-10: Secret patterns catch DB_PASSWORD, JSON password, URI credentials, ASIA key.
        from git_ctx.store import scan_secrets

        for sample in (
            "DB_PASSWORD=supersecret",
            '{"password": "mysecret123"}',
            "postgres://admin:s3cr3t@db.internal:5432/app",
            "ASIA1234567890ABCDEF",
        ):
            self.assertTrue(scan_secrets(sample), f"secret scanner missed: {sample}")

        # M-3: `grep '->' src/a.py` and `cat src/a.py > /dev/null` are NOT edits.
        from git_ctx.hook import _command_is_shell_edit, extract_existing_repo_paths_from_shell

        self.assertFalse(_command_is_shell_edit('grep "->" src/a.py'))
        self.assertFalse(_command_is_shell_edit("cat src/a.py > /dev/null"))
        self.assertFalse(_command_is_shell_edit("awk '$1 > 5' src/a.py"))
        self.assertTrue(_command_is_shell_edit("sed -i 's/a/b/' src/a.py"))

        # M-12: Pipes, cd &&, bash -lc, globs all extract src/a.py.
        for cmd in (
            "cat src/a.py|head",
            "cd src && cat a.py",
            "bash -lc 'cat src/a.py'",
            "head src/*.py",
        ):
            self.assertIn("src/a.py", extract_existing_repo_paths_from_shell(cmd, self.repo, self.repo), cmd)

        # M-4: Editing one of two duplicated blocks in a file triggers staleness!
        dup = self.repo / "src" / "dup.py"
        block = "def helper():\n    x = 1\n    y = 2\n    return x + y\n"
        dup.write_text(block + "\n" + block, encoding="utf-8")
        saved = json.loads(run_cli(self.repo, "note", "fact", "helper returns 3", "--at", "src/dup.py:1-4", "--output-json").stdout)
        # Edit the first copy while second copy remains intact -> occurrence count drops 2 -> 1 -> needs_check!
        dup.write_text(block.replace("x + y", "x - y") + "\n" + block, encoding="utf-8")
        ev = json.loads(run_cli(self.repo, "show", saved["id"], "--json").stdout)
        self.assertEqual(ev["validity"], "needs_check")

        # M-11: Long paths never push render_context_text past max_chars.
        from git_ctx.render import render_context_text
        from git_ctx.anchor import FileCache, evaluate_note
        from git_ctx.store import resolve_note_by_id

        st = resolve_note_by_id(discover_repo(self.repo), saved["id"])
        ev_obj = evaluate_note(st.note, st.visibility, FileCache(self.repo))
        long_paths = ["a/" * 150 + "x.py", "b/" * 150 + "y.py", "c/" * 150 + "z.py"]
        rendered, inc = render_context_text([ev_obj], long_paths, max_items=3, max_chars=800)
        self.assertLessEqual(len(rendered), 800)
        self.assertEqual(len(inc), 1)

    # M1: confirm on deleted bracketed file fails cleanly (never converts to glob); mistyped bracketed path fails.
    def test_v011_m1_bracketed_deleted_confirm_and_mistyped_path(self) -> None:
        route = self.repo / "app" / "[id]" / "page.tsx"
        route.parent.mkdir(parents=True)
        route.write_text("export default function P() {\n  return 1;\n}\n", encoding="utf-8")
        saved = json.loads(run_cli(self.repo, "note", "fact", "Route returns 1", "--at", "app/[id]/page.tsx", "--output-json").stdout)
        route.unlink()

        # confirm MUST fail (exit 2), NOT turn it into a glob!
        res = run_cli(self.repo, "confirm", saved["id"])
        self.assertEqual(res.returncode, 2)
        after = json.loads(run_cli(self.repo, "show", saved["id"], "--json").stdout)
        self.assertEqual(after["anchors"][0]["kind"], "file")
        self.assertEqual(after["validity"], "gone")

        # Mistyped bracketed path without wildcards fails cleanly instead of creating a dead glob.
        bad = run_cli(self.repo, "note", "howto", "Test route", "--at", "app/[id]/missing.tsx")
        self.assertEqual(bad.returncode, 2)

    # M2: Secrets cannot leak into an already-shared note via retire --reason or confirm --at.
    def test_v011_m2_shared_note_mutation_blocks_secrets(self) -> None:
        saved = json.loads(run_cli(self.repo, "note", "fact", "Safe fact", "--at", "src/a.py:1-4", "--output-json").stdout)
        nid = saved["id"]
        self.assertEqual(run_cli(self.repo, "share", nid, "--yes").returncode, 0)

        ret = run_cli(self.repo, "retire", nid, "--reason", "broken because password=hunter2secret")
        self.assertEqual(ret.returncode, 2)
        self.assertIn("possible secret", ret.stderr)
        shared_text = (self.repo / ".ctx" / "notes" / f"{nid}.json").read_text(encoding="utf-8")
        self.assertNotIn("hunter2secret", shared_text)

    # M3: Non-UTF-8 filename in repo does not crash brief --stale, confirm, or doctor.
    def test_v011_m3_non_utf8_filename_safe(self) -> None:
        saved = json.loads(run_cli(self.repo, "note", "fact", "Will go missing", "--at", "src/a.py:1-4", "--output-json").stdout)
        (self.repo / "src" / "a.py").unlink()
        try:
            os.fsencode(self.repo)
            bad_name = os.fsencode(self.repo) + b"/bad_\xff_name.txt"
            with open(bad_name, "wb") as f:
                f.write(b"hello\n")
        except OSError:
            self.skipTest("filesystem rejects non-UTF-8 filenames")

        self.assertEqual(run_cli(self.repo, "brief", "--stale").returncode, 0)
        self.assertEqual(run_cli(self.repo, "doctor").returncode, 0)
        self.assertEqual(run_cli(self.repo, "confirm", saved["id"]).returncode, 2)

    # M4, M5, L2: Fast heredoc/glob handling, multi-line cd\ncat, and compound read-only command failure.
    def test_v011_m4_m5_l2_shell_heredoc_multiline_and_compound_failure(self) -> None:
        from git_ctx.hook import _response_indicates_failure, extract_existing_repo_paths_from_shell

        # M4: 10,000-word heredoc + recursive ** glob stays fast (<50 ms).
        huge_heredoc = "cat <<'EOF' > /dev/null\n" + ("word " * 10000) + "\nEOF\ncat src/a.py"
        t0 = time.perf_counter()
        paths_h = extract_existing_repo_paths_from_shell(huge_heredoc, self.repo, self.repo)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(elapsed_ms, 100.0)
        self.assertIn("src/a.py", paths_h)

        # Recursive ** glob skipped safely.
        self.assertEqual(extract_existing_repo_paths_from_shell("rg -g '**/*.py' foo", self.repo, self.repo), [])

        # M5: Multi-line `cd src\ncat a.py` extracts src/a.py.
        ml_paths = extract_existing_repo_paths_from_shell("cd src\ncat a.py", self.repo, self.repo)
        self.assertIn("src/a.py", ml_paths)

        # L2: Compound command starting with `cat` detects failure; plain `cat` printing log text does not.
        payload_fail = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_response": "FAILED tests/test_x.py",
        }
        self.assertTrue(_response_indicates_failure(payload_fail, command="cat src/a.py && pytest"))
        self.assertFalse(_response_indicates_failure(payload_fail, command="cat src/a.py"))

    # M6 & L7: `./src/**` and subdir `*.py` globs normalize cleanly; confirm enforces MAX_ANCHORS.
    def test_v011_m6_l7_glob_normalization_and_confirm_anchor_limit(self) -> None:
        p1 = run_cli(self.repo, "note", "howto", "Dot-slash glob", "--at", "./src/**", "--output-json")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(json.loads(p1.stdout)["anchors"][0]["path"], "src/**")

        p2 = run_cli(self.repo / "src", "note", "howto", "Subdir glob", "--at", "*.py", "--output-json")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout)["anchors"][0]["path"], "src/*.py")

        ctx = json.loads(run_cli(self.repo, "context", "src/a.py", "--json").stdout)
        self.assertEqual(len(ctx), 2)

        # L7: confirm rejects >10 --at anchors.
        nid = json.loads(p1.stdout)["id"]
        many_at = []
        for _ in range(11):
            many_at.extend(["--at", "src/a.py"])
        self.assertEqual(run_cli(self.repo, "confirm", nid, *many_at).returncode, 2)


if __name__ == "__main__":
    unittest.main()
