"""Gate A: Anchor tests (insertion, edit, CRLF, move, delete, duplicate, rebase, squash, globs)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from git_ctx.anchor import FileCache, evaluate_note, glob_matches, parse_and_build_anchor
from git_ctx.model import ValidationError
from git_ctx.repo import discover_repo
from git_ctx.store import load_all_notes

from tests.helpers import init_temp_repo, run_cli, run_git


SAMPLE_CODE = """\
export class AuthClient {
  private token: string | null = null;

  async refresh(): Promise<string> {
    const res = await fetch('/refresh');
    if (!res.ok) {
      throw new Error('refresh failed');
    }
    this.token = await res.text();
    return this.token;
  }

  logout(): void {
    this.token = null;
  }
}
"""


class TestAnchors(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        self.src = self.repo / "src" / "auth" / "client.ts"
        self.src.parent.mkdir(parents=True, exist_ok=True)
        self.src.write_text(SAMPLE_CODE, encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "initial")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_reject_short_span(self) -> None:
        with self.assertRaises(ValidationError):
            parse_and_build_anchor("src/auth/client.ts:1-2", self.repo)
        # Blank lines don't count toward minimum 3 non-blank lines.
        with self.assertRaises(ValidationError):
            parse_and_build_anchor("src/auth/client.ts:2-4", self.repo)

    def test_insertion_above_keeps_span_current(self) -> None:
        proc = run_cli(
            self.repo,
            "note",
            "fact",
            "refresh throws on non-2xx",
            "--at",
            "src/auth/client.ts:4-11",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Insert 10 lines above the anchored span.
        self.src.write_text("// header\n" * 10 + SAMPLE_CODE, encoding="utf-8")
        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        self.assertEqual(ctx.returncode, 0)
        items = json.loads(ctx.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["validity"], "current")

    def test_edit_inside_span_staleness_depends_on_kind(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws on non-2xx", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        self.assertEqual(
            run_cli(
                self.repo,
                "note",
                "dead_end",
                "localStorage polling",
                "--why",
                "loop in Safari 17",
                "--at",
                "src/auth/client.ts:4-11",
            ).returncode,
            0,
        )

        # Mutate inside the anchored span (dirty working tree).
        self.src.write_text(SAMPLE_CODE.replace("refresh failed", "token refresh error"), encoding="utf-8")
        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        self.assertEqual(ctx.returncode, 0)
        by_kind = {item["kind"]: item for item in json.loads(ctx.stdout)}
        self.assertEqual(by_kind["fact"]["validity"], "needs_check")
        self.assertEqual(by_kind["dead_end"]["validity"], "code_changed")

        # Verify NEEDS CHECK ranks first in text output.
        txt = run_cli(self.repo, "context", "src/auth/client.ts").stdout
        self.assertIn("NEEDS CHECK", txt)
        self.assertIn("code changed since", txt)
        self.assertLess(txt.index("NEEDS CHECK"), txt.index("DEAD END"))

    def test_crlf_normalization(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        # Convert file to CRLF line endings.
        self.src.write_bytes(SAMPLE_CODE.replace("\n", "\r\n").encode("utf-8"))
        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        items = json.loads(ctx.stdout)
        self.assertEqual(items[0]["validity"], "current")

    def test_move_detection_without_rename_history(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        # Delete original file and move code to a brand new untracked file.
        new_path = self.repo / "src" / "session" / "refresher.ts"
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_path.write_text("// moved module\n\n" + SAMPLE_CODE, encoding="utf-8")
        self.src.unlink()

        ctx = run_cli(self.repo, "context", "src/session/refresher.ts", "--json")
        items = json.loads(ctx.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["validity"], "moved")
        self.assertEqual(items[0]["moved_to"], "src/session/refresher.ts")

    def test_deleted_file_is_gone_and_in_stale_brief(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        self.src.unlink()
        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        self.assertEqual(json.loads(ctx.stdout), [])

        stale = run_cli(self.repo, "brief", "--stale", "--json")
        items = json.loads(stale.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["validity"], "gone")

    def test_duplicate_span_still_matches(self) -> None:
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        # Duplicate the whole code block in the file.
        self.src.write_text(SAMPLE_CODE + "\n" + SAMPLE_CODE, encoding="utf-8")
        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        self.assertEqual(json.loads(ctx.stdout)[0]["validity"], "current")

    def test_survives_rebase_and_squash(self) -> None:
        run_git(self.repo, "checkout", "-q", "-b", "feat")
        other = self.repo / "other.txt"
        other.write_text("one\n", encoding="utf-8")
        run_git(self.repo, "add", "other.txt")
        run_git(self.repo, "commit", "-q", "-m", "feat 1")
        self.assertEqual(
            run_cli(self.repo, "note", "fact", "refresh throws", "--at", "src/auth/client.ts:4-11").returncode,
            0,
        )
        other.write_text("two\n", encoding="utf-8")
        run_git(self.repo, "add", "other.txt")
        run_git(self.repo, "commit", "-q", "-m", "feat 2")

        # Advance main and rebase feat onto main.
        run_git(self.repo, "checkout", "-q", "main")
        (self.repo / "main_only.txt").write_text("m\n", encoding="utf-8")
        run_git(self.repo, "add", "main_only.txt")
        run_git(self.repo, "commit", "-q", "-m", "main commit")
        run_git(self.repo, "checkout", "-q", "feat")
        run_git(self.repo, "rebase", "-q", "main")

        # Squash feat commits into one commit on main.
        run_git(self.repo, "checkout", "-q", "main")
        run_git(self.repo, "merge", "-q", "--squash", "feat")
        run_git(self.repo, "commit", "-q", "-m", "squashed feat")

        ctx = run_cli(self.repo, "context", "src/auth/client.ts", "--json")
        items = json.loads(ctx.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["validity"], "current")

    def test_glob_matching(self) -> None:
        self.assertTrue(glob_matches("src/auth/**", "src/auth/client.ts"))
        self.assertTrue(glob_matches("src/auth/**", "src/auth/deep/nested/file.ts"))
        self.assertFalse(glob_matches("src/auth/**", "src/billing/client.ts"))
        self.assertTrue(glob_matches("**/*.ts", "a/b/c.ts"))
        self.assertTrue(glob_matches("**/*.ts", "root.ts"))
        self.assertFalse(glob_matches("src/*.ts", "src/auth/client.ts"))


if __name__ == "__main__":
    unittest.main()
