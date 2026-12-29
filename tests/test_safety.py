"""Gate A: Safety tests (path traversal, symlink escape, terminal escape sanitization)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from git_ctx.render import DATA_FRAMING_HEADER

from tests.helpers import init_temp_repo, run_cli, run_git


class TestSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "safe.py").write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
        run_git(self.repo, "add", "safe.py")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_path_traversal_rejected(self) -> None:
        for bad in ("../../etc/passwd", "/etc/passwd", "../outside.txt", ".git/config"):
            proc = run_cli(self.repo, "note", "fact", "bad path", "--at", bad)
            self.assertEqual(proc.returncode, 2, f"expected exit 2 for {bad}, got {proc.returncode}")

    def test_symlink_escape_rejected(self) -> None:
        outside = Path(self.td.name) / "outside_secret.txt"
        outside.write_text("line1\nline2\nline3\n", encoding="utf-8")
        link = self.repo / "sneaky_link.txt"
        os.symlink(outside, link)

        proc = run_cli(self.repo, "note", "fact", "symlink leak", "--at", "sneaky_link.txt")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("escapes repository root", proc.stderr)

    def test_ansi_and_control_chars_sanitized_in_output(self) -> None:
        payload = "Normal text \x1b[31mRED_INJECT\x1b[0m \x07bell\x1b]0;pwned\x07 end"
        proc = run_cli(self.repo, "note", "fact", payload, "--at", "safe.py")
        self.assertEqual(proc.returncode, 0)

        for cmd in (("context", "safe.py"), ("brief",), ("brief", "--markdown")):
            out = run_cli(self.repo, *cmd).stdout
            self.assertIn(DATA_FRAMING_HEADER, out)
            self.assertNotIn("\x1b", out)
            self.assertNotIn("\x07", out)
            self.assertIn("RED_INJECT", out)


if __name__ == "__main__":
    unittest.main()
