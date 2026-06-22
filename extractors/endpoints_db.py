"""endpoints_db.py -- Postgres connection, schema, and idempotent loader for the endpoints table."""
from __future__ import annotations

import os
from pathlib import Path

import psycopg

DEFAULT_DSN = "postgresql://codeintel:codeintel@localhost:5432/codeintel"
SCHEMA_SQL = Path(__file__).resolve().parent.parent / "sql" / "endpoints_schema.sql"


def connect():
    return psycopg.connect(os.environ.get("CODEINTEL_PG_DSN", DEFAULT_DSN))


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL.read_text())
    conn.commit()


def load_records(conn, repo: str, language: str, records, frameworks) -> int:
    """Idempotent load for an extractor that may emit rows under MULTIPLE frameworks.

    Each record carries its own `framework` and `extractor_version`. The delete is
    scoped to the full set of frameworks the extractor OWNS (not just the ones present
    this run), so a router removed from the repo has its stale rows cleared while sibling
    routers in a multi-router repo never lose rows. One transaction -> a failure rolls back.
    """
    rows = [
        (repo, language, r.framework, r.http_method, r.route_path, r.handler,
         r.file_path, r.line, r.group_prefix, r.resolved, r.notes, r.extractor_version)
        for r in records
    ]
    fw_list = sorted(frameworks)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM endpoints WHERE repo = %s AND framework = ANY(%s)", (repo, fw_list))
        if rows:
            cur.executemany(
                """INSERT INTO endpoints
                   (repo, language, framework, http_method, route_path, handler,
                    file_path, line, group_prefix, resolved, notes, extractor_version)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                rows,
            )
    conn.commit()
    return len(rows)
