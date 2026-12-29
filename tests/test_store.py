"""Gate A: Store concurrency, resilience, worktrees, privacy, and secret scanning."""

from __future__ import annotations

import concurrent.futures
import json
import tempfile
import unittest
from pathlib import Path

from git_ctx.repo import discover_repo
from git_ctx.store import load_all_notes

from tests.helpers import init_temp_repo, run_cli, run_git


class TestStore(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        (self.repo / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n", encoding="utf-8")
        run_git(self.repo, "add", "app.py")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_20_concurrent_writers_lose_nothing(self) -> None:
        def write_one(idx: int) -> int:
            proc = run_cli(
                self.repo,
                "note",
                "fact",
                f"concurrent note {idx}",
                "--at",
                "app.py",
            )
            return proc.returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            codes = list(pool.map(write_one, range(20)))
        self.assertTrue(all(c == 0 for c in codes), codes)

        repo_info = discover_repo(self.repo)
        loaded = load_all_notes(repo_info)
        self.assertEqual(len(loaded.notes), 20)
        self.assertEqual(loaded.warnings, [])
        texts = {s.note.text for s in loaded.notes}
        self.assertEqual(len(texts), 20)

    def test_malformed_oversized_and_future_version_files_skipped(self) -> None:
        self.assertEqual(run_cli(self.repo, "note", "fact", "good note", "--at", "app.py").returncode, 0)
        notes_dir = discover_repo(self.repo).private_notes_dir

        (notes_dir / "bad.json").write_text("{truncated json", encoding="utf-8")
        (notes_dir / "future.json").write_text(
            json.dumps({"v": 99, "id": "01J00000000000000000000001", "kind": "fact", "text": "x"}),
            encoding="utf-8",
        )
        (notes_dir / "huge.json").write_text("x" * 70_000, encoding="utf-8")

        proc = run_cli(self.repo, "brief", "--json")
        self.assertEqual(proc.returncode, 0)
        items = json.loads(proc.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "good note")
        self.assertIn("warning:", proc.stderr)

    def test_worktrees_share_private_notes(self) -> None:
        wt_path = Path(self.td.name) / "wt-feature"
        run_git(self.repo, "worktree", "add", "-q", "-b", "feature", str(wt_path))

        # Write note in linked worktree, read it from main checkout.
        self.assertEqual(
            run_cli(wt_path, "note", "decision", "Use WAL mode", "--why", "Faster concurrent reads", "--at", "app.py").returncode,
            0,
        )
        ctx = run_cli(self.repo, "context", "app.py", "--json")
        self.assertEqual(ctx.returncode, 0)
        items = json.loads(ctx.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "Use WAL mode")

    def test_privacy_marker_never_leaks_to_clone(self) -> None:
        secret_marker = "PRIVATE_DO_NOT_LEAK_MARKER_948271"
        self.assertEqual(
            run_cli(
                self.repo,
                "note",
                "fact",
                f"internal scratch {secret_marker}",
                "--at",
                "app.py",
                env={"GIT_CTX_SESSION": "sess-private-123"},
            ).returncode,
            0,
        )
        pub_proc = run_cli(
            self.repo,
            "note",
            "decision",
            "Public architecture choice",
            "--why",
            "Team agreed in RFC",
            "--at",
            "app.py",
            "--output-json",
            env={"GIT_CTX_SESSION": "sess-private-456", "GIT_CTX_CLIENT": "claude-code"},
        )
        self.assertEqual(pub_proc.returncode, 0)
        pub_id = json.loads(pub_proc.stdout)["id"]

        # Share only the public decision.
        share_proc = run_cli(self.repo, "share", pub_id, "--yes")
        self.assertEqual(share_proc.returncode, 0, share_proc.stderr)

        # Verify session/client stripped from shared JSON.
        shared_file = self.repo / ".ctx" / "notes" / f"{pub_id}.json"
        shared_data = json.loads(shared_file.read_text(encoding="utf-8"))
        self.assertNotIn("session", shared_data)
        self.assertNotIn("client", shared_data)

        run_git(self.repo, "add", ".ctx")
        run_git(self.repo, "commit", "-q", "-m", "add shared decision")

        # Clone into fresh directory and verify private marker appears nowhere.
        clone_dir = Path(self.td.name) / "clone"
        run_git(self.repo, "clone", "-q", str(self.repo), str(clone_dir))
        for p in clone_dir.rglob("*"):
            if p.is_file():
                content = p.read_bytes()
                self.assertNotIn(secret_marker.encode("utf-8"), content)
                self.assertNotIn(b"sess-private-456", content)

        # Clone can retrieve the shared decision cleanly.
        ctx = run_cli(clone_dir, "context", "app.py", "--json")
        items = json.loads(ctx.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "Public architecture choice")
        self.assertEqual(items[0]["visibility"], "shared")

    def test_secret_scan_blocks_share(self) -> None:
        proc = run_cli(
            self.repo,
            "note",
            "howto",
            "Use token ghp_1234567890abcdefghijklmno for staging",
            "--at",
            "app.py",
            "--output-json",
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("possible secret detected", proc.stderr)
        nid = json.loads(proc.stdout)["id"]

        share_proc = run_cli(self.repo, "share", nid, "--yes")
        self.assertEqual(share_proc.returncode, 2)
        self.assertIn("possible secret detected", share_proc.stderr)
        self.assertFalse((self.repo / ".ctx" / "notes" / f"{nid}.json").exists())


if __name__ == "__main__":
    unittest.main()
