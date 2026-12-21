"""Repository selection and campaign CLI integration without accounts or inference."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from oss_sweep import cli, dependencies, providers
from oss_sweep.github import GitHubError
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import validate_task


class SnapshotGitHub:
    def __init__(self):
        self.files = {
            "pyproject.toml": '[project]\nname="example"\nversion="0.1.0"\nrequires-python=">=3.10"\ndependencies=["requests>=2.1,<3"]\n',
            "package.json": '{"dependencies":{"lodash":"^4.17.0"},"scripts":{"postinstall":"exit 91"}}\n',
            "setup.py": "raise RuntimeError('repository code must not execute')\n",
        }
        self.snapshot_calls = []
        self.failures = set()
        self.discover = Mock(return_value={"repositories": [{"repository": "owner/found", "language": "Python", "stars": 2}],
                                          "returned": 1, "coverage": "Synthetic bounded search."})

    def snapshot(self, repository):
        self.snapshot_calls.append(repository)
        if repository in self.failures:
            raise GitHubError("Synthetic API access failure")
        entries = []
        for path, content in self.files.items():
            raw = content.encode("utf-8")
            digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            entries.append({"path": path, "sha": digest, "size": len(raw), "mode": "100644", "type": "blob"})
        return {"license": {"spdx_id": "MIT"}}, "a" * 40, {"tree": entries, "truncated": False}

    def blob(self, repository, sha, max_bytes):
        for content in self.files.values():
            raw = content.encode("utf-8")
            digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            if digest == sha:
                if len(raw) > max_bytes:
                    raise AssertionError("Test fixture exceeds its requested source bound")
                return content
        raise AssertionError("Unknown synthetic blob")


def pypi_release(name):
    return {"name": name, "version": "2.99.0", "requires_python": ">=3.10",
            "source": f"https://pypi.org/pypi/{name}/json", "metadata_only": True,
            "compatibility": "not_verified", "note": "Synthetic metadata; no compatibility tests."}


def npm_release(name):
    return {"name": name, "version": "4.18.0", "node": ">=18",
            "source": f"https://registry.npmjs.org/{name}/latest", "metadata_only": True,
            "compatibility": "not_verified", "note": "Synthetic metadata; no compatibility tests."}


class RepoCampaignCLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "policy" / "missing.toml"
        self.state = self.root / "state"
        self.registry = self.root / "lists" / "repositories.json"
        self.github = SnapshotGitHub()
        self.factory = self.start_patch(patch.object(cli, "GitHubClient", return_value=self.github))
        self.model = self.start_patch(patch.object(providers, "complete", side_effect=AssertionError("Planning must not call a model")))
        self.pypi = self.start_patch(patch.object(dependencies.PyPIClient, "latest", side_effect=pypi_release))
        self.npm = self.start_patch(patch.object(dependencies.NpmClient, "latest", side_effect=npm_release))
        self.process = self.start_patch(patch("subprocess.run", side_effect=AssertionError("Repository commands must not run")))
        self.shell = self.start_patch(patch("os.system", side_effect=AssertionError("Repository commands must not run")))
        self.start_patch(patch.dict("os.environ", {}, clear=True))

    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def tearDown(self):
        self.model.assert_not_called()
        self.process.assert_not_called()
        self.shell.assert_not_called()
        self.assertFalse(self.config.exists(), "Planning should not initialize a provider configuration")

    def invoke(self, *args, human=False, json_after=False, default_registry=False, config=None):
        argv = ["--config", str(config or self.config), "--state-dir", str(self.state)]
        if not default_registry:
            argv += ["--repos-file", str(self.registry)]
        if not human and not json_after:
            argv.append("--json")
        argv.extend(map(str, args))
        if not human and json_after:
            argv.append("--json")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        output = stdout.getvalue() or stderr.getvalue()
        return code, output if human else json.loads(output)

    def add(self, *repositories, group="default", default_registry=False):
        code, event = self.invoke("repos", "add", *repositories, "--group", group,
                                  default_registry=default_registry)
        self.assertEqual(code, 0, event)
        return event

    def read_task(self, event):
        task = json.loads(Path(event["task"]).read_text(encoding="utf-8"))
        validate_task(task)
        return task

    def test_repository_commands_normalize_urls_and_support_nested_json_without_accounts(self):
        code, added = self.invoke("repos", "add", "https://github.com/Owner/First.git",
                                  "git@github.com:Owner/Second.git", "OWNER/FIRST", "--group", "tools", json_after=True)
        self.assertEqual(code, 0, added)
        self.assertEqual(added["added"], ["owner/first", "owner/second"])
        code, listed = self.invoke("repos")
        self.assertEqual(code, 0, listed)
        self.assertEqual(listed["groups"]["tools"], ["owner/first", "owner/second"])
        code, removed = self.invoke("repos", "remove", "owner/first", "owner/absent", "--group", "tools")
        self.assertEqual(code, 0, removed)
        self.assertEqual(removed["removed"], ["owner/first"])
        self.assertEqual(removed["missing"], ["owner/absent"])
        code, readable = self.invoke("repos", "list", "--group", "tools", human=True)
        self.assertEqual(code, 0)
        self.assertIn("owner/second", readable)
        self.assertNotIn('"groups"', readable)
        self.factory.assert_not_called()

    def test_repository_imports_accept_text_json_and_discovery_and_reject_partial_bad_input(self):
        self.add("owner/keep", group="existing")
        formats = [("plain.txt", "# repositories\nhttps://github.com/owner/one\ngit@github.com:owner/two.git\n"),
                   ("array.json", '["owner/three"]'),
                   ("discovery.json", '{"repositories":[{"repository":"owner/four"}]}')]
        for name, text in formats:
            path = self.root / name
            path.write_text(text, encoding="utf-8")
            code, event = self.invoke("repos", "import", path, "--group", "imported")
            self.assertEqual(code, 0, event)
        before = self.registry.read_bytes()
        invalid = self.root / "invalid.json"
        invalid.write_text('["owner/new","invalid repository"]', encoding="utf-8")
        code, event = self.invoke("repos", "import", invalid, "--group", "imported")
        self.assertEqual(code, 2, event)
        self.assertEqual(self.registry.read_bytes(), before)
        _, listed = self.invoke("repos", "list")
        self.assertEqual(listed["groups"]["existing"], ["owner/keep"])
        self.assertEqual(listed["groups"]["imported"], ["owner/one", "owner/two", "owner/three", "owner/four"])
        self.factory.assert_not_called()

    def test_registry_defaults_beside_configuration_and_custom_override_stays_separate(self):
        added = self.add("owner/default", default_registry=True)
        default_path = self.config.parent / "oss-sweep-repos.json"
        self.assertEqual(Path(added["registry"]), default_path)
        self.assertTrue(default_path.is_file())
        self.add("owner/custom")
        _, default = self.invoke("repos", "list", default_registry=True)
        _, custom = self.invoke("repos", "list")
        self.assertEqual(default["groups"]["default"], ["owner/default"])
        self.assertEqual(custom["groups"]["default"], ["owner/custom"])

    def test_discovery_saves_explicit_group_or_default_save_and_remains_readable(self):
        code, grouped = self.invoke("discover", "--query", "language:Python", "--group", "search")
        self.assertEqual(code, 0, grouped)
        self.assertEqual(grouped["saved_group"], "search")
        self.assertEqual(grouped["saved_count"], 1)
        code, saved = self.invoke("discover", "--query", "topic:library", "--save")
        self.assertEqual(code, 0, saved)
        self.assertEqual(saved["saved_group"], "default")
        code, readable = self.invoke("discover", "--query", "topic:library", "--group", "search", human=True)
        self.assertEqual(code, 0)
        self.assertIn("owner/found", readable)
        self.assertIn("group search", readable)
        _, groups = self.invoke("repos", "list")
        self.assertEqual(groups["groups"]["search"], ["owner/found"])
        self.assertEqual(groups["groups"]["default"], ["owner/found"])

    def test_starred_discovery_saves_to_the_existing_repository_registry(self):
        self.github.starred = Mock(return_value={"starred_by": "M-Colley", "returned": 1,
                                                "repositories": [{"repository": "owner/starred"}]})

        code, grouped = self.invoke("discover", "--starred-by", "M-Colley", "--limit", "25", "--group", "stars")

        self.assertEqual(code, 0, grouped)
        self.assertEqual(grouped["saved_count"], 1)
        self.github.starred.assert_called_once_with("M-Colley", 25, start_page=1, start_offset=0)
        self.github.discover.assert_not_called()
        _, groups = self.invoke("repos", "list")
        self.assertEqual(groups["groups"]["stars"], ["owner/starred"])

    def test_new_star_checks_continue_from_the_checkpoint_saved_after_the_group(self):
        window = {"start": "2026-12-20T10:00:00Z", "seen": ["owner/new"]}
        batch = {"starred_by": "M-Colley", "window_start": "2026-12-14T12:30:15Z", "returned": 1, "remaining": 0,
                 "repositories": [{"repository": "owner/new", "starred_at": window["start"]}],
                 "complete": True, "next_window": window}
        self.github.starred_since = Mock(side_effect=[batch, {**batch, "returned": 0, "repositories": []}, batch])

        with patch.object(cli, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 21, 12, 30, 15, 900000, tzinfo=timezone.utc)
            code, first = self.invoke("discover", "--starred-by", "M-Colley", "--new", "--group", "new-stars")
        self.assertEqual(code, 0, first)
        self.github.starred_since.assert_called_once_with("M-Colley", "2026-12-14T12:30:15Z", seen=[], limit=30)
        self.assertEqual((first["saved_count"], first["checkpoint"]["first_check"], first["checkpoint"]["saved"]),
                         (1, True, True))
        _, groups = self.invoke("repos", "list")
        self.assertEqual(groups["groups"]["new-stars"], ["owner/new"])

        code, later = self.invoke("discover", "--starred-by", "m-colley", "--new", "--limit", "100")
        self.assertEqual(code, 0, later)
        self.github.starred_since.assert_called_with("m-colley", window["start"], seen=window["seen"], limit=100)
        self.assertFalse(later["checkpoint"]["first_check"])

        code, readable = self.invoke("discover", "--starred-by", "M-Colley", "--new", human=True)
        self.assertEqual(code, 0, readable)
        self.assertIn("owner/new | language unknown | 0 stars | starred 2026-12-20", readable)
        self.assertIn("The next --new check starts after these stars.", readable)

    def test_since_window_leaves_the_checkpoint_alone_and_star_options_need_starred_by(self):
        self.github.starred_since = Mock(return_value={"starred_by": "M-Colley", "repositories": [], "remaining": 0,
                                                       "next_window": {"start": "2026-12-01T00:00:00Z", "seen": []}})
        code, result = self.invoke("discover", "--starred-by", "M-Colley", "--since", "2026-12-01")
        self.assertEqual(code, 0, result)
        self.github.starred_since.assert_called_once_with("M-Colley", "2026-12-01T00:00:00Z", limit=30)
        self.assertNotIn("checkpoint", result)
        self.assertFalse((self.state / "stars.sqlite3").exists())

        for arguments in (("--query", "python", "--new"), ("--query", "python", "--since", "2026-12-01"),
                          ("--starred-by", "M-Colley", "--new", "--start-page", "2")):
            with self.subTest(arguments=arguments):
                code, error = self.invoke("discover", *arguments)
                self.assertEqual(code, 2, error)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("discover", "--starred-by", "M-Colley", "--new", "--since", "2026-12-01")
        self.assertEqual(self.github.starred_since.call_count, 1)
        self.github.discover.assert_not_called()

    def test_batch_prepare_combines_groups_exclusions_and_explicit_url_without_mutating_selection(self):
        self.add("owner/a", "owner/b", group="core")
        self.add("owner/b", "owner/c", group="other")
        self.add("owner/untouched", group="outside")
        before = self.registry.read_bytes()
        code, campaign = self.invoke("prepare", "https://github.com/Owner/D.git", "--group", "core", "--group", "other",
                                     "--exclude", "git@github.com:owner/b.git", "--limit", "3", "--kind", "bugfix",
                                     "--objective", "Review a reproducible behavior bug", "--enqueue")
        self.assertEqual(code, 0, campaign)
        self.assertEqual(campaign["status"], "campaign_prepared")
        self.assertTrue(campaign["using_default_limits"])
        self.assertEqual({item["repository"] for item in campaign["tasks"]}, {"owner/d", "owner/a", "owner/c"})
        self.assertEqual(set(self.github.snapshot_calls), {"owner/d", "owner/a", "owner/c"})
        self.assertEqual(self.registry.read_bytes(), before)
        queue = TaskQueue(self.state / "queue.sqlite3")
        for event in campaign["tasks"]:
            task = self.read_task(event)
            self.assertEqual(queue.get(task["id"])["task"], task)
            self.assertEqual(event["queue"]["status"], "queued")
        code, worker = self.invoke("worker")
        self.assertEqual(code, 2, worker)
        self.assertIn("configuration", worker["error"].lower())

    def test_config_exclusions_apply_to_explicit_and_saved_starred_repositories(self):
        policy = self.root / "campaign.toml"
        policy.write_text(cli.DEFAULT_CONFIG.replace(
            "exclude = []", 'exclude = ["Blocked-Org/*", "https://github.com/skip/one"]',
        ), encoding="utf-8")
        candidates = ["blocked-org/saved", "skip/one", "skip/two", "owner/allowed"]
        self.github.starred = Mock(
            return_value={"repositories": [{"repository": name} for name in candidates]}
        )
        code, saved = self.invoke(
            "discover",
            "--starred-by",
            "example",
            "--group",
            "campaign",
            config=policy,
        )
        self.assertEqual(code, 0, saved)
        self.assertEqual(saved["saved_count"], len(candidates))
        before = self.registry.read_bytes()

        code, prepared = self.invoke(
            "prepare", "https://github.com/Blocked-Org/explicit", "--group", "campaign",
            "--exclude", "skip/two", "--limit", "1", "--kind", "bugfix",
            "--objective", "Review a reproducible behavior bug", config=policy,
        )
        self.assertEqual(code, 0, prepared)
        self.assertEqual(prepared["repository"], "owner/allowed")
        self.assertEqual(self.github.snapshot_calls, ["owner/allowed"])
        self.assertEqual(self.registry.read_bytes(), before)

        self.factory.reset_mock()
        issue_result = self.invoke("issues", "blocked-org/saved", "--issue", "1", config=policy)
        upgrade_result = self.invoke("upgrade-libs", "skip/one", "--offline", config=policy)
        for code, event in (issue_result, upgrade_result):
            self.assertEqual(code, 2, event)
            self.assertIn("Repository exclusions matched all candidates", event["error"])
        self.factory.assert_not_called()

    def test_invalid_config_exclusion_fails_before_github_access(self):
        policy = self.root / "campaign.toml"
        policy.write_text(cli.DEFAULT_CONFIG.replace(
            "exclude = []", 'exclude = "blocked-org/*"',
        ), encoding="utf-8")
        code, event = self.invoke("issues", "owner/allowed", "--issue", "1", config=policy)
        self.assertEqual(code, 2, event)
        self.assertIn("repositories.exclude", event["error"])
        self.factory.assert_not_called()

    def test_empty_and_over_cap_selection_fail_before_any_github_access(self):
        self.add(*(f"owner/repo{index}" for index in range(21)), group="large")
        self.add("owner/only", group="one")
        base = ("--kind", "bugfix", "--objective", "Inspect a reproducible failure")
        selections = [("--group", "large", "--limit", "20"), ("--group", "one", "--exclude", "owner/only"),
                      ("owner/one", "--limit", "0")]
        for selection in selections:
            code, event = self.invoke("prepare", *selection, *base)
            self.assertEqual(code, 2, event)
            self.assertEqual(event["status"], "error")
        self.factory.assert_not_called()
        self.assertEqual(self.github.snapshot_calls, [])

    def test_single_url_task_can_be_exported_and_imported_without_initialization_or_api_key(self):
        destination = self.root / "external-task.json"
        code, event = self.invoke("prepare", "https://github.com/Owner/Single.git", "--kind", "python-wheel",
                                  "--target", "3.15", "--objective", "Review Python 3.15 compatibility",
                                  "--file", "pyproject.toml", "--out", destination)
        self.assertEqual(code, 0, event)
        self.assertEqual(event["status"], "task_prepared")
        task = self.read_task(event)
        self.assertEqual(task["repository"], "owner/single")
        self.assertEqual(task["target"], "3.15")
        code, exported = self.invoke("export-task", destination, "--out", self.root / "prompt.txt")
        self.assertEqual(code, 0, exported)
        self.assertFalse(exported["usage_tracked"])
        self.assertIn("pyproject.toml", Path(exported["prompt"]).read_text(encoding="utf-8"))
        result = self.root / "result.json"
        result.write_text(json.dumps({"summary": "More runtime evidence is needed", "unified_diff": "",
                                     "validation_commands": [], "risks": ["Compatibility has not been tested"]}), encoding="utf-8")
        code, imported = self.invoke("import-result", destination, "--result", result)
        self.assertEqual(code, 0, imported)
        self.assertEqual(imported["diff_check"]["status"], "no_patch")
        self.assertFalse(imported["usage"]["tracked"])
        self.assertFalse((self.state / "budget.sqlite3").exists())

    def test_upgrade_uses_bounded_current_registry_evidence_and_python_target_without_execution(self):
        destination = self.root / "upgrade-task.json"
        code, event = self.invoke("upgrade-libs", "owner/library", "--python", "3.15", "--package", "requests,lodash",
                                  "--allow-major", "--out", destination)
        self.assertEqual(code, 0, event)
        self.assertEqual(event["status"], "upgrade_prepared")
        self.assertFalse(event["offline"])
        self.assertEqual(event["registry_requests"], 2)
        task = self.read_task(event["tasks"][0])
        self.assertEqual(task["kind"], "dependency-upgrade")
        self.assertEqual(task["target"], "3.15")
        evidence = "\n".join(task["hints"])
        for value in ("requests", ">=2.1", "lodash", "^4.17.0", "2.99.0", "4.18.0", "pypi.org", "registry.npmjs.org"):
            self.assertIn(value, evidence)
        self.assertIn("Major-version changes are allowed", task["objective"])
        self.assertEqual(self.pypi.call_count, 1)
        self.assertEqual(self.npm.call_count, 1)
        self.assertEqual({call.args[0] for call in self.pypi.call_args_list}, {"requests"})
        self.assertEqual({call.args[0] for call in self.npm.call_args_list}, {"lodash"})

    def test_upgrade_alias_offline_preview_saves_no_task_or_queue_even_when_enqueue_requested(self):
        self.add("owner/preview", group="mine")
        before = self.registry.read_bytes()
        code, event = self.invoke("upgrade-deps", "--group", "mine", "--python", "3.15",
                                  "--package", "requests", "--offline", "--enqueue", "--dry-run")
        self.assertEqual(code, 0, event)
        self.assertTrue(event["dry_run"])
        self.assertFalse(event["queued"])
        self.assertEqual(event["registry_requests"], 0)
        self.assertNotIn("task", event["tasks"][0])
        self.assertNotIn("queue", event["tasks"][0])
        self.assertFalse((self.state / "tasks").exists())
        self.assertFalse((self.state / "queue.sqlite3").exists())
        self.assertEqual(self.registry.read_bytes(), before)
        self.pypi.assert_not_called()
        self.npm.assert_not_called()

    def test_upgrade_skips_empty_or_unmatched_projects_without_queue_or_registry_calls(self):
        for arguments in (("--package", "not-declared"), ()):
            if not arguments:
                self.github.files = {"pyproject.toml": '[project]\nname="stdlib-only"\nversion="1.0"\n'}
            code, event = self.invoke("upgrade-libs", "owner/library", *arguments, "--enqueue")
            self.assertEqual(code, 0)
            self.assertEqual(event["tasks"], [])
            self.assertEqual(event["skipped"][0]["repository"], "owner/library")
            self.assertEqual(event["registry_requests"], 0)
        self.assertFalse((self.state / "queue.sqlite3").exists())
        self.assertFalse((self.state / "tasks").exists())
        self.pypi.assert_not_called()
        self.npm.assert_not_called()

    def test_lookup_cap_is_global_and_source_failure_does_not_claim_whole_batch_success(self):
        self.github.failures.add("owner/bad")
        code, event = self.invoke("upgrade-libs", "owner/good-one", "owner/bad", "owner/good-two",
                                  "--max-lookups", "1", "--python", "3.15", "--enqueue")
        self.assertEqual(code, 2, event)
        self.assertEqual(event["registry_requests"], 1)
        self.assertEqual(self.pypi.call_count + self.npm.call_count, 1)
        self.assertEqual({item["repository"] for item in event["tasks"]}, {"owner/good-one", "owner/good-two"})
        self.assertEqual(event["failures"], [{"repository": "owner/bad", "error": "Synthetic API access failure"}])
        queue = TaskQueue(self.state / "queue.sqlite3")
        self.assertEqual(queue.counts()["queued"], 2)
        for prepared in event["tasks"]:
            self.assertGreater(prepared["unverified_count"], 0)
            self.assertEqual(queue.get(self.read_task(prepared)["id"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()
