#!/usr/bin/env python3
"""Repository hygiene checks that guard against regressions seen in review.

Two checks, both over the committed tree (not the working copy, so results are
identical on Windows where checkout may leave CRLF behind):

1. Line endings: .gitattributes declares `eol=lf` for text files, but blobs
   committed before that rule (or from a CRLF client) can still contain CRLF.
   Those blobs make every checkout dirty and make rebase produce bogus
   whole-file conflicts. Fail if any tracked text blob contains CRLF.

2. Stale write-guard wording: the dev DB guard is now an absolute
   READONLY_PROTECTED_DBS blacklist. The retired allow-list / override
   wording is wrong and has recurred in five docs. Fail if it returns.

Usage: python scripts/repo_hygiene_check.py [--repo-root PATH] [--staged]
Exit 0 if clean, 1 otherwise. Safe to run locally and in CI.

--staged checks the index instead of HEAD: the pre-commit hook runs it so the
commit being made is inspected, not the previous one. Git normalises line
endings on `git add`, but a blob that bypassed the filter (foreign client,
`-text` attribute, binary heuristics) still lands with CRLF, and that is what
this mode is meant to stop.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

TEXT_EXTS = {
    # 代码
    ".py", ".sh", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue",
    ".html", ".css", ".scss",
    # 文档与数据
    ".md", ".txt", ".csv", ".json", ".jsonl", ".sql", ".sha256",
    # 配置
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".example",
}
# 点文件没有后缀（Path(".gitignore").suffix == ""），按文件名匹配。
TEXT_NAMES = {
    "Dockerfile", "Makefile", "README", "LICENSE",
    ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore",
    ".prettierignore",
}


def is_text_path(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name in TEXT_NAMES or Path(rel).suffix.lower() in TEXT_EXTS

# The guard is a blacklist with no override. These phrasings describe the
# retired allow-list and must not come back. Patterns are built from variables
# so this script's own source (which inevitably names them) is not matched.
_FLAG = "allow-non-dev"
_OVERRIDE = "覆盖"
_MUST_POINT = "DATABASE_URL must point to an " + "s2_mvp"
STALE_PATTERNS = [
    re.compile("只允许" + r".{0,12}" + "s2_mvp_"),
    re.compile(_FLAG + r".{0,20}" + _OVERRIDE),
    re.compile(_MUST_POINT),
    re.compile("要求数据库名称以" + r".{0,8}" + "s2_mvp_"),
]
SELF = "scripts/repo_hygiene_check.py"


def committed_files(root: Path) -> list[str]:
    # -z + core.quotepath=false: default ls-tree C-quotes non-ASCII paths as
    # "docs/02-\351...", which makes Path(...).suffix unusable and silently
    # drops every Chinese-named file from both checks.
    out = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-tree", "-r", "-z", "--name-only", "HEAD"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout
    return [part.decode("utf-8", errors="surrogateescape") for part in out.split(b"\x00") if part.strip()]


def staged_files(root: Path) -> list[str]:
    """Paths in the index, including files added since HEAD."""
    out = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "-z", "--cached"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout
    return [part.decode("utf-8", errors="surrogateescape") for part in out.split(b"\x00") if part.strip()]


def _read_one(root: Path, rel: str, staged: bool) -> bytes | None:
    """Slow path: one object at a time, failing softly."""
    ref = f":{rel}" if staged else f"HEAD:{rel}"
    try:
        return subprocess.run(
            ["git", "show", ref], cwd=root, capture_output=True, check=True
        ).stdout
    except subprocess.CalledProcessError:
        return None


def read_blobs(root: Path, files: list[str], staged: bool) -> dict[str, bytes | None]:
    """Read every text blob in one `git cat-file --batch` round trip.

    One `git show` per file took ~40s over ~700 files on Windows, far too slow
    for a commit hook; the batch keeps the whole check in the low seconds. A
    path git cannot read maps to None, which callers report as unreadable
    instead of crashing. If the batch protocol itself misbehaves (unknown
    object state, truncated stream), fall back to the per-file path rather than
    turning a diagnosis into a traceback.
    """
    wanted = [rel for rel in files if is_text_path(rel)]
    if not wanted:
        return {}
    try:
        return _read_batch(root, wanted, staged)
    except (subprocess.CalledProcessError, ValueError, IndexError):
        return {rel: _read_one(root, rel, staged) for rel in wanted}


def _read_batch(root: Path, wanted: list[str], staged: bool) -> dict[str, bytes | None]:
    prefix = b":" if staged else b"HEAD:"
    # Paths decoded with surrogateescape must be encoded back losslessly, or git
    # will not recognise them and a failure would be reported as unreadable.
    payload = b"".join(
        prefix + rel.encode("utf-8", "surrogateescape") + b"\n" for rel in wanted
    )
    out = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        input=payload,
        capture_output=True,
        check=True,
    ).stdout
    blobs: dict[str, bytes | None] = {}
    pos = 0
    for rel in wanted:
        eol = out.index(b"\n", pos)
        header = out[pos:eol].split()
        pos = eol + 1
        # Missing objects come back as "<input> missing" or "<input> ambiguous".
        # Test the last token, not the token count: a path with spaces adds tokens.
        if header and header[-1] in (b"missing", b"ambiguous"):
            blobs[rel] = None
            continue
        # Well-formed object lines are "<sha> <type> <size>".
        if len(header) < 3:
            raise ValueError(f"unexpected batch header for {rel!r}: {header!r}")
        size = int(header[2])
        blob = out[pos : pos + size]
        if len(blob) != size:
            # Truncated stream: report unreadable rather than checking half a file.
            blobs[rel] = None
            break
        blobs[rel] = blob
        pos += size + 1  # trailing LF of the batch protocol
    return blobs


def check_line_endings(files: list[str], blobs: dict[str, bytes | None]) -> list[str]:
    bad: list[str] = []
    for rel in files:
        if not is_text_path(rel):
            continue
        blob = blobs.get(rel)
        if blob is None:
            bad.append(f"{rel} (unreadable)")
        elif b"\r\n" in blob:
            bad.append(rel)
    return bad


def check_stale_wording(files: list[str], blobs: dict[str, bytes | None]) -> list[str]:
    bad: list[str] = []
    for rel in files:
        # This checker names the retired phrases in its own source and docstring;
        # skip it so the check does not match itself.
        if rel == SELF:
            continue
        if not is_text_path(rel):
            continue
        blob = blobs.get(rel)
        if blob is None:
            bad.append(f"{rel} (unreadable)")
            continue
        text = blob.decode("utf-8", errors="replace")
        for pattern in STALE_PATTERNS:
            if pattern.search(text):
                bad.append(f"{rel}: matches /{pattern.pattern}/")
                break
    return bad


def main() -> int:
    # 路径可能含控制台无法编码的字符。stderr 默认已是 backslashreplace，
    # 这里显式声明两个流，避免将来把路径输出到 stdout 时踩坑。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-root", type=Path, default=Path.cwd())
    ap.add_argument(
        "--staged",
        action="store_true",
        help="check the index (the commit being made) instead of HEAD",
    )
    args = ap.parse_args()
    root = args.repo_root.resolve()

    try:
        files = staged_files(root) if args.staged else committed_files(root)
        blobs = read_blobs(root, files, args.staged)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"FAIL: cannot enumerate tracked files: {exc}", file=sys.stderr)
        return 1
    crlf = check_line_endings(files, blobs)
    stale = check_stale_wording(files, blobs)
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
