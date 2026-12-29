"""Gate A: Performance benchmark at 1,000 notes."""

from __future__ import annotations

import json
import time
import unittest

from git_ctx.anchor import parse_and_build_anchor
from git_ctx.model import Note, SCHEMA_VERSION
from git_ctx.repo import discover_repo
from git_ctx.store import atomic_write_json
from git_ctx.ulid import new_ulid

from tests.helpers import init_temp_repo, run_cli, run_git


class TestPerformance(unittest.TestCase):
    def setUp(self) -> None:
        self.td, self.repo = init_temp_repo()
        for i in range(10):
            p = self.repo / f"mod_{i}.py"
            p.write_text(f"def fn_{i}():\n    x = {i}\n    y = x + 1\n    return y\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_warm_hook_latency_with_1000_notes(self) -> None:
        repo_info = discover_repo(self.repo)
        anchors = [parse_and_build_anchor(f"mod_{i}.py:1-4", self.repo) for i in range(10)]

        repo_info.private_notes_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1000):
            nid = new_ulid()
            note = Note(
                v=SCHEMA_VERSION,
                id=nid,
                kind="fact",
                text=f"Fact number {idx}",
                anchors=[anchors[idx % 10]],
                branch="main",
            )
            (repo_info.private_notes_dir / f"{nid}.json").write_text(
                json.dumps(note.to_dict()), encoding="utf-8"
            )

        # Warm the disposable directory cache once.
        from git_ctx.hook import process_hook_payload

        payload_obj = {
            "session_id": "perf-warm",
            "cwd": str(self.repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.repo / "mod_0.py")},
        }
        process_hook_payload("claude", payload_obj)

        core_times_ms = []
        for i in range(15):
            payload_obj["session_id"] = f"perf-core-{i}"
            t0 = time.perf_counter()
            res = process_hook_payload("claude", payload_obj)
            core_times_ms.append((time.perf_counter() - t0) * 1000)
            self.assertIsNotNone(res)

        core_times_ms.sort()
        core_p95 = core_times_ms[int(len(core_times_ms) * 0.95)]

        # Also measure 5 end-to-end CLI subprocess invocations.
        sub_times_ms = []
        for i in range(5):
            payload_obj["session_id"] = f"perf-sub-{i}"
            t0 = time.perf_counter()
            proc = run_cli(self.repo, "hook", "claude", stdin_data=json.dumps(payload_obj))
            sub_times_ms.append((time.perf_counter() - t0) * 1000)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("Fact number", proc.stdout)

        sub_times_ms.sort()
        sub_med = sub_times_ms[len(sub_times_ms) // 2]
        # Warm core hook processing of 1,000 notes stays <150 ms p95 (with headroom for shared CI runners); subprocess <1000 ms.
        self.assertLess(core_p95, 150.0, f"core p95={core_p95:.1f}ms, subprocess med={sub_med:.1f}ms")
        self.assertLess(sub_med, 1000.0, f"subprocess med={sub_med:.1f}ms")

    def test_warm_hook_latency_with_1000_distinct_files(self) -> None:
        from git_ctx.hook import process_hook_payload
        from git_ctx.model import Anchor

        repo_info = discover_repo(self.repo)
        repo_info.private_notes_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1000):
            nid = new_ulid()
            if idx < 10:
                rel = f"mod_{idx}.py"
            else:
                rel = f"dir_{idx // 50}/f_{idx}.py"
                fp = self.repo / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(f"v = {idx}\n", encoding="utf-8")
            note = Note(
                v=SCHEMA_VERSION,
                id=nid,
                kind="fact",
                text=f"Distinct file fact {idx}",
                anchors=[Anchor(kind="file", path=rel, sha256="a" * 64)],
                branch="main",
            )
            (repo_info.private_notes_dir / f"{nid}.json").write_text(json.dumps(note.to_dict()), encoding="utf-8")

        payload_obj = {
            "session_id": "perf-distinct-warm",
            "cwd": str(self.repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.repo / "mod_0.py")},
        }
        process_hook_payload("claude", payload_obj)

        times_ms = []
        for i in range(10):
            payload_obj["session_id"] = f"perf-distinct-{i}"
            t0 = time.perf_counter()
            process_hook_payload("claude", payload_obj)
            times_ms.append((time.perf_counter() - t0) * 1000)
        times_ms.sort()
        self.assertLess(times_ms[len(times_ms) // 2], 150.0, f"1000-file median={times_ms[len(times_ms)//2]:.1f}ms")


if __name__ == "__main__":
    unittest.main()
