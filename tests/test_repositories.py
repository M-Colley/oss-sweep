from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from oss_sweep import repositories
from oss_sweep.repositories import MAX_FILE_BYTES, RepositoryStore, normalize_repository


class RepositoryNormalizationTests(unittest.TestCase):
    def test_owner_names_and_github_clone_urls_have_one_identity(self):
        values = ["  Owner/Project  ", "https://github.com/Owner/Project", "https://github.com/Owner/Project/",
                  "https://github.com/Owner/Project.git", "https://github.com/Owner/Project.git/",
                  "git@github.com:Owner/Project.git", "https://GitHub.com/OWNER/PROJECT"]
        self.assertEqual({normalize_repository(value) for value in values}, {"owner/project"})
        self.assertEqual(normalize_repository("owner/actual.git"), "owner/actual.git")

    def test_ambiguous_or_external_addresses_are_rejected(self):
        invalid = [None, True, [], "", "owner", "github.com/owner/project", "owner/project/path",
                   "https://example.com/owner/project", "http://github.com/owner/project",
                   "https://github.com.evil.test/owner/project", "https://user:pass@github.com/owner/project",
                   "https://github.com:443/owner/project", "https://github.com/owner/project?",
                   "https://github.com/owner/project#", "https://github.com/owner/project/tree/main",
                   "https://github.com/owner/project//", "https://github.com/%6fwner/project",
                   "git@other.example:owner/project.git", "owner/project\nother/project", "owner/.."]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_repository(value)


class RepositoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "oss-sweep-repos.json"
        self.store = RepositoryStore(self.path)

    def imported_file(self, name, content):
        path = self.root / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_groups_deduplicate_normalize_and_persist_without_accounts(self):
        self.assertEqual(self.store.resolve(), [])
        first = self.store.add(["Owner/One", "https://github.com/OWNER/ONE.git", "owner/two"])
        self.assertEqual(first["added"], ["owner/one", "owner/two"])
        self.assertEqual(first["already_present"], [])
        second = self.store.add(["OWNER/ONE", "owner/three"])
        self.assertEqual(second["added"], ["owner/three"])
        self.assertEqual(second["already_present"], ["owner/one"])
        self.store.add(["owner/one", "owner/four"], group="Python libraries")
        reopened = RepositoryStore(self.path)
        all_groups = reopened.list()
        self.assertEqual(all_groups["count"], 4)
        self.assertEqual(all_groups["count_basis"], "unique_repositories")
        self.assertEqual(all_groups["membership_count"], 5)
        self.assertEqual(all_groups["group_count"], 2)
        self.assertEqual(reopened.resolve("Python libraries"), ["owner/one", "owner/four"])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual(saved["groups"]["default"], ["owner/one", "owner/two", "owner/three"])
        with self.assertRaises(ValueError):
            reopened.resolve("missing")

    def test_removal_is_scoped_and_reports_missing_entries(self):
        self.store.add(["owner/one", "owner/two"])
        self.store.add(["owner/one"], group="other")
        removed = self.store.remove(["https://github.com/OWNER/ONE", "owner/missing", "owner/one"])
        self.assertEqual(removed["removed"], ["owner/one"])
        self.assertEqual(removed["missing"], ["owner/missing"])
        self.assertEqual(removed["repositories"], ["owner/two"])
        self.assertEqual(self.store.resolve("other"), ["owner/one"])
        with self.assertRaises(ValueError):
            self.store.remove(["owner/one"], group="missing")

    def test_imports_text_json_discovery_and_registry_into_selected_group(self):
        text = self.imported_file("repos.txt", "\ufeff# Favorites\n\nOwner/One\n  # comment\nhttps://github.com/owner/two.git\nOWNER/ONE\n")
        self.assertEqual(self.store.import_file(text)["added"], ["owner/one", "owner/two"])
        listed = self.imported_file("list.json", json.dumps(["owner/three", "Owner/One"]))
        self.assertEqual(self.store.import_file(listed)["added"], ["owner/three"])
        discovery = self.imported_file("discovery.json", json.dumps({"query": "language:Python", "repositories": [
            {"repository": "owner/four", "stars": 12}, {"repository": "OWNER/ONE"}]}))
        self.assertEqual(self.store.import_file(discovery)["added"], ["owner/four"])
        exported = self.imported_file("exported.json", json.dumps({"schema_version": 1, "groups": {
            "a": ["owner/five", "owner/one"], "b": ["owner/five", "owner/six"]}}))
        imported = self.store.import_file(exported, group="imported")
        self.assertEqual(imported["repositories"], ["owner/five", "owner/one", "owner/six"])
        self.assertEqual(self.store.list("imported")["count"], 3)
        self.assertNotIn("a", self.store.list()["groups"])

    def test_invalid_existing_registry_is_never_overwritten(self):
        invalid_documents = [b"not JSON", b'{"schema_version":2,"groups":{}}',
                             b'{"schema_version":true,"groups":{}}', b'{"schema_version":1,"groups":[]}',
                             b'{"schema_version":1,"groups":{"default":["evil.invalid/owner/repo"]}}',
                             b'{"schema_version":1,"groups":{},"groups":{"lost":[]}}',
                             b" " * (MAX_FILE_BYTES + 1)]
        for raw in invalid_documents:
            with self.subTest(size=len(raw)):
                self.path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self.store.add(["owner/safe"])
                self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(list(self.root.glob(".oss-sweep-repos-*")), [])

    def test_malformed_import_is_atomic_and_does_not_add_a_valid_prefix(self):
        self.store.add(["owner/original"])
        before = self.path.read_bytes()
        for name, content in (("mixed.txt", "owner/valid\nhttps://other.invalid/owner/repo\n"),
                              ("malformed.json", '{"repositories":[{"repository":"owner/valid"},{}]}'),
                              ("wrong.json", '["owner/valid", false]')):
            path = self.imported_file(name, content)
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.import_file(path)
            self.assertEqual(self.path.read_bytes(), before)

    def test_global_unique_repository_and_group_limits_preserve_existing_data(self):
        thousand = [f"owner/repo{index}" for index in range(1000)]
        self.store.add(thousand)
        self.store.add(thousand, group="overlapping")
        self.assertEqual(self.store.list()["count"], 1000)
        self.assertEqual(self.store.list()["membership_count"], 2000)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.store.add(["owner/extra"], group="overlapping")
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text(json.dumps({"schema_version": 1, "groups": {f"group{i}": [] for i in range(100)}}))
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.store.add(["owner/repo"], group="one-too-many")
        self.assertEqual(self.path.read_bytes(), before)

    def test_concurrent_writers_do_not_lose_additions(self):
        workers = 8
        barrier = threading.Barrier(workers)

        def add(index):
            local = RepositoryStore(self.path)
            barrier.wait(timeout=5)
            return local.add([f"owner/repo{index}"])

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(add, range(workers)))
        self.assertEqual(sum(len(result["added"]) for result in results), workers)
        self.assertEqual(set(self.store.resolve()), {f"owner/repo{i}" for i in range(workers)})

    def test_external_edit_observed_before_replacement_aborts_write(self):
        self.store.add(["owner/original"])
        external = b'{"schema_version": 99, "groups": {}}'
        real_mkstemp = repositories.tempfile.mkstemp

        def edit_during_write(*args, **kwargs):
            self.path.write_bytes(external)
            return real_mkstemp(*args, **kwargs)

        with patch.object(repositories.tempfile, "mkstemp", side_effect=edit_during_write), self.assertRaises(ValueError):
            self.store.add(["owner/new"])
        self.assertEqual(self.path.read_bytes(), external)
        self.assertEqual(list(self.root.glob(".oss-sweep-repos-*")), [])

    def test_busy_registry_has_a_bounded_actionable_failure(self):
        other = RepositoryStore(self.path)
        with self.store._locked(), patch.object(repositories, "LOCK_TIMEOUT_SECONDS", 0):
            with self.assertRaisesRegex(ValueError, "registry is busy"):
                other.add(["owner/repo"])
        self.assertFalse(self.path.exists())

    def test_busy_empty_sidecar_is_left_untouched_until_lock_release(self):
        # Pause the first writer between locking the sidecar and populating it.
        with self.store.lock_path.open("x+b") as owner:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(repositories, "LOCK_TIMEOUT_SECONDS", 0):
                with self.assertRaisesRegex(ValueError, "registry is busy"):
                    self.store.add(["owner/repo"])
            self.assertEqual(self.store.lock_path.stat().st_size, 0)
            self.assertFalse(self.path.exists())
        self.assertEqual(self.store.add(["owner/repo"])["added"], ["owner/repo"])

    def test_invalid_arguments_and_oversized_imports_are_bounded(self):
        for values in ("owner/repo", [False], ["owner/repo", "owner/.."]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.store.add(values)
        for group in ("", " ", "x" * 81, "bad\nname", "unsafe\u009bname", False):
            with self.subTest(group=group), self.assertRaises(ValueError):
                self.store.add(["owner/repo"], group)
        oversized = self.root / "oversized.txt"
        oversized.write_bytes(b" " * (MAX_FILE_BYTES + 1))
        with self.assertRaises(ValueError):
            self.store.import_file(oversized)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
