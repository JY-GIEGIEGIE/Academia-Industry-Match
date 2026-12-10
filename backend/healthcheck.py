#!/usr/bin/env python3
"""Worker healthcheck: the database is reachable and is not read-only protected."""

from __future__ import annotations

import os
import sys

import psycopg

try:  # python backend/healthcheck.py
    from db_guard import assert_writable_db
except ModuleNotFoundError:  # python -m backend.healthcheck
    from backend.db_guard import assert_writable_db


def main() -> int:
    dsn = os.environ.get("DATABASE_URL", "")
    try:
        assert_writable_db(dsn)
    except RuntimeError as exc:
        print(f"database healthcheck failed: {exc}", file=sys.stderr)
        return 1
    try:
        psycopg.connect(dsn, connect_timeout=2).close()
    except Exception as exc:  # noqa: BLE001 - healthcheck must turn any error into exit 1
        print(f"database healthcheck failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
