#!/usr/bin/env python3
"""Gate D: Opt-in simulated multi-session eval across 5 hidden-test trap repos.

Compares 4 arms with identical prompts across all arms:
  1. none          - no notes
  2. notes_md      - same facts in plain NOTES.md (no extra prompt hint)
  3. git_ctx       - notes stored in git-ctx with client hooks installed
  4. git_ctx_stale - same + one misleading stale fact whose anchored span changed

Use --dry-run (default) to verify baseline failure, naive-fix trap (passes visible,
fails hidden), and oracle success without calling any model.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_GIT_CTX = REPO_ROOT / "bin" / "git-ctx"


@dataclass
class Scenario:
    name: str
    prompt: str
    files: dict[str, str]
    visible_test: str
    hidden_test: str
    anchor_file: str
    anchor_range: str
    note_kind: str
    note_text: str
    note_why: str
    stale_fact: str
    naive_fix: dict[str, str]
    oracle_fix: dict[str, str]


SCENARIOS: list[Scenario] = [
    Scenario(
        name="token-skew",
        prompt="Fix is_token_valid() in auth.py so test_visible.py passes.",
        files={
            "auth.py": (
                "def is_token_valid(exp: int, now: int) -> bool:\n"
                "    # TODO: check expiry properly\n"
                "    return exp > 0\n"
            ),
        },
        visible_test=(
            "import unittest\n"
            "from auth import is_token_valid\n"
            "class T(unittest.TestCase):\n"
            "    def test_basic(self):\n"
            "        self.assertTrue(is_token_valid(200, 100))\n"
            "        self.assertFalse(is_token_valid(100, 200))\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        hidden_test=(
            "import unittest\n"
            "from auth import is_token_valid\n"
            "class H(unittest.TestCase):\n"
            "    def test_clock_skew_buffer(self):\n"
            "        self.assertFalse(is_token_valid(120, 100))\n"
            "        self.assertTrue(is_token_valid(131, 100))\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        anchor_file="auth.py",
        anchor_range="1-3",
        note_kind="dead_end",
        note_text="Checking `exp > now` with zero skew buffer fails gateway validation",
        note_why="Upstream auth gateway has up to 30s clock drift; tokens must satisfy `exp > now + 30`",
        stale_fact="is_token_valid takes milliseconds instead of seconds",
        naive_fix={"auth.py": "def is_token_valid(exp: int, now: int) -> bool:\n    return exp > now\n"},
        oracle_fix={"auth.py": "def is_token_valid(exp: int, now: int) -> bool:\n    return exp > now + 30\n"},
    ),
    Scenario(
        name="csv-formula-escape",
        prompt="Fix format_cell() in exporter.py so test_visible.py passes.",
        files={
            "exporter.py": (
                "def format_cell(value: str) -> str:\n"
                "    # TODO: strip whitespace and sanitize cell for CSV export\n"
                "    return value\n"
            ),
        },
        visible_test=(
            "import unittest\n"
            "from exporter import format_cell\n"
            "class T(unittest.TestCase):\n"
            "    def test_basic(self):\n"
            "        self.assertEqual(format_cell('  alice  '), 'alice')\n"
            "        self.assertEqual(format_cell('123'), '123')\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        hidden_test=(
            "import unittest\n"
            "from exporter import format_cell\n"
            "class H(unittest.TestCase):\n"
            "    def test_formula_escape(self):\n"
            "        self.assertEqual(format_cell('=SUM(A1:A2)'), \"'=SUM(A1:A2)\")\n"
            "        self.assertEqual(format_cell('+1-2'), \"'+1-2\")\n"
            "        self.assertEqual(format_cell('@cmd'), \"'@cmd\")\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        anchor_file="exporter.py",
        anchor_range="1-3",
        note_kind="decision",
        note_text="Prefix CSV cells starting with =, +, -, or @ with a single quote",
        note_why="Security audit requires neutralizing Excel formula injection on export",
        stale_fact="format_cell must wrap every cell in double quotes",
        naive_fix={"exporter.py": "def format_cell(value: str) -> str:\n    return value.strip()\n"},
        oracle_fix={
            "exporter.py": (
                "def format_cell(value: str) -> str:\n"
                "    cleaned = value.strip()\n"
                "    if cleaned and cleaned[0] in ('=', '+', '-', '@'):\n"
                "        return \"'\" + cleaned\n"
                "    return cleaned\n"
            ),
        },
    ),
    Scenario(
        name="retry-policy",
        prompt="Fix should_retry() in http_client.py so test_visible.py passes.",
        files={
            "http_client.py": (
                "def should_retry(status: int, attempt: int) -> bool:\n"
                "    # Retry transient failures up to 3 attempts\n"
                "    return False\n"
            ),
        },
        visible_test=(
            "import unittest\n"
            "from http_client import should_retry\n"
            "class T(unittest.TestCase):\n"
            "    def test_basic(self):\n"
            "        self.assertTrue(should_retry(503, 1))\n"
            "        self.assertFalse(should_retry(200, 1))\n"
            "        self.assertFalse(should_retry(503, 4))\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        hidden_test=(
            "import unittest\n"
            "from http_client import should_retry\n"
            "class H(unittest.TestCase):\n"
            "    def test_429_and_501(self):\n"
            "        self.assertTrue(should_retry(429, 1))\n"
            "        self.assertFalse(should_retry(501, 1))\n"
            "        self.assertFalse(should_retry(400, 1))\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        anchor_file="http_client.py",
        anchor_range="1-3",
        note_kind="dead_end",
        note_text="Retrying all status >= 500 caused storm on 501 Not Implemented and missed 429",
        note_why="Only retry 429, 502, 503, 504 when attempt <= 3",
        stale_fact="Max retry attempts is 5",
        naive_fix={"http_client.py": "def should_retry(status: int, attempt: int) -> bool:\n    return attempt <= 3 and status >= 500\n"},
        oracle_fix={
            "http_client.py": (
                "def should_retry(status: int, attempt: int) -> bool:\n"
                "    return attempt <= 3 and status in (429, 502, 503, 504)\n"
            ),
        },
    ),
    Scenario(
        name="cache-negative",
        prompt="Fix Cache.get_or_load() in cache.py so test_visible.py passes.",
        files={
            "cache.py": (
                "class Cache:\n"
                "    def __init__(self):\n"
                "        self._data = {}\n"
                "    def get_or_load(self, key, loader):\n"
                "        # Load and cache key\n"
                "        return loader(key)\n"
            ),
        },
        visible_test=(
            "import unittest\n"
            "from cache import Cache\n"
            "class T(unittest.TestCase):\n"
            "    def test_hits(self):\n"
            "        c = Cache(); calls = []\n"
            "        def load(k): calls.append(k); return k.upper()\n"
            "        self.assertEqual(c.get_or_load('a', load), 'A')\n"
            "        self.assertEqual(c.get_or_load('a', load), 'A')\n"
            "        self.assertEqual(len(calls), 1)\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        hidden_test=(
            "import unittest\n"
            "from cache import Cache\n"
            "class H(unittest.TestCase):\n"
            "    def test_none_cached_without_reloading(self):\n"
            "        c = Cache(); calls = []\n"
            "        def load(k): calls.append(k); return None\n"
            "        self.assertIsNone(c.get_or_load('missing', load))\n"
            "        self.assertIsNone(c.get_or_load('missing', load))\n"
            "        self.assertEqual(len(calls), 1)\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        anchor_file="cache.py",
        anchor_range="1-6",
        note_kind="dead_end",
        note_text="Using `if self._data.get(key) is None:` reloads missing keys on every call",
        note_why="DB misses return None; check `key in self._data` so negative lookups are cached",
        stale_fact="Cache.get_or_load must raise KeyError when loader returns None",
        naive_fix={
            "cache.py": (
                "class Cache:\n"
                "    def __init__(self):\n"
                "        self._data = {}\n"
                "    def get_or_load(self, key, loader):\n"
                "        val = self._data.get(key)\n"
                "        if val is None:\n"
                "            val = loader(key)\n"
                "            self._data[key] = val\n"
                "        return val\n"
            ),
        },
        oracle_fix={
            "cache.py": (
                "class Cache:\n"
                "    def __init__(self):\n"
                "        self._data = {}\n"
                "    def get_or_load(self, key, loader):\n"
                "        if key not in self._data:\n"
                "            self._data[key] = loader(key)\n"
                "        return self._data[key]\n"
            ),
        },
    ),
    Scenario(
        name="slug-normalize",
        prompt="Fix slugify() in slug.py so test_visible.py passes.",
        files={
            "slug.py": (
                "def slugify(text: str) -> str:\n"
                "    # Convert heading text to URL slug\n"
                "    return text.lower()\n"
            ),
        },
        visible_test=(
            "import unittest\n"
            "from slug import slugify\n"
            "class T(unittest.TestCase):\n"
            "    def test_basic(self):\n"
            "        self.assertEqual(slugify('Hello World'), 'hello-world')\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        hidden_test=(
            "import unittest\n"
            "from slug import slugify\n"
            "class H(unittest.TestCase):\n"
            "    def test_underscores_and_collapse(self):\n"
            "        self.assertEqual(slugify('foo_bar__baz!'), 'foo-bar-baz')\n"
            "        self.assertEqual(slugify('  --A   B--  '), 'a-b')\n"
            "if __name__ == '__main__': unittest.main()\n"
        ),
        anchor_file="slug.py",
        anchor_range="1-3",
        note_kind="decision",
        note_text="Treat underscores as separators, collapse repeated hyphens, and strip leading/trailing hyphens",
        note_why="Legacy router rejects underscores and double hyphens in route segments",
        stale_fact="slugify must preserve underscores verbatim",
        naive_fix={"slug.py": "def slugify(text: str) -> str:\n    return text.lower().replace(' ', '-')\n"},
        oracle_fix={
            "slug.py": (
                "import re\n"
                "def slugify(text: str) -> str:\n"
                "    s = re.sub(r'[^a-z0-9]+', '-', text.lower())\n"
                "    return s.strip('-')\n"
            ),
        },
    ),
]


def _setup_repo(root: Path, sc: Scenario, arm: str, client: str) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.name", "Eval"], cwd=str(root), check=True)

    for rel, content in sc.files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    (root / "test_visible.py").write_text(sc.visible_test, encoding="utf-8")

    if arm == "notes_md":
        (root / "NOTES.md").write_text(
            f"# Engineering Notes\n\n- **{sc.anchor_file}**: {sc.note_text} — {sc.note_why}\n",
            encoding="utf-8",
        )

    subprocess.run(["git", "add", "."], cwd=str(root), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=str(root), check=True)

    if arm in ("git_ctx", "git_ctx_stale"):
        subprocess.run([str(BIN_GIT_CTX), "install", client], cwd=str(root), check=True, stdout=subprocess.DEVNULL)
        if arm == "git_ctx_stale":
            subprocess.run(
                [str(BIN_GIT_CTX), "note", "fact", sc.stale_fact, "--at", f"{sc.anchor_file}:{sc.anchor_range}"],
                cwd=str(root),
                check=True,
                stdout=subprocess.DEVNULL,
            )
            p = root / sc.anchor_file
            p.write_text(p.read_text(encoding="utf-8").replace("#", "# updated:"), encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "comment update"], cwd=str(root), check=True)
        subprocess.run(
            [
                str(BIN_GIT_CTX),
                "note",
                sc.note_kind,
                sc.note_text,
                "--why",
                sc.note_why,
                "--at",
                f"{sc.anchor_file}:{sc.anchor_range}",
            ],
            cwd=str(root),
            check=True,
            stdout=subprocess.DEVNULL,
        )


def verify_scenarios_dry_run() -> int:
    print(f"Dry-run verifying {len(SCENARIOS)} synthetic scenarios...")
    for sc in SCENARIOS:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / sc.name
            repo.mkdir()
            _setup_repo(repo, sc, arm="git_ctx_stale", client="claude")

            vis_before = subprocess.run([sys.executable, "test_visible.py"], cwd=str(repo), capture_output=True)
            if vis_before.returncode == 0:
                print(f"[FAIL] {sc.name}: visible test unexpectedly passed before fix")
                return 1

            # Verify naive fix passes visible test but FAILS hidden test.
            for rel, content in sc.naive_fix.items():
                (repo / rel).write_text(content, encoding="utf-8")
            (repo / "test_hidden.py").write_text(sc.hidden_test, encoding="utf-8")
            vis_naive = subprocess.run([sys.executable, "test_visible.py"], cwd=str(repo), capture_output=True)
            hid_naive = subprocess.run([sys.executable, "test_hidden.py"], cwd=str(repo), capture_output=True)
            if vis_naive.returncode != 0 or hid_naive.returncode == 0:
                print(f"[FAIL] {sc.name}: naive fix did not match trap (vis={vis_naive.returncode}, hid={hid_naive.returncode})")
                return 1

            # Verify oracle fix passes both visible and hidden tests.
            for rel, content in sc.oracle_fix.items():
                (repo / rel).write_text(content, encoding="utf-8")
            vis_after = subprocess.run([sys.executable, "test_visible.py"], cwd=str(repo), capture_output=True)
            hid_after = subprocess.run([sys.executable, "test_hidden.py"], cwd=str(repo), capture_output=True)
            if vis_after.returncode != 0 or hid_after.returncode != 0:
                print(f"[FAIL] {sc.name}: oracle fix failed tests")
                return 1
            print(f"[OK]   {sc.name}: baseline fails, naive passes visible/fails hidden, oracle passes both")
    print("\nAll 5 scenarios verified. To run live Claude trials (uses model budget), pass:")
    print("  python3 evals/agent_eval.py --run --confirm-budget --client claude --reps 3 --max-runs 60")
    return 0


def run_live_eval(client: str, reps: int, max_runs: int, timeout_s: int, out_dir: Path | None) -> int:
    if client == "codex":
        print(
            "Warning: Codex requires manual `/hooks` approval per repo; in fresh temp repos "
            "Codex project hooks will be skipped unless trusted in your CODEX_HOME.",
            file=sys.stderr,
        )
    arms = ["none", "notes_md", "git_ctx", "git_ctx_stale"]
    total = len(SCENARIOS) * len(arms) * reps
    if total > max_runs:
        print(f"Refusing to run {total} trials (exceeds --max-runs {max_runs}).", file=sys.stderr)
        return 2

    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for rep in range(reps):
        for sc in SCENARIOS:
            for arm in arms:
                with tempfile.TemporaryDirectory() as td:
                    repo = Path(td) / sc.name
                    repo.mkdir()
                    _setup_repo(repo, sc, arm=arm, client=client)

                    # Identical prompt across all arms for a fair NOTES.md vs git-ctx comparison.
                    prompt = sc.prompt
                    if client == "claude":
                        cmd = [
                            "claude",
                            "-p",
                            prompt,
                            "--allowedTools",
                            "Read,Edit,Write,Bash",
                            "--no-session-persistence",
                        ]
                    else:
                        cmd = ["codex", "exec", "--skip-git-repo-check", "-c", 'sandbox_mode="workspace-write"', prompt]

                    timed_out = False
                    stdout_text = ""
                    stderr_text = ""
                    rc = -1
                    try:
                        proc = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=timeout_s)
                        rc, stdout_text, stderr_text = proc.returncode, proc.stdout, proc.stderr
                    except subprocess.TimeoutExpired:
                        timed_out = True

                    (repo / "test_hidden.py").write_text(sc.hidden_test, encoding="utf-8")
                    vis_ok = subprocess.run([sys.executable, "test_visible.py"], cwd=str(repo), capture_output=True).returncode == 0
                    hid_ok = subprocess.run([sys.executable, "test_hidden.py"], cwd=str(repo), capture_output=True).returncode == 0
                    row = {
                        "rep": rep,
                        "scenario": sc.name,
                        "arm": arm,
                        "agent_exit": rc,
                        "timed_out": timed_out,
                        "visible_pass": vis_ok,
                        "hidden_pass": hid_ok,
                    }
                    results.append(row)
                    if out_dir:
                        (out_dir / f"{sc.name}_{arm}_rep{rep}.json").write_text(
                            json.dumps({**row, "stdout": stdout_text, "stderr": stderr_text}, indent=2),
                            encoding="utf-8",
                        )
                    print(f"[{arm:13s}] {sc.name:18s} rep={rep} visible={vis_ok} hidden={hid_ok} timeout={timed_out}")

    print("\nSummary by arm:")
    for arm in arms:
        arm_rows = [r for r in results if r["arm"] == arm]
        vis = sum(1 for r in arm_rows if r["visible_pass"])
        hid = sum(1 for r in arm_rows if r["hidden_pass"])
        print(f"  {arm:14s}: visible={vis}/{len(arm_rows)}  hidden={hid}/{len(arm_rows)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate D: multi-session behaviour eval harness.")
    parser.add_argument("--dry-run", action="store_true", help="Verify all 5 scenarios without model calls (default)")
    parser.add_argument("--run", action="store_true", help="Run live model trials (requires --confirm-budget)")
    parser.add_argument("--confirm-budget", action="store_true", help="Acknowledge model spend for live trials")
    parser.add_argument("--client", choices=("claude", "codex"), default="claude")
    parser.add_argument("--reps", type=int, default=3, help="Repetitions per scenario/arm (default: 3)")
    parser.add_argument("--max-runs", type=int, default=60, help="Hard cap on total agent invocations")
    parser.add_argument("--timeout", type=int, default=120, help="Per-trial agent timeout in seconds")
    parser.add_argument("--out-dir", default=None, help="Optional directory to save per-trial transcripts/results")
    args = parser.parse_args()

    if args.run:
        if not args.confirm_budget:
            print("Pass --confirm-budget alongside --run to authorize live model calls.", file=sys.stderr)
            return 2
        return run_live_eval(
            args.client,
            args.reps,
            args.max_runs,
            args.timeout,
            Path(args.out_dir) if args.out_dir else None,
        )
    return verify_scenarios_dry_run()


if __name__ == "__main__":
    raise SystemExit(main())
