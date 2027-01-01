"""Regression and integration tests for v0.2.2 shell fixes and multi-client hooks (Antigravity, Cursor, Gemini, AGENTS.md)."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from git_ctx.hook import _extract_shell_edit_targets, _summarize_safe_command, process_hook_payload
from git_ctx.install import install_client, run_doctor, uninstall_client
from git_ctx.model import CtxError, ValidationError
from git_ctx.repo import discover_repo

from tests.helpers import init_temp_repo, run_cli, run_git


class TestV022ClientsAndFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text(
            "def alpha():\n    x = 1\n    y = 2\n    return x + y\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "b.py").write_text(
            "def beta():\n    p = 10\n    q = 20\n    return p + q\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_v022_bug1_readonly_tmp_redirect_not_counted_as_repo_edit(self) -> None:
        # Real-world dogfooding bug: read-only sub-agents redirecting throwaway scripts to /tmp
        # while reading repo files must NOT flip `edited_files=True` or trigger Stop reminders.
        tmp_cmd = (
            f"cd {self.repo}; cat > /tmp/diag2.py <<'E'\n"
            "import sys\nprint('src/a.py')\nE\n"
            "cat src/a.py > /tmp/out.txt"
        )
        self.assertEqual(_extract_shell_edit_targets(tmp_cmd, self.repo, self.repo), [])

        # Save a note on src/a.py so PostToolUse still delivers read context.
        run_cli(self.repo, "note", "fact", "Alpha invariant", "--at", "src/a.py:1-4")

        res = process_hook_payload(
            "claude",
            {
                "session_id": "ro-audit-1",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": tmp_cmd},
            },
        )
        self.assertIsNotNone(res)
        self.assertIn("Alpha invariant", res["hookSpecificOutput"]["additionalContext"])

        # Simulate a command failure (e.g. missing python module in /tmp script).
        process_hook_payload(
            "claude",
            {
                "session_id": "ro-audit-1",
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUseFailure",
                "tool_name": "Bash",
                "tool_input": {"command": f"cd {self.repo}; python3 /tmp/diag2.py"},
                "error": "Exit code 1",
            },
        )

        # Stop MUST stay silent because no repo file was edited!
        stop = process_hook_payload(
            "claude",
            {
                "session_id": "ro-audit-1",
                "cwd": str(self.repo),
                "hook_event_name": "Stop",
                "stop_hook_active": False,
            },
        )
        self.assertIsNone(stop)

        # H2 & B2: cd /tmp, pushd /tmp, dynamic cd, $TMPDIR, ~/, arithmetic, and 2>/dev/null or 2>&1
        # on /tmp commands are NEVER counted as repo edits (never fake file `2`)!
        for external_write in (
            "cd /tmp && echo x > d.py",
            "cd /tmp && tee out.log",
            "cd $(mktemp -d) && echo x > d.py",
            "pushd /tmp && echo x > d.py",
            "if cd /tmp; then echo x > d.py; fi",
            "{ cd /tmp; echo x > d.py; }",
            "echo x > $TMPDIR/foo",
            "echo x > ~/foo",
            "[[ 3 > 2 ]]",
            "if [[ 3 > 2 ]]; then echo ok; fi",
            "if ! [[ 3 > 2 ]]; then :; fi",
            "echo $((3 > 2))",
            "(( 3 > 2 ))",
            "perl -Ilib src/a.py",
            "cp /tmp/a /tmp/b 2>/dev/null",
            "mv /tmp/a /tmp/b 2>/dev/null",
            "tee /tmp/log 2>&1",
        ):
            self.assertEqual(
                _extract_shell_edit_targets(external_write, self.repo, self.repo),
                [],
                f"unexpected edit detected for {external_write!r}",
            )

        # B2 + clobber + sed -Ei: `cp a b 2>/dev/null` records `b` (not `2`), `>|` and `sed -Ei` work!
        self.assertEqual(
            _extract_shell_edit_targets("cp src/a.py src/b.py 2>/dev/null", self.repo, self.repo),
            ["src/b.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("echo x >| src/a.py", self.repo, self.repo),
            ["src/a.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("sed -Ei 's/1/2/' src/a.py", self.repo, self.repo),
            ["src/a.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("echo test > f", self.repo, self.repo),
            ["f"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("npm test > out.txt", self.repo, self.repo),
            ["out.txt"],
        )

        # Meanwhile, actual edits inside repo_root (incl. globs, loops, sudo, xargs) ARE detected!
        edit_cmd = f"cd {self.repo} && cat src/b.py && echo '# ok' >> src/a.py"
        self.assertEqual(_extract_shell_edit_targets(edit_cmd, self.repo, self.repo), ["src/a.py"])
        self.assertEqual(
            _extract_shell_edit_targets("sed -i 's/1/2/' src/a.py", self.repo, self.repo),
            ["src/a.py"],
        )
        self.assertEqual(
            sorted(_extract_shell_edit_targets("sed -i 's/1/2/' src/*.py", self.repo, self.repo)),
            ["src/a.py", "src/b.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("if true; then sed -i 's/1/2/' src/a.py; fi", self.repo, self.repo),
            ["src/a.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("sudo tee src/b.py", self.repo, self.repo),
            ["src/b.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("xargs -0 sed -i 's/1/2/' src/a.py", self.repo, self.repo),
            ["src/a.py"],
        )
        self.assertEqual(
            _extract_shell_edit_targets("tee src/b.py", self.repo, self.repo),
            ["src/b.py"],
        )

    def test_v022_bug2_summarize_command_skips_cd_and_export_boilerplate(self) -> None:
        self.assertEqual(
            _summarize_safe_command("cd /mnt/data/Projects/geometry-guided-nwm && pytest tests/test_wave2.py -k foo"),
            "pytest tests/test_wave2.py",
        )
        self.assertEqual(
            _summarize_safe_command("cd /repo; export CUDA_VISIBLE_DEVICES=0; python3 train.py --lr 1e-3"),
            "python3 train.py",
        )
        self.assertEqual(
            _summarize_safe_command("cd /nonexistent"),
            "cd /nonexistent",
        )
        # H1/B1: Quoted single-line & multi-line env assignments (PEM keys, JSON) MUST be stripped and never leaked!
        self.assertEqual(
            _summarize_safe_command("DB_PW='hunter2xyz' pytest t"),
            "pytest t",
        )
        self.assertEqual(
            _summarize_safe_command('DB_PW="hunter2xyz" API_X+=1 pytest t'),
            "pytest t",
        )
        self.assertEqual(
            _summarize_safe_command("DB_PW='hunter2\nxyz' pytest t"),
            "pytest t",
        )
        self.assertEqual(
            _summarize_safe_command("K='-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0' ./deploy.sh"),
            "./deploy.sh",
        )
        self.assertEqual(
            _summarize_safe_command("CFG='{\n\"user\":\"bob\",\"pw\":\"hunter2xyz\"}' ./deploy.sh"),
            "./deploy.sh",
        )
        self.assertEqual(
            _summarize_safe_command('cd /repo && curl --header "Authorization: Bearer supersecret1234567890" https://x'),
            "curl",
        )

    def test_v022_antigravity_install_hooks_preinvocation_and_user_trust(self) -> None:
        ri = discover_repo(self.repo)
        # Preserve an unrelated named hook in .agents/hooks.json.
        agents_hooks = self.repo / ".agents" / "hooks.json"
        agents_hooks.parent.mkdir(parents=True)
        agents_hooks.write_text(json.dumps({"lint-checker": {"Stop": [{"command": "echo lint"}]}}), encoding="utf-8")

        install_client(ri, "antigravity")
        data = json.loads(agents_hooks.read_text(encoding="utf-8"))
        self.assertIn("lint-checker", data)
        self.assertIn("git-ctx", data)
        self.assertIn("PreInvocation", data["git-ctx"])

        # Doctor detects Antigravity hooks.
        _, doc_lines = run_doctor(ri)
        self.assertTrue(any("Antigravity project hooks" in l and "[OK]" in l for l in doc_lines), doc_lines)

        # Save a note and test SessionStart -> PostToolUse (queues) -> PreInvocation (drains) -> Stop!
        run_cli(self.repo, "note", "fact", "Antigravity alpha note", "--at", "src/a.py:1-4")

        ss = process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "SessionStart",
            },
        )
        self.assertIsNotNone(ss)
        self.assertIn("Antigravity alpha note", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

        # PostToolUse on read_file returns None (never overwrites tool output) and queues for PreInvocation.
        pt = process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {
                    "id": "tc1",
                    "name": "read_file",
                    "args": {"Path": str(self.repo / "src" / "a.py"), "StartLine": 1, "EndLine": 4},
                },
            },
        )
        self.assertIsNone(pt)

        # PreInvocation drains the queued file note once, then is silent on the next call.
        pi1 = process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "PreInvocation",
                "invocationNum": 1,
            },
        )
        self.assertIsNotNone(pi1)
        self.assertIn("Antigravity alpha note", pi1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIsNone(
            process_hook_payload(
                "antigravity",
                {"conversationId": "agy-conv-1", "cwd": str(self.repo), "hookEventName": "PreInvocation"},
            )
        )

        # Edit + failed run_command -> Stop returns decision=continue; continuationActive=True stops loop.
        process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {"id": "tc2", "name": "edit_file", "args": {"Path": str(self.repo / "src" / "b.py")}},
            },
        )
        process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "PostToolUse",
                "toolCall": {
                    "id": "tc3",
                    "name": "run_command",
                    "args": {"CommandLine": f"cd {self.repo} && pytest tests/test_b.py"},
                },
                "error": "exit status 1",
            },
        )
        # continuationActive=True is skipped.
        self.assertIsNone(
            process_hook_payload(
                "antigravity",
                {
                    "conversationId": "agy-conv-1",
                    "cwd": str(self.repo),
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": True,
                },
            )
        )
        stop = process_hook_payload(
            "antigravity",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
        )
        self.assertIsNotNone(stop)
        self.assertEqual(stop["decision"], "continue")
        self.assertIn("pytest tests/test_b.py", stop["reason"])

        # CLI stdin mode always emits valid JSON (`{}` when no-op or empty stdin) for Antigravity!
        proc_noop = run_cli(
            self.repo,
            "hook",
            "antigravity",
            stdin_data=json.dumps({
                "conversationId": "agy-conv-1",
                "cwd": str(self.repo),
                "hookEventName": "PreInvocation",
            }),
        )
        self.assertEqual(proc_noop.returncode, 0)
        self.assertEqual(json.loads(proc_noop.stdout), {})
        proc_empty = run_cli(self.repo, "hook", "antigravity", stdin_data="")
        self.assertEqual(proc_empty.returncode, 0)
        self.assertEqual(json.loads(proc_empty.stdout), {})

        # Empty `{"git-ctx": {}}` in .agents/hooks.json does NOT silence Antigravity --user hooks!
        agents_hooks.write_text(json.dumps({"git-ctx": {}}), encoding="utf-8")
        ss_user = process_hook_payload(
            "antigravity",
            {"conversationId": "agy-user-dedup", "cwd": str(self.repo), "hookEventName": "SessionStart"},
            user_level=True,
        )
        self.assertIsNotNone(ss_user)
        agents_hooks.write_text(json.dumps({"lint-checker": {"Stop": [{"command": "echo lint"}]}}), encoding="utf-8")
        install_client(ri, "antigravity")

        # Uninstall leaves lint-checker intact.
        uninstall_client(ri, "antigravity")
        after = json.loads(agents_hooks.read_text(encoding="utf-8"))
        self.assertEqual(list(after.keys()), ["lint-checker"])

        # User-level install respects ANTIGRAVITY_CONFIG_DIR and H3/H5 boundaries.
        old_env = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
        os.environ["ANTIGRAVITY_CONFIG_DIR"] = str(Path(self.td.name) / "agy-user")
        try:
            install_client(None, "antigravity", user_level=True)
            user_file = Path(self.td.name) / "agy-user" / "hooks.json"
            self.assertTrue(user_file.is_file())
            uninstall_client(None, "antigravity", user_level=True)
        finally:
            if old_env is None:
                os.environ.pop("ANTIGRAVITY_CONFIG_DIR", None)
            else:
                os.environ["ANTIGRAVITY_CONFIG_DIR"] = old_env

    def test_v022_cursor_and_gemini_cli_hooks_and_install(self) -> None:
        ri = discover_repo(self.repo)
        run_cli(self.repo, "note", "fact", "Cursor/Gemini shared fact", "--at", "src/a.py:1-4")

        # --- Cursor (H3 + M1: no preToolUse permission override; delivers via postToolUse; handles postToolUseFailure) ---
        install_client(ri, "cursor")
        cursor_file = self.repo / ".cursor" / "hooks.json"
        cdata = json.loads(cursor_file.read_text(encoding="utf-8"))
        self.assertEqual(cdata["version"], 1)
        self.assertIn("sessionStart", cdata["hooks"])
        self.assertNotIn("preToolUse", cdata["hooks"])
        self.assertIn("postToolUse", cdata["hooks"])
        self.assertIn("postToolUseFailure", cdata["hooks"])

        cs = process_hook_payload(
            "cursor",
            {
                "conversation_id": "cur-1",
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "sessionStart",
            },
        )
        self.assertIsNotNone(cs)
        self.assertIn("Cursor/Gemini shared fact", cs["additional_context"])

        # preToolUse is a no-op for Cursor so notes are NOT consumed/suppressed before postToolUse!
        self.assertIsNone(
            process_hook_payload(
                "cursor",
                {
                    "conversation_id": "cur-1",
                    "workspace_roots": [str(self.repo)],
                    "hook_event_name": "preToolUse",
                    "tool_name": "StrReplace",
                    "tool_input": {"path": str(self.repo / "src" / "a.py")},
                },
            )
        )

        # postToolUse delivers the note via Cursor's documented `additional_context` field!
        cpost = process_hook_payload(
            "cursor",
            {
                "conversation_id": "cur-1",
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "postToolUse",
                "tool_name": "ReadFile",
                "tool_input": {"path": str(self.repo / "src" / "a.py")},
            },
        )
        self.assertIsNotNone(cpost)
        self.assertIn("Cursor/Gemini shared fact", cpost["additional_context"])

        process_hook_payload(
            "cursor",
            {
                "conversation_id": "cur-1",
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "afterFileEdit",
                "file_path": str(self.repo / "src" / "b.py"),
            },
        )
        # Documented Cursor failure path: postToolUseFailure!
        process_hook_payload(
            "cursor",
            {
                "conversation_id": "cur-1",
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "postToolUseFailure",
                "tool_name": "Shell",
                "tool_input": {"command": "pytest tests/test_b.py"},
                "tool_output": json.dumps({"exitCode": 1}),
            },
        )
        cstop = process_hook_payload(
            "cursor",
            {
                "conversation_id": "cur-1",
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "stop",
                "status": "completed",
                "loop_count": 0,
            },
        )
        self.assertIsNotNone(cstop)
        self.assertIn("followup_message", cstop)
        self.assertIn("pytest tests/test_b.py", cstop["followup_message"])
        uninstall_client(ri, "cursor")
        self.assertFalse(cursor_file.exists())

        # --- Gemini CLI (M1: detects `Exit Code: 1` inside tool_response.llmContent) ---
        install_client(ri, "gemini")
        gem_file = self.repo / ".gemini" / "settings.json"
        gdata = json.loads(gem_file.read_text(encoding="utf-8"))
        self.assertEqual(gdata["hooks"]["SessionStart"][0]["hooks"][0]["timeout"], 10000)

        gs = process_hook_payload(
            "gemini",
            {
                "session_id": "gem-1",
                "cwd": str(self.repo),
                "hook_event_name": "SessionStart",
            },
        )
        self.assertIsNotNone(gs)
        self.assertIn("Cursor/Gemini shared fact", gs["hookSpecificOutput"]["additionalContext"])

        gat = process_hook_payload(
            "gemini",
            {
                "session_id": "gem-1",
                "cwd": str(self.repo),
                "hook_event_name": "AfterTool",
                "tool_name": "read_file",
                "tool_input": {"path": str(self.repo / "src" / "a.py"), "start_line": 1, "end_line": 4},
            },
        )
        self.assertIsNotNone(gat)
        self.assertIn("Cursor/Gemini shared fact", gat["hookSpecificOutput"]["additionalContext"])

        process_hook_payload(
            "gemini",
            {
                "session_id": "gem-1",
                "cwd": str(self.repo),
                "hook_event_name": "AfterTool",
                "tool_name": "write_file",
                "tool_input": {"path": str(self.repo / "src" / "b.py")},
            },
        )
        process_hook_payload(
            "gemini",
            {
                "session_id": "gem-1",
                "cwd": str(self.repo),
                "hook_event_name": "AfterTool",
                "tool_name": "run_shell_command",
                "tool_input": {"command": "pytest tests/test_b.py"},
                "tool_response": {"llmContent": "Command failed\nExit Code: 1\n"},
            },
        )
        gaa = process_hook_payload(
            "gemini",
            {
                "session_id": "gem-1",
                "cwd": str(self.repo),
                "hook_event_name": "AfterAgent",
                "stop_hook_active": False,
            },
        )
        self.assertIsNotNone(gaa)
        self.assertEqual(gaa["decision"], "deny")
        self.assertIn("pytest tests/test_b.py", gaa["reason"])
        uninstall_client(ri, "gemini")
        self.assertFalse(gem_file.exists())

    def test_v022_universal_agents_md_install_idempotent_and_safe(self) -> None:
        ri = discover_repo(self.repo)
        agents_md = self.repo / "AGENTS.md"
        agents_md.write_text("# Team Rules\n\nKeep PRs small.\n", encoding="utf-8")

        install_client(ri, "agents")
        install_client(ri, "agents")  # idempotent
        text = agents_md.read_text(encoding="utf-8")
        self.assertEqual(text.count("<!-- git-ctx:begin -->"), 1)
        self.assertIn("Keep PRs small.", text)
        self.assertIn("git ctx brief", text)

        _, doc_lines = run_doctor(ri)
        self.assertTrue(any("AGENTS.md" in l and "[OK]" in l for l in doc_lines), doc_lines)

        uninstall_client(ri, "agents")
        self.assertEqual(agents_md.read_text(encoding="utf-8").strip(), "# Team Rules\n\nKeep PRs small.")

        # Custom --file target (e.g. CLAUDE.local.md) removed when empty after uninstall.
        install_client(ri, "agents", file_override="CLAUDE.local.md")
        self.assertTrue((self.repo / "CLAUDE.local.md").is_file())
        uninstall_client(ri, "agents", file_override="CLAUDE.local.md")
        self.assertFalse((self.repo / "CLAUDE.local.md").exists())

        # M3: Unbalanced markers refuse without deleting user text; CRLF preserved; empty file w/o block untouched.
        agents_md.write_text("<!-- git-ctx:begin -->\nImportant user notes\n", encoding="utf-8")
        with self.assertRaises(CtxError):
            install_client(ri, "agents")
        self.assertIn("Important user notes", agents_md.read_text(encoding="utf-8"))

        agents_md.write_bytes(b"# Rules\r\n\r\nLine 1\r\n")
        install_client(ri, "agents")
        self.assertIn(b"\r\n", agents_md.read_bytes())
        uninstall_client(ri, "agents")
        self.assertEqual(agents_md.read_bytes(), b"# Rules\r\n\r\nLine 1\r\n")

        empty_md = self.repo / "EMPTY.md"
        empty_md.write_text("", encoding="utf-8")
        uninstall_client(ri, "agents", file_override="EMPTY.md")
        self.assertTrue(empty_md.exists())

        # Escaping path, empty --file, .git/.ctx paths, or symlink into .git/ ALL rejected!
        with self.assertRaises(ValidationError):
            install_client(ri, "agents", file_override="")
        with self.assertRaises(ValidationError):
            install_client(ri, "agents", file_override="../escape.md")
        with self.assertRaises(ValidationError):
            install_client(ri, "agents", file_override="sub/.git/config")
        outside = Path(self.td.name) / "outside.md"
        outside.write_text("hi", encoding="utf-8")
        os.symlink(outside, self.repo / "LINK.md")
        with self.assertRaises(CtxError):
            install_client(ri, "agents", file_override="LINK.md")
        os.symlink(self.repo / ".git" / "config", self.repo / "GITLINK.md")
        with self.assertRaises(CtxError):
            install_client(ri, "agents", file_override="GITLINK.md")


if __name__ == "__main__":
    unittest.main()
