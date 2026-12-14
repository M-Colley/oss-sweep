"""Offline checks for the updater's trust boundaries and atomic staging."""

import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from oss_sweep import verified_source as source

SHA = "1" * 40
PREVIOUS = "2" * 40


class SourceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dest = Path(folder.name) / "next"
        self.run_info = {
            "head_sha": SHA,
            "head_branch": "main",
            "event": "push",
            "head_repository": {"id": source.REPOSITORY_ID},
            "repository": {"id": source.REPOSITORY_ID},
            "path": f".github/workflows/{source.WORKFLOW}",
            "status": "completed",
            "conclusion": "success",
        }
        self.item = {
            "path": "sub/entry.py",
            "type": "blob",
            "mode": "100644",
            "sha": hashlib.sha1(b"blob 2\0ok", usedforsecurity=False).hexdigest(),
        }
        self.tree = {"tree": [self.item], "truncated": False}
        self.head = {"object": {"sha": SHA}}
        self.compare = {"status": "ahead"}
        with io.BytesIO() as stream:
            with zipfile.ZipFile(stream, "w") as archive:
                archive.comment = SHA.encode()
                archive.writestr(f"{source.PROJECT}-{SHA}/sub/entry.py", b"ok")
            self.download = self.enterContext(
                patch.object(source, "_read", return_value=stream.getvalue())
            )
        self.query = self.enterContext(
            patch.object(source, "_get", side_effect=self.api)
        )

    def api(self, path):
        if path.startswith("/actions/"):
            return {"workflow_runs": [self.run_info]}
        if path == "/git/ref/heads/main":
            return self.head
        if path == f"/compare/{PREVIOUS}...{SHA}?per_page=1":
            return self.compare
        if path == f"/git/trees/{SHA}?recursive=1":
            return self.tree
        self.fail(path)

    def test_checked_revision(self):
        self.assertEqual(source.latest(PREVIOUS, self.dest), SHA)
        self.assertEqual((self.dest / "sub/entry.py").read_bytes(), b"ok")
        self.assertIn(SHA, self.download.call_args.args[0])

    def test_same_revision_needs_one_request(self):
        self.assertIsNone(source.latest(SHA, self.dest))
        self.query.assert_called_once()
        self.download.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_ineligible_sources(self):
        for field, value in (
            ("head_branch", "next"),
            ("event", "pull_request"),
            ("head_repository", {"id": 1}),
            ("path", "other.yml"),
            ("status", "pending"),
            ("conclusion", "failure"),
            ("head_sha", "../bad"),
        ):
            with (
                self.subTest(field=field),
                patch.dict(self.run_info, {field: value}),
                self.assertRaises(RuntimeError),
            ):
                source.latest(None, self.dest)
        self.download.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_ref_moved_or_history_rewritten(self):
        for payload, change in (
            (self.head, {"object": {"sha": PREVIOUS}}),
            (self.compare, {"status": "diverged"}),
        ):
            with patch.dict(payload, change), self.assertRaises(RuntimeError):
                source.latest(PREVIOUS, self.dest)
        self.download.assert_not_called()

    def test_no_partial_install(self):
        for change in (
            {"mode": "120000"},
            {"sha": "0" * 40},
            {"path": "../escape"},
            {"path": "CON.txt"},
        ):
            with patch.dict(self.item, change), self.assertRaises(RuntimeError):
                source.latest(None, self.dest)
            self.assertFalse(self.dest.exists())
        self.download.return_value = b"corrupt"
        with self.assertRaises(RuntimeError):
            source.latest(None, self.dest)
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_existing_directory_untouched(self):
        self.dest.mkdir()
        (self.dest / "my-file").touch()
        with self.assertRaises(RuntimeError):
            source.latest(None, self.dest)
        self.assertTrue((self.dest / "my-file").exists())

    def test_offline(self):
        self.query.side_effect = TimeoutError()
        with self.assertRaises(RuntimeError):
            source.latest(None, self.dest)
        self.assertFalse(self.dest.exists())
