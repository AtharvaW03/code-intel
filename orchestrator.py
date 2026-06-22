#!/usr/bin/env python3
"""
orchestrator.py -- reads repos.yaml, clones repos if missing, indexes all with Zoekt,
and extracts+loads endpoint inventory for repos with a registered framework.
Usage: python3 orchestrator.py
"""
import os
import subprocess
import sys
from pathlib import Path

import yaml

from extractors.go_extractor import extract_routes, OWNED_FRAMEWORKS
from extractors import endpoints_db as db

CODEINTEL_ROOT = Path(__file__).parent.resolve()
REPOS_YAML     = CODEINTEL_ROOT / "repos.yaml"
INDEX_DIR      = CODEINTEL_ROOT / "index"
ZOEKT_IMAGE    = "ghcr.io/sourcegraph/zoekt"

# Maps a repos.yaml `framework` value (the extractor key) to (extractor_fn, owned_frameworks).
# The Go extractor detects the actual router (gin/chi/gorilla) per route and stores it in
# the DB `framework` column; `owned_frameworks` scopes the idempotent delete-then-insert.
EXTRACTORS = {
    "go": (extract_routes, OWNED_FRAMEWORKS),
}


def clone_if_missing(url: str, local_path: Path) -> str:
    """Returns 'cloned' or 'skipped'."""
    if (local_path / ".git").exists():
        return "skipped"
    local_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--depth=1", url, str(local_path)],
        check=True,
    )
    return "cloned"


def index_repo(local_path: Path) -> None:
    """Runs zoekt-git-index via Docker. Always runs (overwrites shard atomically)."""
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(
        [
            "docker", "run", "--rm",
            "--user", f"{uid}:{gid}",
            "-v", f"{CODEINTEL_ROOT}/repos:/repos:ro",
            "-v", f"{INDEX_DIR}:/index",
            ZOEKT_IMAGE,
            "zoekt-git-index", "-index", "/index", "-parallelism", "4",
            f"/repos/{local_path.name}",
        ],
        check=True,
    )


def shard_info(name: str) -> str:
    """Returns shard filename + size, or a not-found note.
    Zoekt prefixes shards with the git host, e.g. github.com%2Fowner%2Frepo_v16.zoekt,
    so glob with a leading wildcard to match regardless of host prefix.
    """
    escaped = name.replace("/", "%2F")
    matches = list(INDEX_DIR.glob(f"*{escaped}*.zoekt"))
    if not matches:
        return "(shard not found)"
    shard = matches[0]
    return f"{shard.name}  ({shard.stat().st_size / 1_048_576:.1f} MB)"


def extract_and_load(repo_name: str, local_path: Path, language: str, framework: str) -> int:
    """Runs the registered extractor for `framework` and loads results into Postgres.
    repo_id matches the host-qualified identifier used elsewhere, so re-running replaces
    the same rows instead of creating duplicates. The loader scopes its delete to the
    extractor's owned framework set so a multi-router repo stays idempotent per router.
    """
    extractor, owned = EXTRACTORS[framework]
    records = extractor(local_path)
    repo_id = f"github.com/{repo_name}"
    conn = db.connect()
    try:
        db.ensure_schema(conn)
        return db.load_records(conn, repo_id, language, records, owned)
    finally:
        conn.close()


def main() -> int:
    config = yaml.safe_load(REPOS_YAML.read_text())
    repos  = config["repos"]
    INDEX_DIR.mkdir(parents=True, exist_ok=True)

    failures = []
    for repo in repos:
        name       = repo["name"]
        url        = repo["url"]
        lang       = repo["language"]
        local_path = CODEINTEL_ROOT / repo["local_path"]

        print(f"\n{'─' * 60}")
        print(f"  {name}  [{lang}]")
        print(f"{'─' * 60}")
        try:
            action = clone_if_missing(url, local_path)
            print(f"  clone : {action}")
            index_repo(local_path)
            print(f"  index : OK  ->  {shard_info(name)}")

            framework = repo.get("framework")
            if framework in EXTRACTORS:
                loaded = extract_and_load(name, local_path, lang, framework)
                print(f"  extract: OK  ->  {loaded} endpoint rows (extractor={framework})")
            elif framework:
                print(f"  extract: skipped (no extractor registered for framework={framework!r})")
            else:
                print(f"  extract: skipped (no framework)")
        except Exception as exc:
            print(f"  ERROR : {exc}", file=sys.stderr)
            failures.append(name)

    print(f"\n{'─' * 60}")
    print(f"  {len(repos) - len(failures)}/{len(repos)} repos OK")
    if failures:
        print(f"  failed : {failures}")
    print(f"\n  Shards in {INDEX_DIR}:")
    for shard in sorted(INDEX_DIR.glob("*.zoekt")):
        print(f"    {shard.name}  ({shard.stat().st_size / 1_048_576:.1f} MB)")
    print(f"{'─' * 60}\n")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
