"""Offline ownership planning and a bounded, immutable source cache."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from .github import GitHubError, _integer, _sha, validate_repo
from .repositories import normalize_repository

CACHE_BYTES = 64 * 1024 * 1024
CACHE_ENTRIES = 10000
_CACHE_ID = 0x4F535743


def partition(source, out, workers, batch_size):
    _integer(workers, "workers", 1, 100)
    _integer(batch_size, "batch_size", 1, 100)
    owners = [[] for _ in range(workers)]
    seen = set()
    with source.open("rb") as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Use an inventory of at most 4 MiB")
    for row in raw.decode("utf-8-sig").splitlines():
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        repo = normalize_repository(row)
        if repo in seen:
            continue
        seen.add(repo)
        if len(seen) > 50000:
            raise ValueError("Use at most 50,000 repositories per inventory")
        # Rendezvous hashing keeps unchanged owners when a PC joins the fleet.
        index = max(
            range(workers),
            key=lambda i: hashlib.sha256(f"{repo}/{i}".encode()).digest(),
        )
        owners[index].append(repo)
    if not seen:
        raise ValueError("Supply at least one repository")
    out.mkdir(parents=True, exist_ok=False)
    counts = {}
    for i, repos in enumerate(owners, 1):
        name = f"pc-{i:02}"
        counts[name] = len(repos)
        repos.sort()
        for offset in range(0, len(repos), batch_size):
            path = out / f"{name}-batch-{offset // batch_size + 1:04}.json"
            data = {
                "schema_version": 1,
                "groups": {"default": repos[offset : offset + batch_size]},
            }
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {
        "status": "fleet_planned",
        "unique_repositories": len(seen),
        "assignments": counts,
        "output": str(out.resolve()),
        "batch_size": batch_size,
    }


def _verified(raw, sha, limit):
    if len(raw) > limit or b"\0" in raw:
        return False
    return (
        hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        == sha.lower()
    )


def _initialize(db):
    """Create one cache per state directory. Never alter another SQLite database."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app_id, version) == (_CACHE_ID, 1):
            return
        if (
            app_id
            or version
            or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        ):
            raise ValueError("Unsupported or unrelated source cache database")
        db.execute(
            "CREATE TABLE blobs (sha TEXT PRIMARY KEY, body BLOB NOT NULL, seen INTEGER NOT NULL)"
        )
        db.execute("CREATE INDEX lru ON blobs(seen)")
        db.execute(
            "CREATE TABLE totals (entries INTEGER NOT NULL, size INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO totals VALUES (0, 0)")
        # Keep payload accounting in the same transaction as each mutation.
        # A cache miss must not scan every BLOB accumulated on this PC.
        db.execute("""CREATE TRIGGER added AFTER INSERT ON blobs BEGIN
            UPDATE totals SET entries=entries+1, size=size+length(new.body);
            END""")
        db.execute("""CREATE TRIGGER removed AFTER DELETE ON blobs BEGIN
            UPDATE totals SET entries=entries-1, size=size-length(old.body);
            END""")
        db.execute("""CREATE TRIGGER replaced AFTER UPDATE OF body ON blobs BEGIN
            UPDATE totals SET size=size+length(new.body)-length(old.body);
            END""")
        db.execute(f"PRAGMA application_id={_CACHE_ID}")
        db.execute("PRAGMA user_version=1")


def _store(db, sha, raw, capacity):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO blobs VALUES(?,?,?)
            ON CONFLICT(sha) DO UPDATE SET body=excluded.body, seen=excluded.seen""",
            (sha, raw, time.time_ns()),
        )
        count, size = db.execute("SELECT entries, size FROM totals").fetchone()
        if size <= capacity and count <= CACHE_ENTRIES:
            return
        # Leave room for the next batch, keeping the new blob even when
        # it uses the whole allowance. Read at most 128 small keys at once.
        target = max(len(raw), capacity * 9 // 10)
        while size > target or count > CACHE_ENTRIES * 9 // 10:
            oldest = db.execute(
                "SELECT sha,length(body) FROM blobs WHERE sha != ? ORDER BY seen, rowid LIMIT 128",
                (sha,),
            ).fetchall()
            if not oldest:
                break
            for key, length in oldest:
                db.execute("DELETE FROM blobs WHERE sha=?", (key,))
                size -= length
                count -= 1
                if size <= target and count <= CACHE_ENTRIES * 9 // 10:
                    break


class CachedSource:
    """Refresh metadata and reuse verified files across commit-pinned tasks."""

    def __init__(self, client, path: Path, capacity=CACHE_BYTES):
        self.client, self.path = client, path
        self.capacity = _integer(capacity, "cache capacity")
        self._initialized = False

    def __getattr__(self, name):
        return getattr(self.client, name)

    def blob(self, repo, sha, max_bytes):
        validate_repo(repo)
        if not _sha(sha):
            raise ValueError("Invalid blob SHA")
        sha = sha.lower()
        _integer(max_bytes, "blob size limit")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            if not self._initialized:
                _initialize(db)
                self._initialized = True
            row = db.execute(
                "SELECT body FROM blobs WHERE sha=? AND length(body)<=?",
                (sha, max_bytes),
            ).fetchone()
            if row and isinstance(row[0], bytes) and _verified(row[0], sha, max_bytes):
                try:
                    text = row[0].decode("utf-8")
                except UnicodeDecodeError:
                    pass
                else:
                    with db:
                        db.execute(
                            "UPDATE blobs SET seen=? WHERE sha=?", (time.time_ns(), sha)
                        )
                    return text
            # Release SQLite transactions while waiting for GitHub.
            content = self.client.blob(repo, sha, max_bytes)
            raw = content.encode("utf-8")
            if not _verified(raw, sha, max_bytes):
                raise GitHubError("Blob content does not match its pinned Git ID")
            if len(raw) <= self.capacity:
                _store(db, sha, raw, self.capacity)
            return content
