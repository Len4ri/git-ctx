"""Gate A: Installer idempotency, preservation of existing settings, clean uninstall, and doctor."""

from __future__ import annotations

import json
import unittest

from tests.helpers import init_temp_repo, run_cli, run_git


class TestInstallAndDoctor(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "readme.txt").write_text("a\nb\nc\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_claude_install_preserves_existing_idempotent_and_uninstalls(self) -> None:
        settings = self.repo / ".claude" / "settings.local.json"
        settings.parent.mkdir(parents=True)
        original = {
            "permissions": {"allow": ["Read"]},
            "hooks": {
                "PostToolUse": [
                    {"matcher": "Write", "hooks": [{"type": "command", "command": "echo user-hook"}]}
                ]
            },
        }
        settings.write_text(json.dumps(original, indent=2), encoding="utf-8")

        # Install twice -> identical output
        self.assertEqual(run_cli(self.repo, "install", "claude").returncode, 0)
        first = settings.read_text(encoding="utf-8")
        self.assertEqual(run_cli(self.repo, "install", "claude").returncode, 0)
        second = settings.read_text(encoding="utf-8")
        self.assertEqual(first, second)

        parsed = json.loads(second)
        self.assertEqual(parsed["permissions"], {"allow": ["Read"]})
        self.assertEqual(len(parsed["hooks"]["PostToolUse"]), 2)

        # Uninstall restores original meaning cleanly
        self.assertEqual(run_cli(self.repo, "uninstall", "claude").returncode, 0)
        restored = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(restored, original)

    def test_codex_install_idempotent_and_uninstalls(self) -> None:
        toml_path = self.repo / ".codex" / "config.toml"
        toml_path.parent.mkdir(parents=True)
        toml_path.write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

        self.assertEqual(run_cli(self.repo, "install", "codex").returncode, 0)
        h1 = (self.repo / ".codex" / "hooks.json").read_text(encoding="utf-8")
        t1 = toml_path.read_text(encoding="utf-8")

        self.assertEqual(run_cli(self.repo, "install", "codex").returncode, 0)
        self.assertEqual((self.repo / ".codex" / "hooks.json").read_text(encoding="utf-8"), h1)
        self.assertEqual(toml_path.read_text(encoding="utf-8"), t1)
        self.assertIn("writable_roots", t1)
        self.assertIn('model = "gpt-6.3-astra"', t1)

        # Uninstall removes hooks.json and cleans config.toml while keeping user setting.
        self.assertEqual(run_cli(self.repo, "uninstall", "codex").returncode, 0)
        self.assertFalse((self.repo / ".codex" / "hooks.json").exists())
        self.assertEqual(toml_path.read_text(encoding="utf-8").strip(), 'model = "gpt-6.3-astra"')

    def test_doctor_succeeds(self) -> None:
        self.assertEqual(run_cli(self.repo, "install", "claude").returncode, 0)
        proc = run_cli(self.repo, "doctor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[OK]   Private store writable", proc.stdout)
        self.assertIn("Claude Code project hooks", proc.stdout)


if __name__ == "__main__":
    unittest.main()
