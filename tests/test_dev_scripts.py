"""Unit tests for the S-12 development-database helpers (no database)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "dev"))

import common
import create_dev_db
from scripts.dev import init_fresh_db

try:
    import psycopg  # noqa: F401

    HAS_PSYCOPG = True
except ImportError:  # pragma: no cover - 取决于本地环境
    HAS_PSYCOPG = False


class PasswordHashTests(unittest.TestCase):
    def test_hash_format_and_verify(self) -> None:
        stored = common.hash_password("demo1234", salt_hex="00" * 16, iterations=1000)
        self.assertEqual(stored.count("$"), 3)
        self.assertTrue(stored.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(common.verify_password("demo1234", stored))
        self.assertFalse(common.verify_password("wrong", stored))

    def test_hash_uses_random_salt(self) -> None:
        first = common.hash_password("demo1234")
        second = common.hash_password("demo1234")
        self.assertNotEqual(first, second)
        self.assertTrue(common.verify_password("demo1234", first))
        self.assertTrue(common.verify_password("demo1234", second))

    def test_malformed_hash_is_rejected(self) -> None:
        for value in ("", "plain", "md5$1$aa$bb", "pbkdf2_sha256$x$aa$bb"):
            with self.subTest(value=value):
                self.assertFalse(common.verify_password("demo1234", value))

    def test_empty_password_rejected(self) -> None:
        with self.assertRaises(ValueError):
            common.hash_password("")


class DsnTests(unittest.TestCase):
    def test_dsn_for_db_keeps_credentials_and_query(self) -> None:
        env = {
            "DATABASE_URL": "postgresql://aim:secret@127.0.0.1:5433/academia_industry_match?sslmode=disable"
        }
        dsn = common.dsn_for_db("s2_mvp_20261125", env)
        self.assertIn("s2_mvp_20261125", dsn)
        self.assertNotIn("academia_industry_match", dsn)
        self.assertIn("aim:secret", dsn)
        self.assertIn("sslmode=disable", dsn)

    def test_redact_dsn_hides_password(self) -> None:
        dsn = "postgresql://aim:secret@127.0.0.1:5433/db"
        self.assertNotIn("secret", common.redact_dsn(dsn))
        self.assertIn("aim:***@", common.redact_dsn(dsn))


class ExpectedCountTests(unittest.TestCase):
    def test_tag_dimensions_sum_to_total(self) -> None:
        self.assertEqual(sum(common.TAG_DIMENSION_COUNTS.values()), common.EXPECTED_COUNTS["achievement_tag"])

    def test_expected_counts_present(self) -> None:
        for key in ("achievement", "embedding", "demand_tag", "eval_query", "eval_label"):
            self.assertIn(key, common.EXPECTED_COUNTS)


class DevDbGuardTests(unittest.TestCase):
    def test_readonly_protected_database_is_rejected(self) -> None:
        # 判据已从「s2_mvp_ 前缀」改为「是否在只读保护名单」，默认名单只有验收库。
        with mock.patch.dict("os.environ", {"READONLY_PROTECTED_DBS": ""}):
            with self.assertRaises(SystemExit):
                common.ensure_dev_db("s08_v012_20261123")

    def test_arbitrary_database_name_is_allowed(self) -> None:
        # 压测库、CI 库不再需要沿用 s2_mvp_ 前缀。
        with mock.patch.dict("os.environ", {"READONLY_PROTECTED_DBS": ""}):
            self.assertIsNone(common.ensure_dev_db("s2_perf_20261220"))
            self.assertIsNone(common.ensure_dev_db("academia_industry_match"))

    def test_env_protected_database_is_rejected(self) -> None:
        with mock.patch.dict("os.environ", {"READONLY_PROTECTED_DBS": "prod_demo"}):
            with self.assertRaises(SystemExit):
                common.ensure_dev_db("prod_demo")
            # 追加名单不会覆盖默认值
            with self.assertRaises(SystemExit):
                common.ensure_dev_db("s08_v012_20261123")

    def test_dev_database_is_allowed(self) -> None:
        self.assertIsNone(common.ensure_dev_db("s2_mvp_20261125"))

    @unittest.skipUnless(HAS_PSYCOPG, "libpq parsing needs psycopg")
    def test_dsn_target_resolves_libpq_forms(self) -> None:
        # dsn_target 取库名走 db_guard；旧的 urlsplit 会把这三种都读成安全库名
        variants = [
            "host=db port=5432 user=aim dbname=s08_v012_20261123",
            "postgresql://aim:pw@db:5432/postgres?dbname=s08_v012_20261123",
            "postgresql://aim:pw@db:5432/%73%30%38_v012_20261123",
        ]
        with mock.patch.dict("os.environ", {"READONLY_PROTECTED_DBS": ""}):
            for dsn in variants:
                name = str(common.dsn_target(dsn)["dbname"])
                self.assertEqual(name, "s08_v012_20261123", dsn)
                with self.assertRaises(SystemExit):
                    common.ensure_dev_db(name)

    def test_allow_non_dev_does_not_bypass_protection(self) -> None:
        # allow_non_dev 是旧前缀规则的参数，只影响命名限制，不能越过保护名单。
        with mock.patch.dict("os.environ", {"READONLY_PROTECTED_DBS": ""}):
            with self.assertRaises(SystemExit):
                common.ensure_dev_db("s08_v012_20261123", allow_non_dev=True)


class PreflightTests(unittest.TestCase):
    def _paths(self, root: Path, digest: str) -> dict[str, Path]:
        data_file = root / "data.jsonl"
        data_file.write_text("{}\n", encoding="utf-8")
        manifest = root / "manifest.json"
        manifest.write_text(
            json.dumps({"files": [{"path": str(data_file), "sha256": digest}]}),
            encoding="utf-8",
        )
        return {"manifest": manifest}

    def test_valid_hash_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_file = root / "data.jsonl"
            data_file.write_text("{}\n", encoding="utf-8")
            digest = hashlib.sha256(data_file.read_bytes()).hexdigest()
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({"files": [{"path": str(data_file), "sha256": digest}]}),
                encoding="utf-8",
            )
            result = create_dev_db.preflight_hashes({"manifest": manifest}, None)
            self.assertIn("files", result)

    def test_bad_hash_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = self._paths(root, "0" * 64)
            with self.assertRaises(SystemExit):
                create_dev_db.preflight_hashes(paths, None)

    def test_missing_zip_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_file = root / "data.jsonl"
            data_file.write_text("{}\n", encoding="utf-8")
            digest = hashlib.sha256(data_file.read_bytes()).hexdigest()
            paths = self._paths(root, digest)
            with self.assertRaises(SystemExit):
                create_dev_db.preflight_hashes(paths, root / "missing.zip")


class EmbeddingVersionTests(unittest.TestCase):
    """load_db records whatever it is given, so the flag must always be set."""

    def test_reads_version_from_manifest(self) -> None:
        manifest = PROJECT_ROOT / "data" / "manifests" / "private_data_v0.1.2.json"
        expected = json.loads(manifest.read_text(encoding="utf-8"))["embedding_model_version"]
        self.assertEqual(init_fresh_db.embedding_model_version(), expected)

    def test_falls_back_when_manifest_is_missing_or_broken(self) -> None:
        fallback = init_fresh_db.EMBEDDING_MODEL_VERSION
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch("sys.stderr"):
                self.assertEqual(
                    init_fresh_db.embedding_model_version(root / "nope.json"), fallback
                )
                broken = root / "broken.json"
                broken.write_text("{not json", encoding="utf-8")
                self.assertEqual(init_fresh_db.embedding_model_version(broken), fallback)
                empty = root / "empty.json"
                empty.write_text('{"embedding_model_version": "  "}', encoding="utf-8")
                self.assertEqual(init_fresh_db.embedding_model_version(empty), fallback)
                # 版本串会进入 SQL 字面量与报告，可疑字符一律回退。
                weird = root / "weird.json"
                weird.write_text(
                    '{"embedding_model_version": "v1\\n## injected"}', encoding="utf-8"
                )
                self.assertEqual(init_fresh_db.embedding_model_version(weird), fallback)

    def test_full_import_command_is_complete(self) -> None:
        with mock.patch("subprocess.run") as run:
            code = init_fresh_db.import_full_data("postgresql://aim@db:5432/x")
        self.assertEqual(code, 0)
        cmd = run.call_args[0][0]
        index = cmd.index("--embedding-model-version")
        self.assertEqual(cmd[index + 1], init_fresh_db.embedding_model_version())
        # 硬编码而不是从 FULL_DATA_FILES 推导：否则删掉一个数据文件 flag 测试仍然通过。
        expected_flags = {
            "--dsn", "--dataset-version", "--report", "--import-manifest",
            "--achievements", "--demands", "--enterprises", "--embeddings",
            "--labeled", "--profiles", "--queries", "--pairs", "--manifest",
        }
        for flag in sorted(expected_flags):
            self.assertEqual(cmd.count(flag), 1, f"{flag} should appear exactly once")
        for position, token in enumerate(cmd[:-1]):
            if token.startswith("--"):
                self.assertFalse(
                    cmd[position + 1].startswith("--"), f"{token} has no value"
                )
        self.assertTrue(run.call_args.kwargs["check"])

    def test_full_import_failure_hides_the_dsn(self) -> None:
        dsn = "postgresql://aim:s3cret@db:5432/x"
        failure = subprocess.CalledProcessError(1, ["load_db.py", "--dsn", dsn])
        with mock.patch("subprocess.run", side_effect=failure):
            with mock.patch("sys.stdout"), mock.patch("sys.stderr") as stderr:
                code = init_fresh_db.import_full_data(dsn)
        self.assertEqual(code, 1)
        printed = " ".join(str(call.args[0]) for call in stderr.write.call_args_list)
        self.assertNotIn("s3cret", printed)


class RedactTests(unittest.TestCase):
    """A failure message must never echo the password."""

    def test_url_password(self) -> None:
        self.assertEqual(
            common.redact_dsn("postgresql://u:p@h:5432/db"),
            "postgresql://u:***@h:5432/db",
        )

    def test_query_password(self) -> None:
        out = common.redact_dsn("postgresql://u@h/db?password=x&sslmode=require")
        self.assertNotIn("password=x", out)
        self.assertIn("password=***", out)
        self.assertIn("sslmode=require", out)

    def test_keyword_quoted_password(self) -> None:
        out = common.redact_dsn("host=h user=u password='a b' dbname=db")
        self.assertNotIn("a b", out)
        self.assertIn("password=***", out)

    def test_hash_in_password_is_masked(self) -> None:
        # urlsplit 把未编码的 # 当 fragment，解析不出密码；按 @ 切仍要遮住。
        out = common.redact_dsn("postgresql://u:p#ss@h/db")
        self.assertNotIn("p#ss", out)
        self.assertIn("***", out)


class PasswordNoticeTests(unittest.TestCase):
    """A rerun without --reset-password must not print a password that is not in effect."""

    def test_new_accounts_get_the_password(self) -> None:
        self.assertEqual(
            init_fresh_db.password_notice(
                "s3cret-pw", reset=False, created=["research_demo"], kept=[]
            ),
            ["  密码：s3cret-pw（新账号：research_demo）"],
        )

    def test_existing_accounts_hide_the_password(self) -> None:
        lines = init_fresh_db.password_notice(
            "s3cret-pw", reset=False, created=[], kept=["research_demo"]
        )
        joined = "\n".join(lines)
        self.assertIn("未变更", joined)
        self.assertIn("--reset-password", joined)
        self.assertNotIn("s3cret-pw", joined)

    def test_mixed_run_shows_password_for_new_accounts_only(self) -> None:
        lines = init_fresh_db.password_notice(
            "s3cret-pw", reset=False, created=["admin_demo"], kept=["research_demo"]
        )
        joined = "\n".join(lines)
        self.assertIn("s3cret-pw", joined)
        self.assertIn("新账号：admin_demo", joined)
        self.assertIn("未变更", joined)

    def test_reset_claims_reset_only_for_existing_accounts(self) -> None:
        self.assertEqual(
            init_fresh_db.password_notice(
                "s3cret-pw", reset=True, created=[], kept=["research_demo"]
            ),
            ["  密码：s3cret-pw（已重置：research_demo）"],
        )
        self.assertEqual(
            init_fresh_db.password_notice(
                "s3cret-pw", reset=True, created=["admin_demo"], kept=[]
            ),
            ["  密码：s3cret-pw（新账号：admin_demo）"],
        )


ENTRY_SCRIPT = PROJECT_ROOT / "scripts" / "dev" / "test.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
{
  echo ARGV
  for arg in "$@"; do echo "$arg"; done
  echo ENV
  echo "${DATABASE_URL-}"
} > "$DEV_TEST_CAPTURE"
"""


class DevTestEntryTests(unittest.TestCase):
    """smoke tests at the shell entry's CLI boundary (see scripts/dev/test.sh)."""

    def run_entry(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        merged = {**os.environ, **(env or {})}
        # 相对路径 + cwd：Windows 上 "bash" 可能命中 System32 的 WSL bash，
        # 它读不了 C:\ 开头的绝对路径（会被吞成 No such file）。
        return subprocess.run(
            ["bash", "scripts/dev/test.sh", *args],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            env=merged,
        )

    @staticmethod
    def env_from_argv(argv: list[str]) -> str:
        """The DATABASE_URL the script passed with -e, read from argv."""
        for arg in argv:
            if arg.startswith("DATABASE_URL="):
                return arg.split("=", 1)[1]
        return ""

    def capture_command(self, *args: str, env: dict[str, str] | None = None) -> tuple[list[str], str]:
        """Run the entry with a fake docker that records argv and DATABASE_URL."""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "docker"
            fake.write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
            fake.chmod(0o755)
            capture = Path(tmp) / "capture.txt"
            result = self.run_entry(
                *args,
                env={"DOCKER_BIN": str(fake), "DEV_TEST_CAPTURE": str(capture), **(env or {})},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = capture.read_text(encoding="utf-8").splitlines()
        index = lines.index("ENV")
        argv = lines[1:index]
        return argv, self.env_from_argv(argv)

    def test_help_lists_subcommands_and_defaults(self) -> None:
        result = self.run_entry("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for word in ("pytest", "db", "hygiene", "s2_mvp_20261125"):
            self.assertIn(word, result.stdout)

    def test_default_invocation_runs_pytest_in_container(self) -> None:
        argv, database_url = self.capture_command()
        self.assertEqual(argv[:1], ["compose"])
        self.assertIn("run", argv)
        self.assertIn("--rm", argv)
        self.assertIn("api", argv)
        # 源码必须以宿主机路径挂载，否则容器内 conftest 找不到依赖
        mount = argv[argv.index("-v") + 1]
        host = str(PROJECT_ROOT).replace("\\", "/")
        self.assertEqual(mount.replace("\\", "/").lower(), f"{host}:/app".lower())
        self.assertEqual(argv[argv.index("-w") + 1], "/app")
        self.assertEqual(argv[-4:], ["python", "-m", "pytest", "-q"])
        self.assertIn("s2_mvp_20261125", database_url)

    def test_pytest_subcommand_passes_extra_args(self) -> None:
        argv, _ = self.capture_command("pytest", "-k", "auth")
        self.assertEqual(argv[-6:], ["python", "-m", "pytest", "-q", "-k", "auth"])

    def test_db_subcommand_defaults_to_dev_database(self) -> None:
        argv, _ = self.capture_command("db")
        dsn = argv[argv.index("--dsn") + 1]
        self.assertTrue(dsn.endswith("/s2_mvp_20261125"), dsn)
        self.assertIn("--expect-v1", argv)
        self.assertIn("scripts/dev/check_dev_db.py", argv)

    def test_db_subcommand_honours_db_name_override(self) -> None:
        argv, _ = self.capture_command("db", "--db-name", "s2_scratch_20261201")
        dsn = argv[argv.index("--dsn") + 1]
        self.assertTrue(dsn.endswith("/s2_scratch_20261201"), dsn)
        self.assertIn("@db:5432/", dsn)

    def test_db_subcommand_rejects_bare_dsn(self) -> None:
        secret = "postgresql://aim:sekret@db:5432/some_db"
        result = self.run_entry("db", secret)
        self.assertNotEqual(result.returncode, 0)
        # 拒绝时不能把原始参数回显到任何输出流。
        self.assertNotIn("sekret", result.stdout + result.stderr)
        self.assertIn("--db-name", result.stderr)
        self.assertNotIn("some_db", result.stdout)

    def test_unknown_subcommand_is_rejected(self) -> None:
        result = self.run_entry("nope")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("用法", result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("git"), "hygiene check needs git; container has none")
    def test_hygiene_subcommand_runs_repo_check(self) -> None:
        result = self.run_entry("hygiene")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
