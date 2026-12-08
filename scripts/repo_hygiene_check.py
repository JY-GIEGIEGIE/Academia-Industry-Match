#!/usr/bin/env python3
"""Repository hygiene checks that guard against regressions seen in review.

Two checks, both over the committed tree (not the working copy, so results are
identical on Windows where checkout may leave CRLF behind):

1. Line endings: .gitattributes declares `eol=lf` for text files, but blobs
   committed before that rule (or from a CRLF client) can still contain CRLF.
   Those blobs make every checkout dirty and make rebase produce bogus
   whole-file conflicts. Fail if any tracked text blob contains CRLF.

2. Stale write-guard wording: the dev DB guard is now an absolute
   READONLY_PROTECTED_DBS blacklist. The old "only s2_mvp_* is allowed" and
   "--allow-non-dev overrides it" wording is wrong and has recurred in five
   docs. Fail if it is introduced again.

Usage: python scripts/repo_hygiene_check.py [--repo-root PATH]
Exit 0 if clean, 1 otherwise. Safe to run locally and in CI.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

TEXT_EXTS = {".py", ".md", ".json", ".jsonl", ".yml", ".yaml", ".sql", ".txt", ".csv"}

# The guard is a blacklist with no override. These phrasings describe the
# retired allow-list and must not come back.
STALE_PATTERNS = [
    re.compile(r"只允许.{0,12}s2_mvp_"),
    re.compile(r"allow-non-dev.{0,20}覆盖"),
    re.compile(r"DATABASE_URL must point to an s2_mvp"),
    re.compile(r"要求数据库名称以.{0,8}s2_mvp_"),
]


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def committed_files(root: Path) -> list[str]:
    out = git("ls-tree", "-r", "--name-only", "HEAD", cwd=root)
    return [line for line in out.splitlines() if line.strip()]


def check_line_endings(root: Path, files: list[str]) -> list[str]:
    bad: list[str] = []
    for rel in files:
        if Path(rel).suffix.lower() not in TEXT_EXTS:
            continue
        blob = subprocess.run(
            ["git", "show", f"HEAD:{rel}"], cwd=root, capture_output=True, check=True
        ).stdout
        if b"\r\n" in blob:
            bad.append(rel)
    return bad


def check_stale_wording(root: Path, files: list[str]) -> list[str]:
    bad: list[str] = []
    for rel in files:
        if Path(rel).suffix.lower() not in TEXT_EXTS:
            continue
        blob = subprocess.run(
            ["git", "show", f"HEAD:{rel}"], cwd=root, capture_output=True, check=True
        ).stdout
        text = blob.decode("utf-8", errors="replace")
        for pattern in STALE_PATTERNS:
            if pattern.search(text):
                bad.append(f"{rel}: matches /{pattern.pattern}/")
                break
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = ap.parse_args()
    root = args.repo_root.resolve()

    files = committed_files(root)
    crlf = check_line_endings(root, files)
    stale = check_stale_wording(root, files)

    if crlf:
        print(f"FAIL: {len(crlf)} tracked text blobs contain CRLF (expected LF):", file=sys.stderr)
        for rel in crlf[:30]:
            print(f"  {rel}", file=sys.stderr)
        if len(crlf) > 30:
            print(f"  ... and {len(crlf) - 30} more", file=sys.stderr)
    else:
        print("PASS: no CRLF in tracked text blobs.")

    if stale:
        print(f"FAIL: {len(stale)} files still use the retired write-guard wording:", file=sys.stderr)
        for item in stale:
            print(f"  {item}", file=sys.stderr)
    else:
        print("PASS: no stale write-guard wording.")

    return 1 if (crlf or stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
