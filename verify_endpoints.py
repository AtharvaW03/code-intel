#!/usr/bin/env python3
"""Round-trip verification: print gin endpoint catalogue from Postgres.
Run from ~/codeintel:  .venv/bin/python verify_endpoints.py"""
from extractors import endpoints_db as db


def main() -> int:
    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM endpoints WHERE framework = %s", ("gin",))
        total = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM endpoints WHERE framework=%s AND NOT resolved", ("gin",))
        unresolved = cur.fetchone()[0]
        cur.execute(
            """SELECT http_method, route_path, handler, file_path, line
               FROM endpoints WHERE framework=%s AND resolved
               ORDER BY file_path, line LIMIT 25""", ("gin",))
        resolved_rows = cur.fetchall()
        cur.execute(
            """SELECT http_method, route_path, notes, file_path, line
               FROM endpoints WHERE framework=%s AND NOT resolved
               ORDER BY file_path, line LIMIT 10""", ("gin",))
        unresolved_rows = cur.fetchall()
    conn.close()

    print(f"== gin endpoints in Postgres: {total} total, {unresolved} unresolved ==\n")
    print(f"{'METHOD':7} {'ROUTE':28} {'HANDLER':20} LOCATION")
    for m, path, handler, fp, line in resolved_rows:
        print(f"{m:7} {(path or ''):28} {(handler or ''):20} {fp}:{line}")
    if unresolved_rows:
        print(f"\n-- sample unresolved (flagged, not dropped) --")
        for m, path, notes, fp, line in unresolved_rows:
            print(f"{m:7} {(path or '<none>'):28} [{notes}]  {fp}:{line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
