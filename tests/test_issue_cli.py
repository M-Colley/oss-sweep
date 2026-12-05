"""Issue inventory through proposal review, with SQLite and synthetic GitHub data."""

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import cli, providers
from oss_sweep.github import GitHubClient, GitHubError
from oss_sweep.issues import IssueCatalog
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import validate_task


REPOSITORY = "owner/example"
STAMP = "2026-11-15T10:20:30Z"


class FixtureGitHub(GitHubClient):
    def __init__(self, count=3):
        self.items = [{"number": number, "title": f"Fractional mean {number}",
                       "body": "src/average.py truncates the mean of [1, 2].", "state": "open",
                       "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
                       "labels": [{"name": "bug"}], "comments": 0, "updated_at": STAMP}
                      for number in range(1, count + 1)]
        self.files = {"README.md": "Synthetic research library\n",
                      "src/average.py": "def mean(values):\n    return sum(values) // len(values)\n"}
        self.base_sha = "a" * 40
        self.pages, self.snapshots, self.blobs = [], 0, 0
        self.snapshot_branches = []
        self.fail_page = None

    def get(self, path, params=None):
        if path == f"/repos/{REPOSITORY}":
            return {"full_name": REPOSITORY, "private": False, "archived": False, "disabled": False}
        if path.startswith(f"/repos/{REPOSITORY}/issues/"):
            return next(item for item in self.items if item["number"] == int(path.rsplit("/", 1)[-1]))
        raise AssertionError(f"Unexpected synthetic request: {path}")

    def get_list(self, path, params=None):
        if path.endswith("/comments"):
            return []
        self.pages.append(params["page"])
        if params["page"] == self.fail_page:
            raise GitHubError("GitHub returned HTTP 429; no retry was made")
        items = [item for item in self.items if params["state"] == "all" or item["state"] == params["state"]]
        if params.get("labels"):
            labels = set(params["labels"].casefold().split(","))
            items = [item for item in items if labels.issubset({label["name"].casefold() for label in item["labels"]})]
        offset = (params["page"] - 1) * params["per_page"]
        return items[offset:offset + params["per_page"]]

    def snapshot(self, repository, *, base_branch=None):
        self.snapshots += 1
        self.snapshot_branches.append(base_branch)
        if base_branch == "missing":
            raise GitHubError("GitHub returned HTTP 404")
        if base_branch not in (None, "dev"):
            raise AssertionError(f"Unexpected synthetic base branch: {base_branch}")
        entries = []
        for path, content in self.files.items():
            raw = content.encode()
            digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            entries.append({"path": path, "sha": digest, "size": len(raw), "mode": "100644", "type": "blob"})
        return {"license": {"spdx_id": "MIT"}}, self.base_sha, {"tree": entries, "truncated": False}

    def blob(self, repository, sha, max_bytes):
        self.blobs += 1
        for content in self.files.values():
            raw = content.encode()
            if hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == sha:
                return content
        raise AssertionError("Unknown synthetic blob")


class IssueCLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config, self.state = self.root / "policy.toml", self.root / "state"
        self.github = FixtureGitHub()
        factory = patch.object(cli, "GitHubClient", return_value=self.github)
        factory.start()
        self.addCleanup(factory.stop)

    def invoke(self, *arguments, human=False):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli.main(["--config", str(self.config), "--state-dir", str(self.state),
                             *([] if human else ["--json"]), *map(str, arguments)])
        text = output.getvalue() or error.getvalue()
        return code, text if human else json.loads(text)

    def test_inventory_and_cached_batches_need_no_model_or_configuration(self):
        with patch.object(providers, "complete") as model:
            code, inventory = self.invoke("issues", REPOSITORY, "--all")
            self.assertEqual(code, 0, inventory)
            self.assertEqual(inventory["issues_seen"], 3)
            self.assertTrue(inventory["repositories"][0]["complete"])
            self.assertEqual(self.github.snapshots, 0)
            self.assertEqual(inventory["tasks"], [])
            for expected in ([1, 2], [3]):
                code, batch = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue", "--max-tasks", "2")
                self.assertEqual(code, 0, batch)
                self.assertEqual([item["issue"] for item in batch["tasks"]], expected)
                self.assertTrue(all(Path(item["task"]).is_file() for item in batch["tasks"]))
            self.assertEqual(self.github.pages, [1])
            self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 3)
            self.assertFalse(self.config.exists())
            model.assert_not_called()

    def test_comments_and_source_updates_do_not_create_paid_duplicate_jobs(self):
        _, first = self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--max-tasks", "1")
        original = first["tasks"][0]["task_id"]
        self.github.items[0]["updated_at"] = "2026-11-15T12:00:00Z"
        self.github.items[0]["body"] += " Additional evidence."
        self.github.base_sha = "b" * 40
        _, repeated = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(repeated["tasks"], [])
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 1)
        _, refreshed = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue", "--refresh")
        self.assertNotEqual(refreshed["tasks"][0]["task_id"], original)
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 2)

    def test_prepared_host_task_can_be_enqueued_without_rereading_source(self):
        _, first = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        snapshots = self.github.snapshots
        _, queued = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue")
        self.assertEqual(queued["tasks"][0]["task_id"], first["tasks"][0]["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])
        self.assertEqual(self.github.snapshots, snapshots)

    def test_failed_branch_refresh_does_not_block_previously_prepared_work(self):
        _, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        code, failed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare",
                                   "--base-branch", "missing", "--refresh")
        self.assertEqual(code, 2, failed)
        self.assertIn("HTTP 404", failed["failures"][0]["error"])

        code, queued = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(code, 0, queued)
        self.assertEqual(queued["tasks"][0]["task_id"], default["tasks"][0]["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])

    def test_preparation_failures_only_block_retries_for_the_same_base_branch(self):
        code, failed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--base-branch", "missing")
        self.assertEqual(code, 2, failed)
        _, blocked = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--base-branch", "missing")
        self.assertIn("HTTP 404", blocked["skipped"][0]["previous_error"])
        code, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        self.assertEqual(code, 0, default)
        self.assertEqual(len(default["tasks"]), 1)

        code, failed = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare", "--file", "missing.py")
        self.assertEqual(code, 2, failed)
        code, alternate = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare", "--base-branch", "dev")
        self.assertEqual(code, 0, alternate)
        self.assertEqual(alternate["tasks"][0]["base_branch"], "dev")

    def test_explicit_base_branch_requires_refresh_before_reusing_issue_work(self):
        _, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        original = default["tasks"][0]
        catalog_path = self.state / "issues.sqlite3"
        with closing(sqlite3.connect(catalog_path)) as connection, connection:
            connection.execute("DROP TABLE prepared_branches")
            connection.execute("DROP TABLE branch_failures")
        before = catalog_path.read_bytes()

        code, preview = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue",
                                    "--base-branch", "dev", "--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["tasks"], [])
        self.assertIn("different base branch", preview["skipped"][0]["reason"])
        self.assertIn("--base-branch", preview["next_command"])
        self.assertFalse((self.state / "queue.sqlite3").exists())
        self.assertEqual(catalog_path.read_bytes(), before)

        code, refreshed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare",
                                      "--base-branch", "dev", "--refresh")
        self.assertEqual(code, 0, refreshed)
        switched = refreshed["tasks"][0]
        self.assertEqual(switched["base_branch"], "dev")
        self.assertEqual(self.github.snapshot_branches, [None, "dev"])
        self.assertEqual(switched["base_sha"], original["base_sha"])
        self.assertNotEqual(switched["task_id"], original["task_id"])
        saved = json.loads(Path(switched["task"]).read_text())
        self.assertEqual(saved["base_branch"], "dev")
        validate_task(saved)

        _, legacy = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(legacy["tasks"], [])
        self.assertIn("different base branch", legacy["skipped"][0]["reason"])
        snapshots = self.github.snapshots
        _, queued = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue", "--base-branch", "dev")
        self.assertEqual(queued["tasks"][0]["task_id"], switched["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])
        self.assertEqual(self.github.snapshots, snapshots)

    def test_preparation_failures_do_not_starve_later_cached_issues(self):
        self.invoke("issues", REPOSITORY, "--all")
        code, failed = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "2", "--file", "missing.py")
        self.assertEqual(code, 2, failed)
        self.assertEqual([item["issue"] for item in failed["failures"]], [1, 2])
        code, later = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "2")
        self.assertEqual(code, 0, later)
        self.assertEqual([item["issue"] for item in later["tasks"]], [3])
        code, retried = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--refresh")
        self.assertEqual(code, 0, retried)
        self.assertEqual(retried["tasks"][0]["issue"], 1)

    def test_saved_task_mapping_cannot_enqueue_another_issues_snapshot(self):
        _, prepared = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare")
        self.invoke("issues", REPOSITORY, "--issue", "1")
        catalog = IssueCatalog(self.state / "issues.sqlite3")
        catalog.register(REPOSITORY, 1, prepared["tasks"][0]["task_id"])
        code, rejected = self.invoke("issues", REPOSITORY, "--from-cache", "--issue", "1", "--enqueue")
        self.assertEqual(code, 2, rejected)
        self.assertIn("another repository or issue", rejected["failures"][0]["error"])
        self.assertFalse((self.state / "queue.sqlite3").exists())

    def test_dry_run_never_creates_or_modifies_catalog_tasks_manifest_or_queue(self):
        _, preview = self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--dry-run")
        self.assertEqual(len(preview["tasks"]), 3)
        self.assertNotIn("--from-cache", preview["next_command"])
        self.assertIn("--enqueue", preview["next_command"])
        self.assertNotIn("--dry-run", preview["next_command"])
        self.assertFalse(self.state.exists())
        self.invoke("issues", REPOSITORY, "--all")
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        code, preview = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue", "--dry-run")
        self.assertEqual(code, 0, preview)
        after = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_page_checkpoint_survives_rate_limit_and_resumes_into_the_same_catalog(self):
        self.github = FixtureGitHub(205)
        with patch.object(cli, "GitHubClient", return_value=self.github):
            self.github.fail_page = 2
            code, partial = self.invoke("issues", REPOSITORY, "--all")
            self.assertEqual(code, 2, partial)
            self.assertEqual(partial["issues_seen"], 100)
            self.assertIn("--resume", partial["repositories"][0]["resume_command"])
            self.github.fail_page = None
            code, remainder = self.invoke("issues", REPOSITORY, "--all", "--resume")
            self.assertEqual(code, 0, remainder)
            self.assertEqual(remainder["issues_seen"], 105)
            catalog = IssueCatalog(self.state / "issues.sqlite3")
            self.assertEqual(len(list(catalog.records(REPOSITORY, "open", []))), 205)
            self.assertTrue(remainder["repositories"][0]["complete"])

    def test_cached_preparation_rechecks_current_issue_state(self):
        self.invoke("issues", REPOSITORY, "--all")
        self.github.items[0]["state"] = "closed"
        _, batch = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "1")
        self.assertEqual(batch["tasks"], [])
        self.assertIn("no longer matches", batch["skipped"][0]["reason"])

    def test_new_comments_between_scan_and_preparation_keep_valid_coverage(self):
        self.github.items[0]["comments"] = 1
        comments = [{"url": f"https://github.com/{REPOSITORY}/issues/1#issuecomment-{number}",
                     "body": "New evidence", "updated_at": STAMP, "body_truncated": False} for number in (10, 11)]
        with patch.object(self.github, "issue_comments", return_value={"comments": comments, "comments_total": 2, "complete": True}):
            code, prepared = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        self.assertEqual(code, 0, prepared)
        task = json.loads(Path(prepared["tasks"][0]["task"]).read_text())
        self.assertEqual(task["issue"]["comments_total"], 2)
        self.assertTrue(task["issue"]["comments_complete"])
        validate_task(task)

    def test_issue_proposal_worker_respects_weekly_job_cap_and_preserves_provenance(self):
        self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--max-tasks", "2")
        self.invoke("init", "--provider", "ollama", "--model", "synthetic-model", "--weekly-jobs", "1")
        proposal = json.dumps({"summary": "Preserve a fractional mean.",
            "unified_diff": "diff --git a/src/average.py b/src/average.py\n--- a/src/average.py\n+++ b/src/average.py\n@@ -1,2 +1,2 @@\n def mean(values):\n-    return sum(values) // len(values)\n+    return sum(values) / len(values)\n",
            "validation_commands": ["python -m unittest"], "risks": []})
        with patch.object(cli, "diagnose", return_value={"ready_for_inference": True, "checks": []}), \
             patch.object(providers, "complete", return_value=providers.ProviderResult(proposal, 40, 10)) as model:
            _, worked = self.invoke("worker", "--max-jobs", "2")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(worked["counts"]["completed"], 1)
        self.assertEqual(worked["counts"]["blocked"], 1)
        report = json.loads(Path(worked["results"][0]["report"]).read_text())
        self.assertEqual(report["issue"]["url"], f"https://github.com/{REPOSITORY}/issues/1")
        self.assertEqual(report["diff_check"]["status"], "matches_snapshot")
        self.assertEqual(report["tests"], "not_run")
        self.assertEqual(report["publication"], "local_only")
        task = TaskQueue(self.state / "queue.sqlite3").get(report["task_id"])["task"]
        validate_task(task)
        self.assertIn('"issue"', model.call_args.args[1])
        self.assertEqual(self.github.snapshots, 1)
        self.assertEqual(self.github.blobs, len(task["files"]))

    def test_human_output_is_useful_and_invalid_limits_do_not_write(self):
        _, preview = self.invoke("issues", REPOSITORY, "--all", "--dry-run", human=True)
        self.assertIn("Zero model calls", preview)
        self.assertIn("owner/example: 3 issue(s)", preview)
        self.assertNotIn("truncates the mean", preview)
        code, error = self.invoke("issues", REPOSITORY, "--max-tasks", "0")
        self.assertEqual(code, 2)
        self.assertIn("--max-tasks", error["error"])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
