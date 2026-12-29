"""Gate A: Hook adapter tests using captured Claude payloads and Codex 0.180 payload shapes."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FIXTURES_DIR, init_temp_repo, run_cli, run_git


def _load_fixture(name: str, repo: Path, **overrides) -> str:
    data = json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
    data["cwd"] = str(repo)
    if isinstance(data.get("tool_input"), dict) and "file_path" in data["tool_input"]:
        data["tool_input"]["file_path"] = str(repo / "src" / "auth" / "client.ts")
    data.update(overrides)
    return json.dumps(data)


class TestHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        self.src = self.repo / "src" / "auth" / "client.ts"
        self.src.parent.mkdir(parents=True, exist_ok=True)
        self.src.write_text("line1()\nline2()\nline3()\nline4()\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_claude_session_start_empty_hint_and_with_note(self) -> None:
        # Empty repo gives one-line hint.
        p1 = run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=_load_fixture("claude_session_start.json", self.repo, session_id="s1"),
        )
        self.assertEqual(p1.returncode, 0)
        out1 = json.loads(p1.stdout)
        self.assertEqual(out1["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("git-ctx active", out1["hookSpecificOutput"]["additionalContext"])

        # Seed a note and start fresh session.
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "Token expires in 5m", "--at", "src/auth/client.ts:1-4").returncode,
            0,
        )
        p2 = run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=_load_fixture("claude_session_start.json", self.repo, session_id="s2"),
        )
        out2 = json.loads(p2.stdout)
        self.assertIn("Token expires in 5m", out2["hookSpecificOutput"]["additionalContext"])

    def test_claude_read_dedup_validity_change_and_compact_reset(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "Token expires in 5m", "--at", "src/auth/client.ts:1-4").returncode,
            0,
        )
        read_payload = _load_fixture("claude_post_read.json", self.repo, session_id="s-dedup")

        # 1st read delivers note.
        r1 = run_cli(self.repo, "hook", "claude", stdin_data=read_payload)
        self.assertEqual(r1.returncode, 0)
        self.assertIn("Token expires in 5m", json.loads(r1.stdout)["hookSpecificOutput"]["additionalContext"])

        # 2nd read in same session is deduplicated (silent).
        r2 = run_cli(self.repo, "hook", "claude", stdin_data=read_payload)
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout.strip(), "")

        # Editing the file changes validity -> NEEDS CHECK reappears with edit warning!
        self.src.write_text("line1()\nCHANGED()\nline3()\nline4()\n", encoding="utf-8")
        edit_payload = _load_fixture("claude_post_edit.json", self.repo, session_id="s-dedup")
        r3 = run_cli(self.repo, "hook", "claude", stdin_data=edit_payload)
        ctx3 = json.loads(r3.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("NEEDS CHECK", ctx3)
        self.assertIn("you just changed code", ctx3)

        # Compact clears shown map -> note reappears on SessionStart(compact).
        compact_payload = _load_fixture("claude_session_start.json", self.repo, session_id="s-dedup", source="compact")
        r4 = run_cli(self.repo, "hook", "claude", stdin_data=compact_payload)
        self.assertIn("Token expires in 5m", json.loads(r4.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_stop_hook_gating_and_loop_guard(self) -> None:
        sid = "s-stop-test"
        # Edit only, no failure -> Stop is silent.
        run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_post_edit.json", self.repo, session_id=sid))
        s1 = run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_stop.json", self.repo, session_id=sid))
        self.assertEqual(s1.stdout.strip(), "")

        # Add a Bash failure -> Stop blocks ONCE with gentle reminder.
        run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=_load_fixture("claude_post_bash_failure.json", self.repo, session_id=sid),
        )
        # If stop_hook_active is true, never block!
        s_guard = run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=_load_fixture("claude_stop.json", self.repo, session_id=sid, stop_hook_active=True),
        )
        self.assertEqual(s_guard.stdout.strip(), "")

        # First real Stop reminds once.
        s2 = run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_stop.json", self.repo, session_id=sid))
        out2 = json.loads(s2.stdout)
        self.assertEqual(out2["decision"], "block")
        self.assertIn("saving nothing is completely fine", out2["reason"])

        # Second Stop in same session stays silent.
        s3 = run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_stop.json", self.repo, session_id=sid))
        self.assertEqual(s3.stdout.strip(), "")

    def test_stop_silent_when_note_was_saved(self) -> None:
        sid = "s-saved"
        run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_post_edit.json", self.repo, session_id=sid))
        run_cli(
            self.repo,
            "hook",
            "claude",
            stdin_data=_load_fixture("claude_post_bash_failure.json", self.repo, session_id=sid),
        )
        # Successful Bash running `git ctx note ...` marks note_saved=True.
        bash_note = json.dumps(
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": 'git ctx note fact "learned" --at src/auth/client.ts'},
                "tool_response": {"exit_code": 0},
            }
        )
        run_cli(self.repo, "hook", "claude", stdin_data=bash_note)
        s = run_cli(self.repo, "hook", "claude", stdin_data=_load_fixture("claude_stop.json", self.repo, session_id=sid))
        self.assertEqual(s.stdout.strip(), "")

    def test_codex_bash_and_apply_patch_extraction(self) -> None:
        self.assertEqual(
            run_cli(
                self.repo,
                "note",
                "dead_end",
                "Polling localStorage",
                "--why",
                "Safari loop",
                "--at",
                "src/auth/client.ts:1-4",
            ).returncode,
            0,
        )
        p1 = run_cli(
            self.repo,
            "hook",
            "codex",
            stdin_data=_load_fixture("codex_post_bash.json", self.repo, session_id="cx-1"),
        )
        self.assertIn("Polling localStorage", json.loads(p1.stdout)["hookSpecificOutput"]["additionalContext"])

        p2 = run_cli(
            self.repo,
            "hook",
            "codex",
            stdin_data=_load_fixture("codex_post_apply_patch.json", self.repo, session_id="cx-2"),
        )
        self.assertIn("Polling localStorage", json.loads(p2.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_fail_open_on_garbage_and_non_repo(self) -> None:
        p1 = run_cli(self.repo, "hook", "claude", stdin_data="{not valid json!!!")
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stdout, "")

        with tempfile.TemporaryDirectory() as non_repo:
            p2 = run_cli(
                Path(non_repo),
                "hook",
                "claude",
                stdin_data=json.dumps({"cwd": non_repo, "hook_event_name": "SessionStart", "session_id": "x"}),
            )
            self.assertEqual(p2.returncode, 0)
            self.assertEqual(p2.stdout, "")


if __name__ == "__main__":
    unittest.main()
