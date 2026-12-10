"""Tests for the repository hygiene check (no database).

The checker is only useful if it enumerates every tracked file AND still fails
when something is wrong: the first version silently skipped all Chinese-named
documents (git C-quoted their paths) and still reported PASS.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "scripts" / "repo_hygiene_check.py"
HAS_GIT = shutil.which("git") is not None
# 子进程用 UTF-8 写 stdout；否则在 GBK 默认环境下含中文的 FAIL 输出无法解码。
CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import repo_hygiene_check as hygiene  # noqa: E402


def has_cjk(value: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in value)


def run_script(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=CHILD_ENV,
    )


@unittest.skipUnless(HAS_GIT, "the hygiene check shells out to git")
class CoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.files = hygiene.committed_files(PROJECT_ROOT)

    def test_enumeration_includes_chinese_paths(self) -> None:
        self.assertGreater(len(self.files), 200, "expected the whole tracked tree")
        chinese = [f for f in self.files if has_cjk(f)]
        self.assertGreater(len(chinese), 0, "non-ASCII paths must survive enumeration")

    def test_docs_chinese_paths_are_enumerated(self) -> None:
        docs_cjk = [f for f in self.files if f.startswith("docs/") and has_cjk(f)]
        self.assertGreater(len(docs_cjk), 50, "Chinese docs must survive enumeration")

    def test_text_filter_keeps_most_files(self) -> None:
        texts = [f for f in self.files if hygiene.is_text_path(f)]
        self.assertGreater(len(texts), 300, "text detection must not drop whole groups")

    def test_text_detection_covers_frontend_and_dotfiles(self) -> None:
        for path in (
            "frontend/src/App.vue",
            "frontend/src/main.ts",
            "frontend/index.html",
            "frontend/src/style.css",
            "backend/Dockerfile",
            ".gitignore",
            "frontend/.gitignore",
        ):
            self.assertTrue(hygiene.is_text_path(path), path)
        self.assertFalse(hygiene.is_text_path("docs/plan.docx"))

    def test_enumeration_has_no_quoted_paths(self) -> None:
        quoted = [f for f in self.files if f.startswith('"') or f.endswith('"')]
        self.assertEqual(quoted, [], "ls-tree output must not be C-quoted")


@unittest.skipUnless(HAS_GIT, "the hygiene check shells out to git")
class CliTests(unittest.TestCase):
    def test_clean_tree_passes_both_checks(self) -> None:
        result = run_script(PROJECT_ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no CRLF in tracked text blobs", result.stdout)
        self.assertIn("no stale write-guard wording", result.stdout)


@unittest.skipUnless(HAS_GIT, "the hygiene check shells out to git")
class FailureTests(unittest.TestCase):
    """A checker that cannot fail is worse than no checker."""

    @staticmethod
    def init_repo(root: Path, files: dict[str, bytes]) -> None:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "t@example.invalid"], cwd=root, check=True
        )
        subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
        subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=root, check=True)
        for name, data in files.items():
            (root / name).write_bytes(data)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "seed"], cwd=root, check=True)

    def run_in_temp_repo(self, files: dict[str, bytes]) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root, files)
            return run_script(root, "--repo-root", str(root))

    def test_crlf_blob_fails(self) -> None:
        result = self.run_in_temp_repo({"a.txt": b"a\r\nb\r\n"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("CRLF", result.stderr)
        self.assertIn("a.txt", result.stderr)

    def test_stale_write_guard_wording_fails(self) -> None:
        # 拼接构造：源码里不出现连续的模式，否则这个测试文件自己会被检查器命中。
        body = ("写库脚本默认只" + "允许 s2_" + "mvp_* 的库；其他库会被拒绝。\n").encode("utf-8")
        result = self.run_in_temp_repo({"note.md": body})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("retired write-guard wording", result.stderr)

    def test_clean_repo_passes(self) -> None:
        result = self.run_in_temp_repo(
            {"a.txt": b"clean\n", "b.py": b"print('ok')\n"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unencodable_path_does_not_crash_the_run(self) -> None:
        """A path the console cannot encode must not turn FAIL into a traceback.

        Chinese survives GBK, so the interesting case is a character the local
        codepage cannot represent at all.
        """
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("PYTHONUTF8", "PYTHONIOENCODING")
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root, {"🚀.md": b"a\r\nb\r\n"})
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--repo-root", str(root)],
                cwd=root,
                capture_output=True,
                env=env,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"CRLF", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
