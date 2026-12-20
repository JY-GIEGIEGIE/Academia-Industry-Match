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

for _extra in (
    str(PROJECT_ROOT),
    str(PROJECT_ROOT / "scripts" / "dev"),
    str(PROJECT_ROOT / "scripts" / "data"),
):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

import common  # noqa: E402  (needs scripts/dev on the path)
import seed_demo  # noqa: E402

try:
    import psycopg
except ImportError:  # pragma: no cover - psycopg is in requirements.txt
    psycopg = None

from scripts.data.load_db import Database, apply_migrations  # noqa: E402
from scripts.training.reranker_data import pair_key
from scripts.training.retrain_with_feedback import (
    load_feedback_from_db,
    seed_feedback_to_db,
)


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


class S22FeedbackDbRoundTripTests(CheckDevDbTestCase):
    """Real migrated PostgreSQL round-trip for S-22 seed_feedback_to_db / load_feedback_from_db."""

    def _seed_minimal_domain_rows(self) -> None:
        with psycopg.connect(_test_dsn(), autocommit=True) as conn:
            conn.execute(
                """
                INSERT INTO enterprise
                    (enterprise_id, display_name, industry, size, region,
                     main_business, is_simulated, source_note)
                VALUES
                    ('ent_s22_1', 'S22 Test Corp', 'battery_manufacturing',
                     'medium', 'yangtze_delta', '新能源电池研发', true, 'test')
                """
            )
            for idx in (1, 2, 3):
                conn.execute(
                    """
                    INSERT INTO achievement
                        (achievement_id, source, source_id, title_original,
                         abstract_original, language, publication_year, type,
                         source_url, retrieved_at, content_hash, clean_status,
                         review_status, dataset_version)
                    VALUES
                        (%s, 'openalex', %s, %s, %s, 'en', 2025, 'article',
                         %s, now(), %s, 'cleaned', 'approved', 'v0.1.2')
                    """,
                    (
                        f"ach_s22_{idx}",
                        f"W_S22_{idx}",
                        f"Test Paper {idx}",
                        f"Test Abstract {idx}",
                        f"https://openalex.org/W_S22_{idx}",
                        f"hash_ach_{idx}",
                    ),
                )
            conn.execute(
                """
                INSERT INTO demand
                    (demand_id, enterprise_id, title, pain_point,
                     expected_solution, required_trl, region, status,
                     valid_until, is_simulated, source_note, content_hash,
                     dataset_version)
                VALUES
                    ('dem_s22_1', 'ent_s22_1', 'Test Demand 1', 'Pain point 1',
                     'Expected solution 1', 4, 'yangtze_delta', 'active',
                     CURRENT_DATE + 90, true, 'test', 'hash_dem_1', 'v0.1.2')
                """
            )
            conn.execute(
                """
                INSERT INTO match_score
                    (match_id, achievement_id, demand_id, total_score, tag_score,
                     semantic_score, llm_score, reason, risk, evidence, model,
                     prompt_version, dataset_version, taxonomy_version,
                     embedding_model_version, is_stale)
                VALUES
                    ('ms_existing_custom_3', 'ach_s22_3', 'dem_s22_1',
                     61.5, 100.0, 61.5, NULL, 'existing b2 row', NULL, NULL,
                     'b2', 'b2-rule-v1', 'v0.1.2', 'v0.1',
                     'qwen3.7-text-embedding-flash-1024-v1', false)
                """
            )

    def test_seed_and_load_feedback_roundtrip_is_idempotent(self) -> None:
        self._seed_minimal_domain_rows()
        dsn = _test_dsn()
        b2_lookup = {
            pair_key("dem_s22_1", "ach_s22_1"): {
                "total_score": 72.4,
                "tag_score": 100.0,
                "semantic_score": 72.4,
                "reason": "技术领域匹配",
                "model": "b2",
                "prompt_version": "b2-rule-v1",
                "dataset_version": "v0.1.2",
                "taxonomy_version": "v0.1",
                "embedding_model_version": "qwen3.7-text-embedding-flash-1024-v1",
            },
            pair_key("dem_s22_1", "ach_s22_3"): {
                "total_score": 61.5,
                "tag_score": 100.0,
                "semantic_score": 61.5,
            },
        }
        feedbacks = [
            {
                "feedback_id": "fb_db_1",
                "demand_id": "dem_s22_1",
                "achievement_id": "ach_s22_1",
                "user_id": "user_enterprise_demo",
                "rating": "useful",
                "reason_tags": [],
                "comment": "工艺路线与指标吻合",
            },
            {
                "feedback_id": "fb_db_2",
                "demand_id": "dem_s22_1",
                "achievement_id": "ach_s22_2",
                "user_id": "user_enterprise_demo",
                "rating": "irrelevant",
                "reason_tags": ["trl_gap", "evidence_weak"],
                "comment": "综述且成熟度差距较大",
            },
            {
                "feedback_id": "fb_db_3",
                "match_id": "match_dem_s22_1_ach_s22_3",
                "demand_id": "dem_s22_1",
                "achievement_id": "ach_s22_3",
                "user_id": "user_research_demo",
                "rating": "neutral",
                "reason_tags": ["scenario_mismatch"],
                "comment": "需要补测低温工况",
            },
        ]
        intents = [
            {
                "intent_id": "int_db_1",
                "demand_id": "dem_s22_1",
                "achievement_id": "ach_s22_1",
                "initiator_user_id": "user_enterprise_demo",
                "status": "confirmed",
                "note": "双方已确认小试对接",
            },
            {
                "intent_id": "int_db_2",
                "demand_id": "dem_s22_1",
                "achievement_id": "ach_s22_2",
                "initiator_user_id": "user_enterprise_demo",
                "status": "closed",
                "note": "已完成技术路线排除",
            },
        ]

        first = seed_feedback_to_db(dsn, feedbacks, intents, b2_lookup)
        self.assertEqual(first["match_scores_inserted"], 2)
        self.assertEqual(first["feedback_upserted"], 3)
        self.assertEqual(first["intent_upserted"], 2)

        feedbacks[2]["comment"] = "二次核验后仍需补测低温工况"
        intents[0]["note"] = "双方已确认小试排期"
        second = seed_feedback_to_db(dsn, feedbacks, intents, b2_lookup)
        self.assertEqual(second["match_scores_inserted"], 0)
        self.assertEqual(second["feedback_upserted"], 3)
        self.assertEqual(second["intent_upserted"], 2)

        with psycopg.connect(dsn) as conn:
            rows = conn.execute(
                """
                SELECT intent_id, status, contact_revealed, closed_at IS NOT NULL, note
                FROM intent
                ORDER BY intent_id ASC
                """
            ).fetchall()
        self.assertEqual(
            rows,
            [
                ("int_db_1", "confirmed", True, False, "双方已确认小试排期"),
                ("int_db_2", "closed", False, True, "已完成技术路线排除"),
            ],
        )

        loaded_fb, loaded_it = load_feedback_from_db(dsn)
        self.assertEqual(len(loaded_fb), 3)
        self.assertEqual(len(loaded_it), 2)

        fb_by_ach = {r["achievement_id"]: r for r in loaded_fb}
        self.assertEqual(fb_by_ach["ach_s22_1"]["rating"], "useful")
        self.assertEqual(fb_by_ach["ach_s22_1"]["match_id"], "match_dem_s22_1_ach_s22_1")
        self.assertEqual(fb_by_ach["ach_s22_2"]["reason_tags"], ["trl_gap", "evidence_weak"])
        self.assertEqual(fb_by_ach["ach_s22_3"]["match_id"], "ms_existing_custom_3")
        self.assertEqual(fb_by_ach["ach_s22_3"]["comment"], "二次核验后仍需补测低温工况")

        it_by_ach = {r["achievement_id"]: r for r in loaded_it}
        self.assertEqual(it_by_ach["ach_s22_1"]["status"], "confirmed")
        self.assertEqual(it_by_ach["ach_s22_1"]["match_id"], "match_dem_s22_1_ach_s22_1")
        self.assertEqual(it_by_ach["ach_s22_1"]["note"], "双方已确认小试排期")
        self.assertEqual(it_by_ach["ach_s22_2"]["status"], "closed")


if __name__ == "__main__":
    unittest.main()
