"""Offline fleet assignments and verified, bounded cache behavior."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from oss_sweep import cli, fleet
from oss_sweep.github import GitHubError
from oss_sweep.repositories import RepositoryStore


def _blob_id(text):
    raw = text.encode()
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inventory = self.root / "inventory.txt"

    def plan(self, workers, name, batch_size):
        out = self.root / name
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(
                [
                    "--json",
                    "fleet",
                    str(self.inventory),
                    "--workers",
                    str(workers),
                    "--batch-size",
                    str(batch_size),
                    "--out",
                    str(out),
                ]
            )
        self.assertEqual(code, 0)
        event = json.loads(output.getvalue())
        self.assertEqual(event["status"], "fleet_planned")
        assignments = {}
        for path in out.glob("*.json"):
            pc = path.name.split("-batch-")[0]
            repos = RepositoryStore(path).resolve()
            self.assertGreater(len(repos), 0)
            self.assertLessEqual(len(repos), batch_size)
            for repo in repos:
                self.assertNotIn(repo, assignments)
                assignments[repo] = pc
        self.assertEqual(len(assignments), event["unique_repositories"])
        self.assertEqual(len(assignments), sum(event["assignments"].values()))
        return assignments

    def test_thousands_of_repositories_have_stable_disjoint_owners_as_fleet_grows(self):
        repos = [f"owner/project-{i}" for i in range(2500)]
        rows = [
            "# Comment",
            "",
            "git@github.com:OWNER/Project-0.git",
            "https://github.com/Owner/PROJECT-1/",
            *repos,
        ]
        self.inventory.write_text("\n".join(rows), encoding="utf-8-sig")
        first = self.plan(10, "initial", 20)
        self.assertEqual(set(first), set(repos))
        self.inventory.write_text("\n".join(reversed(rows)), encoding="utf-8")
        self.assertEqual(first, self.plan(10, "reordered", 50))
        expanded = self.plan(20, "expanded", 100)
        self.assertEqual(set(first), set(expanded))
        moved = [repo for repo in repos if first[repo] != expanded[repo]]
        self.assertTrue(moved)
        self.assertTrue(all(int(expanded[repo].split("-")[1]) > 10 for repo in moved))

    def test_invalid_inventories_and_options_leave_no_partial_output(self):
        out = self.root / "new"
        for rows in (
            "# empty",
            "user/repo\nbad",
            "a" * (4194304 + 1),
            "\n".join(f"user/r{i}" for i in range(50001)),
        ):
            self.inventory.write_text(rows, encoding="utf-8")
            with self.assertRaises(ValueError):
                fleet.partition(self.inventory, out, 1, 20)
            self.assertFalse(out.exists())
        self.inventory.write_text("owner/repo", encoding="utf-8")
        for workers, batch in [(True, 1), (0, 1), (1, 0), (1, 101), (101, 1), (1, 1.5)]:
            with self.assertRaises(ValueError):
                fleet.partition(self.inventory, out, workers, batch)
            self.assertFalse(out.exists())
        out.mkdir()
        with self.assertRaises(FileExistsError):
            fleet.partition(self.inventory, out, 1, 20)


class SourceCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "source.sqlite3"
        self.client = Mock()
        self.cache = fleet.CachedSource(self.client, self.path, capacity=10)

    def read(self, text, limit=100):
        self.client.blob.return_value = text
        return self.cache.blob("owner/repo", _blob_id(text), limit)

    def check_totals(self):
        with closing(sqlite3.connect(self.path)) as db:
            count, size = db.execute("SELECT entries, size FROM totals").fetchone()
            self.assertEqual(
                (count, size),
                db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(length(body)),0) FROM blobs"
                ).fetchone(),
            )
            self.assertLessEqual(size, self.cache.capacity)
            self.assertLessEqual(count, fleet.CACHE_ENTRIES)
            return {row[0] for row in db.execute("SELECT body FROM blobs")}

    def test_reuses_verified_content_across_processes_and_refreshes_metadata(self):
        self.assertEqual(self.read("source"), "source")
        new = fleet.CachedSource(self.client, self.path)
        self.assertEqual(
            new.blob("other/repo", _blob_id("source").upper(), 6), "source"
        )
        self.client.blob.assert_called_once()
        for _ in range(2):
            new.repository("owner/repo")
        self.assertEqual(self.client.repository.call_count, 2)
        self.assertEqual(self.check_totals(), {b"source"})

    def test_tamper_causes_refetch_and_replacement_with_correct_accounting(self):
        self.read("source")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE blobs SET body=?", (b"bad",))
        self.assertEqual(self.read("source"), "source")
        self.assertEqual(self.client.blob.call_count, 2)
        self.assertEqual(self.check_totals(), {b"source"})
        self.client.blob.return_value = "other"
        with self.assertRaises(GitHubError):
            self.cache.blob("owner/repo", _blob_id("expected"), 100)
        self.assertEqual(self.check_totals(), {b"source"})

    def test_enforces_limits_and_input_validation_even_on_a_hit(self):
        self.read("abc")
        for repo, sha, limit in (
            ("bad", _blob_id("abc"), 3),
            ("owner/repo", "bad", 3),
            ("owner/repo", _blob_id("abc"), True),
        ):
            with self.assertRaises(ValueError):
                self.cache.blob(repo, sha, limit)
        self.client.blob.assert_called_once()
        with self.assertRaises(GitHubError):
            self.read("abc", 2)
        with self.assertRaises(GitHubError):
            self.read("a\0b")
        self.assertEqual(self.read("over capacity"), "over capacity")
        self.assertEqual(self.check_totals(), {b"abc"})

    def test_bounded_lru_retains_hot_files_and_constrains_tiny_entries(self):
        with patch.object(fleet.time, "time_ns", side_effect=range(1, 20)):
            for text in ("aaa", "bbbb", "aaa", "cccc"):
                self.read(text)
        self.assertEqual(self.check_totals(), {b"aaa", b"cccc"})
        self.read("0123456789")
        self.assertEqual(self.check_totals(), {b"0123456789"})
        with patch.object(fleet, "CACHE_ENTRIES", 3):
            for text in ("", "x", "y", "z"):
                self.read(text)
            self.assertEqual(self.check_totals(), {b"y", b"z"})

    def test_concurrent_clients_share_the_same_payload_cap(self):
        texts = [str(i).zfill(3) for i in range(24)]

        def fetch(text):
            client = Mock()
            client.blob.return_value = text
            cache = fleet.CachedSource(client, self.path, capacity=10)
            return cache.blob("owner/repo", _blob_id(text), 10)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(fetch, texts)), texts)
        self.assertLessEqual(len(self.check_totals()), 3)

    def test_refuses_an_unrelated_sqlite_file(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE unrelated (id INTEGER)")
        with self.assertRaises(ValueError):
            self.read("abc")
        self.client.blob.assert_not_called()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT name FROM sqlite_master").fetchall(),
                [("unrelated",)],
            )
