"""End-to-end tests for scripts/dev/check_dev_db.py.

The seam is the command line: exit code, output text, and the database state
left behind. Each test creates a throwaway database (``aim_check_test``), runs
the real migrations, breaks exactly one thing, runs the script, asserts, and
drops the database again.

No database driver is mocked on purpose: the checker's value is that it parses
what PostgreSQL actually stored, so a fake connection would keep passing while
the real constraint drifted away from the contract.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = PROJECT_ROOT / "scripts" / "dev" / "check_dev_db.py"
TEST_DB_NAME = f"aim_check_test_{os.getpid()}"
DEMO_USERNAMES = ("research_demo", "enterprise_demo", "admin_demo")

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "dev"))

import common  # noqa: E402  (needs scripts/dev on the path)
import seed_demo  # noqa: E402

try:
    import psycopg
except ImportError:  # pragma: no cover - psycopg is in requirements.txt
    psycopg = None

from scripts.data.load_db import Database, apply_migrations  # noqa: E402


def _env() -> dict[str, str]:
    """Environment variables win over `.env`.

    Inside the container the injected DATABASE_URL points at the `db` service,
    while the mounted `.env` points at the host port. Without this merge the
    tests skip locally even though a database is reachable.
    """
    return {**common.load_env(), **os.environ}


def _admin_dsn() -> str:
    """The same server/credentials as DATABASE_URL, pointed at `postgres`."""
    return common.dsn_for_db("postgres", env=_env())


def _test_dsn() -> str:
    return common.dsn_for_db(TEST_DB_NAME, env=_env())


class CheckDevDbTestCase(unittest.TestCase):
    """Shared fixture: a freshly migrated database with the three demo accounts."""

    @classmethod
    def setUpClass(cls) -> None:
        if psycopg is None:
            raise unittest.SkipTest("psycopg is not installed")
        try:
            with psycopg.connect(_admin_dsn(), connect_timeout=10):
                pass
        except Exception as exc:  # noqa: BLE001 - any failure means "no server here"
            # The python-syntax job in CI runs pytest without a PostgreSQL
            # service, so skipping is right there. The db-migration job sets
            # REQUIRE_DB and must fail instead: a silent skip would report a
            # green run with zero coverage.
            if os.environ.get("REQUIRE_DB") == "1":
                raise
            raise unittest.SkipTest(f"no reachable PostgreSQL: {exc}") from exc

    def setUp(self) -> None:
        self.addCleanup(self.drop_database)
        self.drop_database()
        self.create_database()
        self.apply_migrations()
        self.seed_demo_accounts()

    # -- fixture helpers -------------------------------------------------

    def create_database(self) -> None:
        with psycopg.connect(_admin_dsn(), autocommit=True, connect_timeout=10) as conn:
            conn.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')

    def drop_database(self) -> None:
        with psycopg.connect(_admin_dsn(), autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (TEST_DB_NAME,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"')

    def apply_migrations(self) -> None:
        db = Database(_test_dsn())
        try:
            apply_migrations(db)
            db.conn.commit()
        finally:
            db.conn.close()

    def seed_demo_accounts(self) -> None:
        with psycopg.connect(_test_dsn(), autocommit=True) as conn:
            for account in seed_demo.ACCOUNTS:
                seed_demo.upsert_account(conn, account, "demo1234", reset=False)

    def execute(self, sql: str) -> None:
        with psycopg.connect(_test_dsn(), autocommit=True) as conn:
            conn.execute(sql)

    # -- the boundary under test -----------------------------------------

    def run_check(self, *extra_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(CHECK_SCRIPT),
                "--dsn",
                _test_dsn(),
                "--db-name",
                TEST_DB_NAME,
                "--expect-v1",
                "--skip-data-checks",
                *extra_args,
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def output_line(self, stdout: str, label: str) -> str:
        """The line the checker printed for `label`, e.g. 'demo accounts'."""
        for line in stdout.splitlines():
            if line.strip().startswith(label):
                return line
        self.fail(f"no {label!r} line in output:\n{stdout}")

    def assert_check_fails(self, result: subprocess.CompletedProcess[str], label: str) -> str:
        """Expect exit 1 with a named FAIL and no traceback."""
        self.assertEqual(
            result.returncode, 1, f"{label}: expected exit 1\n{result.stdout}\n{result.stderr}"
        )
        self.assertIn("FAILED", result.stdout, label)
        self.assertNotIn("Traceback", result.stderr, label)
        return self.output_line(result.stdout, label)


class HealthyDatabaseTests(CheckDevDbTestCase):
    def test_freshly_migrated_database_passes_every_check(self) -> None:
        result = self.run_check()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ALL CHECKS PASSED", result.stdout)
        self.assertNotIn("FAIL", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_checker_leaves_the_data_untouched(self) -> None:
        result = self.run_check()
        # 不看退出码时，脚本崩了这条也会绿。
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        with psycopg.connect(_test_dsn()) as conn:
            flags = dict(
                conn.execute("SELECT username, is_demo FROM app_user").fetchall()
            )
        self.assertEqual(sorted(flags), sorted(DEMO_USERNAMES))
        self.assertTrue(all(flags.values()), flags)


class DemoFlagBrokenTests(CheckDevDbTestCase):
    def test_demo_account_unflagged_names_the_account(self) -> None:
        self.execute("UPDATE app_user SET is_demo = false")

        result = self.run_check()

        line = self.assert_check_fails(result, "demo accounts")
        self.assertIn("not marked", line)
        for username in DEMO_USERNAMES:
            self.assertIn(username, line)


class ConstraintBrokenTests(CheckDevDbTestCase):
    def test_year_constraint_with_extra_exclusion_fails(self) -> None:
        self.execute("ALTER TABLE achievement DROP CONSTRAINT achievement_publication_year_check")
        self.execute(
            "ALTER TABLE achievement ADD CONSTRAINT achievement_publication_year_check "
            "CHECK (publication_year BETWEEN 1900 AND 2100 AND publication_year <> 2027)"
        )

        result = self.run_check()

        line = self.assert_check_fails(result, "year range 1900-2100")
        self.assertIn("FAIL", line)

    def test_source_enum_missing_a_value_fails(self) -> None:
        self.execute("ALTER TABLE achievement DROP CONSTRAINT achievement_source_check")
        self.execute(
            "ALTER TABLE achievement ADD CONSTRAINT achievement_source_check "
            "CHECK (source IN ('openalex', 'arxiv', 'cnipa', 'user_manual'))"
        )

        result = self.run_check()

        line = self.assert_check_fails(result, "source allows user")
        self.assertIn("FAIL", line)

    def test_is_demo_default_true_fails(self) -> None:
        self.execute("ALTER TABLE app_user ALTER COLUMN is_demo SET DEFAULT true")

        result = self.run_check()

        line = self.assert_check_fails(result, "is_demo default false")
        self.assertIn("FAIL", line)


class MissingColumnTests(CheckDevDbTestCase):
    def test_missing_is_demo_column_reports_not_applicable(self) -> None:
        self.execute("ALTER TABLE app_user DROP COLUMN is_demo")

        result = self.run_check()

        # The run still fails, but only because --expect-v1 requires the column;
        # the demo-account and default-value checks must degrade to n/a instead
        # of claiming the accounts are unmarked.
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)

        demo_line = self.output_line(result.stdout, "demo accounts")
        self.assertIn("n/a", demo_line)
        self.assertNotIn("FAIL", demo_line)

        default_line = self.output_line(result.stdout, "is_demo default false")
        self.assertIn("n/a", default_line)
        self.assertNotIn("FAIL", default_line)

        columns_line = self.output_line(result.stdout, "app_user cols")
        self.assertIn("is_demo", columns_line)


if __name__ == "__main__":
    unittest.main()
