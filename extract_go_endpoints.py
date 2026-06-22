#!/usr/bin/env python3
"""Standalone/debug entrypoint for the Go multi-router endpoint extractor.

Usage:
    .venv/bin/python extract_go_endpoints.py [repo_root] [--load REPO_ID]

Without --load it just prints the extracted records (per-framework counts and a
listing) -- handy for iterating on the fixtures. With --load it writes them to
Postgres via the same idempotent owned-set loader the orchestrator uses.

    .venv/bin/python extract_go_endpoints.py repos/gin --load github.com/gin-gonic/gin
    .venv/bin/python extract_go_endpoints.py fixtures/go_routers
"""
import sys
from pathlib import Path

from extractors.go_extractor import extract_routes, OWNED_FRAMEWORKS
from extractors import endpoints_db as db

ROOT = Path(__file__).resolve().parent
LANGUAGE = "go"


def main(argv: list[str]) -> int:
    repo_root = argv[0] if argv and not argv[0].startswith("--") else "repos/gin"
    load_repo = None
    if "--load" in argv:
        i = argv.index("--load")
        load_repo = argv[i + 1]

    root = (ROOT / repo_root).resolve()
    records = extract_routes(root)

    by_fw: dict[str, list] = {}
    for r in records:
        by_fw.setdefault(r.framework, []).append(r)

    print(f"go extractor -> {root}")
    print(f"  total     : {len(records)} routes")
    for fw in sorted(by_fw):
        recs = by_fw[fw]
        resolved = sum(1 for r in recs if r.resolved)
        methods = sorted({r.http_method for r in recs})
        print(f"  {fw:8}: {len(recs):4}  (resolved {resolved}, unresolved {len(recs) - resolved})  methods={methods}")

    # detailed listing for inspection (fixtures use this)
    if load_repo is None:
        print("\n  framework  method   route_path                      handler            file:line")
        for r in sorted(records, key=lambda r: (r.framework, r.file_path, r.line)):
            print(f"  {r.framework:9}  {r.http_method:7}  {str(r.route_path):30}  {str(r.handler):18}  {r.file_path}:{r.line}"
                  + (f"   [{r.notes}]" if r.notes else ""))
        return 0

    conn = db.connect()
    try:
        db.ensure_schema(conn)
        loaded = db.load_records(conn, load_repo, LANGUAGE, records, OWNED_FRAMEWORKS)
    finally:
        conn.close()
    print(f"\n  loaded    : {loaded} rows into endpoints (repo={load_repo})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
