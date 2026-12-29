#!/usr/bin/env python3
"""Gate C: Git history replay comparing span vs whole-file staleness flag rates.

Zero model calls required. Uses git_ctx.anchor directly (no duplicated matcher).
Samples code spans from an older commit in any Git repo, walks forward N commits,
and reports how often span anchors vs file anchors flag.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from git_ctx.anchor import (
    MIN_SPAN_NONBLANK_LINES,
    _line_head_hash,
    _sha256_text,
    dedent_span_lines,
    find_span_in_lines,
    split_lines_lf,
)
from git_ctx.model import Span

SOURCE_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java", ".c", ".h",
    ".cpp", ".hpp", ".rb", ".php", ".cs", ".swift", ".kt", ".sh", ".md",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _git_show_lines(repo: Path, commit: str, rel_path: str) -> list[str] | None:
    proc = subprocess.run(
        ["git", "show", f"{commit}:{rel_path}"],
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0 or b"\x00" in proc.stdout[:4096]:
        return None
    return split_lines_lf(proc.stdout.decode("utf-8", errors="replace"))


def run_replay(
    repo: Path,
    horizons: list[int],
    sample_count: int = 40,
    min_lines: int = 6,
    max_lines: int = 18,
    seed: int = 42,
) -> dict:
    commits = [
        c.strip()
        for c in _git(repo, "rev-list", "--first-parent", "-n", str(max(horizons) + 1), "HEAD").splitlines()
        if c.strip()
    ]
    if len(commits) < 2:
        raise RuntimeError(f"repository {repo} needs at least 2 commits (found {len(commits)})")

    max_available = len(commits) - 1
    active_horizons = [h for h in sorted(set(horizons)) if h <= max_available]
    if not active_horizons:
        active_horizons = [max_available]

    base_offset = max(active_horizons)
    base_commit = commits[base_offset]

    files = [
        f.strip()
        for f in _git(repo, "ls-tree", "-r", "--name-only", base_commit).splitlines()
        if f.strip() and Path(f.strip()).suffix.lower() in SOURCE_EXTS
    ]
    rng = random.Random(seed)
    rng.shuffle(files)

    samples = []
    for rel in files:
        if len(samples) >= sample_count:
            break
        lines = _git_show_lines(repo, base_commit, rel)
        if not lines or len(lines) < min_lines:
            continue
        for _ in range(5):
            win = rng.randint(min_lines, min(max_lines, len(lines)))
            start_idx = rng.randint(0, len(lines) - win)
            chunk = lines[start_idx : start_idx + win]
            if sum(1 for l in chunk if l.strip()) < MIN_SPAN_NONBLANK_LINES:
                continue
            ws_chunk = dedent_span_lines(chunk)
            span = Span(
                lines=win,
                start_hint=start_idx + 1,
                sha256=_sha256_text("\n".join(chunk)),
                head=_line_head_hash(chunk[0]),
                tail=_line_head_hash(chunk[-1]),
                ws_sha256=_sha256_text("\n".join(ws_chunk)),
                ws_head=_line_head_hash(ws_chunk[0]),
                ws_tail=_line_head_hash(ws_chunk[-1]),
            )
            samples.append(
                {
                    "path": rel,
                    "start": start_idx + 1,
                    "end": start_idx + win,
                    "span": span,
                    "file_sha256": _sha256_text("\n".join(lines)),
                }
            )
            break

    if not samples:
        raise RuntimeError(f"could not sample any valid spans at commit {base_commit[:10]}")

    report_horizons = []
    sample_flags = []

    for h in active_horizons:
        target_commit = commits[base_offset - h]
        span_changed = 0
        file_changed = 0
        deleted = 0
        file_cache: dict[str, list[str] | None] = {}

        for s in samples:
            rel = s["path"]
            if rel not in file_cache:
                file_cache[rel] = _git_show_lines(repo, target_commit, rel)
            cur_lines = file_cache[rel]
            if cur_lines is None:
                deleted += 1
                continue
            f_diff = _sha256_text("\n".join(cur_lines)) != s["file_sha256"]
            s_diff = find_span_in_lines(cur_lines, s["span"]) is None
            if f_diff:
                file_changed += 1
            if s_diff:
                span_changed += 1
                if h == active_horizons[-1] and len(sample_flags) < 30:
                    sample_flags.append(
                        {
                            "horizon": h,
                            "path": rel,
                            "range": f"{s['start']}-{s['end']}",
                            "file_changed": f_diff,
                        }
                    )

        total = len(samples)
        report_horizons.append(
            {
                "commits_forward": h,
                "target_commit": target_commit[:12],
                "samples": total,
                "deleted": deleted,
                "file_flagged": file_changed + deleted,
                "file_flag_rate": round((file_changed + deleted) / total, 4),
                "span_flagged": span_changed + deleted,
                "span_flag_rate": round((span_changed + deleted) / total, 4),
                "noise_reduction": round((file_changed - span_changed) / total, 4),
            }
        )

    return {
        "repo": str(repo.resolve()),
        "base_commit": base_commit[:12],
        "total_commits_available": len(commits),
        "samples": len(samples),
        "horizons": report_horizons,
        "sample_flagged_spans": sample_flags,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate C: replay Git history to compare span vs file anchor noise.")
    parser.add_argument("--repo", default=".", help="Path to a Git repository with commit history")
    parser.add_argument("--samples", type=int, default=40, help="Number of spans to sample (default: 40)")
    parser.add_argument("--horizons", default="10,50,200", help="Comma-separated commit offsets (default: 10,50,200)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    horizons = [int(x.strip()) for x in args.horizons.split(",") if x.strip()]
    result = run_replay(Path(args.repo), horizons=horizons, sample_count=args.samples, seed=args.seed)

    if args.as_json:
        print(json.dumps(result, indent=2))
        return 0

    print(f"History replay: {result['repo']} (base {result['base_commit']}, {result['samples']} sampled spans)")
    print(f"{'Horizon':>9}  {'File Flagged':>14}  {'Span Flagged':>14}  {'Deleted':>8}  {'Quieter By':>11}")
    print("-" * 64)
    for row in result["horizons"]:
        print(
            f"+{row['commits_forward']:<8}  "
            f"{row['file_flagged']:>3}/{row['samples']} ({row['file_flag_rate']*100:5.1f}%)  "
            f"{row['span_flagged']:>3}/{row['samples']} ({row['span_flag_rate']*100:5.1f}%)  "
            f"{row['deleted']:>8}  "
            f"{row['noise_reduction']*100:+9.1f}pp"
        )
    if result["sample_flagged_spans"]:
        print(f"\nSample flagged spans at +{result['horizons'][-1]['commits_forward']} commits (up to 30 for manual review):")
        for item in result["sample_flagged_spans"]:
            print(f"  - {item['path']}:{item['range']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
