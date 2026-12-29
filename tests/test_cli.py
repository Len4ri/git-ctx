"""Gate A: End-to-end CLI command and exit-code tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import init_temp_repo, run_cli, run_git


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "lib.py").write_text(
            "def add(a, b):\n    # simple\n    res = a + b\n    return res\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", "lib.py")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_exit_code_3_outside_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as non_repo:
            proc = run_cli(Path(non_repo), "brief")
            self.assertEqual(proc.returncode, 3)

    def test_validation_errors_exit_2_with_example(self) -> None:
        # dead_end missing --why
        p1 = run_cli(self.repo, "note", "dead_end", "Tried X", "--at", "lib.py")
        self.assertEqual(p1.returncode, 2)
        self.assertIn("example:", p1.stderr)

        # decision missing --why
        p2 = run_cli(self.repo, "note", "decision", "Use Y", "--at", "lib.py")
        self.assertEqual(p2.returncode, 2)
        self.assertIn("example:", p2.stderr)

        # fact missing --at
        p3 = run_cli(self.repo, "note", "fact", "Something true")
        self.assertEqual(p3.returncode, 2)
        self.assertIn("example:", p3.stderr)

    def test_batch_json_stdin_show_confirm_retire(self) -> None:
        batch = json.dumps(
            [
                {"kind": "fact", "text": "add returns sum", "anchors": ["lib.py:1-4"]},
                {"kind": "next", "text": "Add subtraction helper"},
            ]
        )
        proc = run_cli(self.repo, "note", "--json", "-", "--output-json", stdin_data=batch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        saved = json.loads(proc.stdout)
        self.assertEqual(len(saved), 2)
        fact_id = saved[0]["id"]
        next_id = saved[1]["id"]

        # show by 8-char short ID (random tail avoids same-millisecond ULID collisions)
        show = run_cli(self.repo, "show", fact_id[-8:])
        self.assertEqual(show.returncode, 0, show.stderr)
        self.assertIn("add returns sum", show.stdout)

        # Mutate lib.py -> fact becomes needs_check -> plain confirm refuses (C1); confirm --at re-anchors to current.
        (self.repo / "lib.py").write_text(
            "def add(a, b):\n    # updated\n    res = a + b + 0\n    return res\n",
            encoding="utf-8",
        )
        self.assertEqual(json.loads(run_cli(self.repo, "show", fact_id, "--json").stdout)["validity"], "needs_check")
        self.assertEqual(run_cli(self.repo, "confirm", fact_id[-8:]).returncode, 2)
        self.assertEqual(run_cli(self.repo, "confirm", fact_id[-8:], "--at", "lib.py:1-4").returncode, 0)
        self.assertEqual(json.loads(run_cli(self.repo, "show", fact_id, "--json").stdout)["validity"], "current")

        # Retire note
        ret = run_cli(self.repo, "retire", next_id[-8:], "--reason", "Completed")
        self.assertEqual(ret.returncode, 0)
        brief_items = json.loads(run_cli(self.repo, "brief", "--json").stdout)
        self.assertEqual([i["id"] for i in brief_items], [fact_id])

        # Markdown handoff includes dirty status and section
        md = run_cli(self.repo, "brief", "--markdown").stdout
        self.assertIn("# git-ctx handoff (main @", md)
        self.assertIn("dirty", md)
        self.assertIn("add returns sum", md)

    def test_next_note_is_branch_scoped(self) -> None:
        self.assertEqual(run_cli(self.repo, "note", "next", "Finish main task").returncode, 0)
        run_git(self.repo, "checkout", "-q", "-b", "other-branch")
        self.assertEqual(run_cli(self.repo, "note", "next", "Finish other task").returncode, 0)

        items = json.loads(run_cli(self.repo, "brief", "--json").stdout)
        self.assertEqual([i["text"] for i in items], ["Finish other task"])


if __name__ == "__main__":
    unittest.main()
