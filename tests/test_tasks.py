import copy
import hashlib
import unittest

from oss_sweep.github import GitHubError
from oss_sweep.proposals import check_diff
from oss_sweep.tasks import build_prompt, campaign_hints, prepare_task, safe_source_path, task_id, validate_task


def blob_sha(content):
    raw = content.encode("utf-8")
    return hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()


class SnapshotClient:
    def __init__(self, files, extra_entries=()):
        self.content = {blob_sha(value): value for value in files.values()}
        self.tree = {"tree": [
            {"path": path, "sha": blob_sha(value), "size": len(value.encode("utf-8")), "mode": "100644", "type": "blob"}
            for path, value in files.items()
        ] + list(extra_entries), "truncated": False}
        self.downloads = []
        self.metadata = {}

    def snapshot(self, repo):
        return {"license": {"spdx_id": "MIT"}, **self.metadata}, "a" * 40, self.tree

    def blob(self, repo, sha, max_bytes):
        self.downloads.append((repo, sha, max_bytes))
        return self.content[sha]


class TaskTests(unittest.TestCase):
    limits = {"max_files": 8, "max_file_bytes": 1000, "max_context_bytes": 4000}

    def prepare(self, client=None, **overrides):
        args = dict(client=client or SnapshotClient({"src/example.py": "value = 1\n"}),
                    repo="small-project/example", kind="bugfix", objective="Fix the reported boundary case.",
                    target="", requested_files=[], limits=self.limits)
        args.update(overrides)
        return prepare_task(**args)

    def test_bundle_pins_commit_and_verifies_blob_bytes(self):
        client = SnapshotClient({"src/example.py": "value = 'é'\n"})
        task = self.prepare(client)
        validate_task(task)
        self.assertEqual(task["base_sha"], "a" * 40)
        self.assertEqual(task["files"][0]["blob_sha"], blob_sha("value = 'é'\n"))
        self.assertEqual(task["validation_status"], "not_run")
        client.content[next(iter(client.content))] = "value = 'tampered'\n"
        with self.assertRaises(GitHubError):
            self.prepare(client)

    def test_hints_report_github_settings_that_restrict_pull_requests(self):
        client = SnapshotClient({"src/example.py": "value = 1\n"})
        default = self.prepare(client)["hints"]
        cases = (({"pull_request_creation_policy": "collaborators_only"}, "collaborators_only"),
                 ({"has_pull_requests": False, "pull_request_creation_policy": "all"}, "has_pull_requests: false"),
                 ({"has_pull_requests": False, "pull_request_creation_policy": "collaborators_only"},
                  "has_pull_requests: false"),
                 ({"pull_request_creation_policy": "maintainers_only"}, "unrecognized pull_request_creation_policy"))
        for metadata, field in cases:
            with self.subTest(metadata=metadata):
                client.metadata = metadata
                task = self.prepare(client)
                validate_task(task)
                self.assertIn(field, task["hints"][0])
                self.assertEqual(task["hints"][1:], default)
        for metadata in ({}, {"has_pull_requests": True, "pull_request_creation_policy": "all"},
                         {"pull_request_creation_policy": ["collaborators_only"]}):
            with self.subTest(metadata=metadata):
                client.metadata = metadata
                self.assertEqual(self.prepare(client)["hints"], default)

    def test_explicit_files_take_precedence_and_auto_selection_stays_bounded(self):
        client = SnapshotClient({"README.md": "readme\n", "pyproject.toml": "[project]\n",
                                 "src/a.py": "a=1\n", "src/z.py": "z=1\n", "data/ignored.json": "{}"})
        task = self.prepare(client, requested_files=["src/z.py"], limits={**self.limits, "max_files": 2})
        self.assertEqual([file["path"] for file in task["files"]], ["src/z.py", "pyproject.toml"])
        self.assertEqual(len(client.downloads), 2)
        self.assertTrue(any(file["reason"] == "file count limit" for file in task["omitted"]))

    def test_context_bounds_count_utf8_and_paths_and_do_not_truncate_explicit_source(self):
        client = SnapshotClient({"a.py": "é" * 10, "b.py": "x"})
        task = self.prepare(client, limits={**self.limits, "max_context_bytes": 6})
        self.assertEqual([file["path"] for file in task["files"]], ["b.py"])
        self.assertEqual(len(client.downloads), 1)
        with self.assertRaises(ValueError):
            self.prepare(client, requested_files=["a.py"], limits={**self.limits, "max_context_bytes": 23})
        with self.assertRaises(ValueError):
            self.prepare(client, requested_files=["a.py"], limits={**self.limits, "max_file_bytes": 19})

    def test_task_includes_applicable_agent_guidance_for_source_files(self):
        source = "src/checks/example.py"
        guidance = ["AGENTS.md", "src/AGENTS.md", "src/checks/AGENTS.md"]
        client = SnapshotClient({path: path + "\n" for path in
                                 [source, *guidance, "examples/AGENTS.md"]})

        for requested in ([], [source]):
            with self.subTest(requested=requested):
                task = self.prepare(client, requested_files=requested)
                self.assertEqual([file["path"] for file in task["files"]], [source, *guidance])
                self.assertIn("bundled AGENTS.md files as evidence", build_prompt(task))

        task = self.prepare(client, requested_files=[source], limits={**self.limits, "max_files": 1})
        self.assertEqual([file["path"] for file in task["files"]], [source])
        self.assertEqual(task["omitted"], [{"path": path, "reason": "file count limit"} for path in guidance])

    def test_guidance_for_an_oversized_source_does_not_displace_eligible_source(self):
        client = SnapshotClient({"a/oversized.py": "x" * 101, "a/AGENTS.md": "guide\n", "z.py": "pass\n"})
        task = self.prepare(client, limits={**self.limits, "max_files": 1, "max_file_bytes": 100})
        self.assertEqual([file["path"] for file in task["files"]], ["z.py"])
        self.assertEqual(len(client.downloads), 1)

    def test_symlinks_and_unsafe_paths_are_not_downloaded(self):
        client = SnapshotClient({"safe.py": "pass\n"}, [
            {"path": "link.py", "type": "blob", "mode": "120000", "sha": "b" * 40, "size": 10},
            {"path": "../outside.py", "type": "blob", "mode": "100644", "sha": "c" * 40, "size": 10}])
        task = self.prepare(client)
        self.assertEqual([file["path"] for file in task["files"]], ["safe.py"])
        self.assertEqual(len(client.downloads), 1)
        for path in ["link.py", "../outside.py", "safe.py/../other.py"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.prepare(client, requested_files=[path])

    def test_task_identity_ignores_timestamp_but_tracks_source_target_and_objective(self):
        task = self.prepare()
        same = copy.deepcopy(task)
        same["created_at"] = "2099-01-01T00:00:00+00:00"
        self.assertEqual(task_id(same), task["id"])
        for field, value in [("objective", "Fix a different case"), ("target", "3.15"), ("base_sha", "b" * 40)]:
            changed = copy.deepcopy(task)
            changed[field] = value
            self.assertNotEqual(task_id(changed), task["id"])
        changed = copy.deepcopy(task)
        changed["files"][0]["content"] += "# changed\n"
        self.assertNotEqual(task_id(changed), task["id"])
        with self.assertRaises(ValueError):
            validate_task(changed)

    def test_imported_bundle_cannot_claim_a_different_blob_after_rehashing_task(self):
        for mutation in ["content", "missing_sha", "invalid_sha"]:
            task = self.prepare()
            if mutation == "content":
                task["files"][0]["content"] = "unrelated = True\n"
            elif mutation == "missing_sha":
                del task["files"][0]["blob_sha"]
            else:
                task["files"][0]["blob_sha"] = "not-a-blob-sha"
            task["id"] = task_id(task)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_task(task)

    def test_import_rejects_binary_case_collisions_unsafe_paths_and_unpinned_commits(self):
        for mutation in ["binary", "case_collision", "unsafe", "branch", "oversize"]:
            task = self.prepare()
            if mutation == "binary":
                task["files"][0]["content"] = "x\0y"
            elif mutation == "case_collision":
                task["files"].append({**task["files"][0], "path": task["files"][0]["path"].upper()})
            elif mutation == "unsafe":
                task["files"][0]["path"] = "../outside.py"
            elif mutation == "branch":
                task["base_sha"] = "main"
            task["id"] = task_id(task)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_task(task, max_context_bytes=1 if mutation == "oversize" else 4000)

    def test_targets_are_required_when_importing_and_preparing_upgrade_tasks(self):
        for kind in ["python-wheel", "unity-upgrade"]:
            with self.subTest(stage="prepare", kind=kind), self.assertRaises(ValueError):
                self.prepare(kind=kind, target=" ")
            task = self.prepare(kind=kind, target="3.15" if kind == "python-wheel" else "6000.3.1f1")
            for value in [None, "", " " * 2]:
                invalid = copy.deepcopy(task)
                invalid["target"] = value
                invalid["id"] = task_id(invalid)
                with self.subTest(stage="validate", kind=kind, value=value), self.assertRaises(ValueError):
                    validate_task(invalid)

    def test_paths_are_portable_repository_relative_files(self):
        invalid = ["/abs.py", "C:/abs.py", "..", "a//b.py", "a/./b.py", ".git/config", "a\\b.py",
                   "A/NUL.txt", "aux.py", "a./b.py", "a /b.py", "control\n.py", "a:b.py"]
        for path in invalid:
            with self.subTest(path=path):
                self.assertFalse(safe_source_path(path))
        self.assertTrue(safe_source_path("src/normal_file.py"))

    def test_wheel_and_unity_hints_do_not_claim_unperformed_validation(self):
        wheel = campaign_hints([{"path": "pyproject.toml", "content": '[project]\nrequires-python = ">=3.10"\n'}], "python-wheel", "3.15")
        text = " ".join(wheel)
        self.assertIn("unverified", text)
        self.assertIn("abi3", text)
        self.assertIn("py3", text)
        self.assertIn("no PyPI inventory was queried", text)
        unity = campaign_hints([{"path": "ProjectSettings/ProjectVersion.txt", "content": "m_EditorVersion: 2022.3.21f1\n"}], "unity-upgrade", "6000.3.1f1")
        text = " ".join(unity)
        self.assertIn("2022.3.21f1", text)
        self.assertIn("6000.3.1f1", text)
        self.assertIn("insufficient evidence", text)
        self.assertIn("licensed Editor", text)

    def test_prompt_marks_source_as_untrusted_and_commands_as_suggestions(self):
        prompt = build_prompt(self.prepare())
        self.assertIn("untrusted", prompt)
        self.assertIn("Commands will not be executed", prompt)
        self.assertIn("Do not invent test execution", prompt)

    def test_import_rejects_component_case_aliases_and_file_directory_collisions(self):
        for paths in [["src/a.py", "SRC/b.py"], ["src", "src/b.py"]]:
            task = self.prepare()
            task["files"] = [{"path": path, "content": "x=1\n", "blob_sha": blob_sha("x=1\n")} for path in paths]
            task["id"] = task_id(task)
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                validate_task(task)
            with self.subTest(stage="explicit", paths=paths), self.assertRaises(ValueError):
                self.prepare(SnapshotClient({path: "x=1\n" for path in paths}), requested_files=paths)
        task = self.prepare(SnapshotClient({"src/a.py": "a=1\n", "SRC/b.py": "b=1\n"}))
        self.assertEqual(len(task["files"]), 1)
        self.assertIn("nonportable path collision", [item["reason"] for item in task["omitted"]])
        validate_task(task)

    def test_unknown_or_oversized_metadata_cannot_expand_an_imported_prompt(self):
        mutations = [
            {"extra": {"nested": {"arbitrary": "instructions"}}},
            {"hints": ["z" * 2049]},
            {"hints": ["z" * 2000] * 7},
            {"hints": ["short"] * 21},
            {"omitted": [{"path": f"file{i}" + "z" * 395, "reason": "context byte limit"} for i in range(50)]},
        ]
        for mutation in mutations:
            task = self.prepare()
            task.update(mutation)
            task["id"] = task_id(task)
            with self.subTest(fields=list(mutation)), self.assertRaises(ValueError):
                validate_task(task)
        task = self.prepare()
        task["files"][0]["extra"] = "arbitrary source metadata"
        task["id"] = task_id(task)
        with self.assertRaises(ValueError):
            validate_task(task)

    def test_optional_metadata_is_typed_and_cannot_claim_validation(self):
        for mutation in [
            {"repository_url": "https://elsewhere.example"}, {"license": ["MIT"]},
            {"tree_truncated": 1}, {"validation_status": "passed"}, {"created_at": "unbounded arbitrary text"},
            {"hints": {"unexpected": "table"}},
            {"omitted": [{"path": "../outside.py", "reason": "skipped"}]},
            {"omitted": [{"path": "safe.py", "reason": ["bad"]}]},
        ]:
            task = self.prepare()
            task.update(mutation)
            task["id"] = task_id(task)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_task(task)
        task = self.prepare()
        for optional in ["created_at", "repository_url", "license", "tree_truncated", "validation_status", "hints", "omitted"]:
            task.pop(optional, None)
        task["id"] = task_id(task)
        validate_task(task)

    def test_unexpected_valid_toml_shapes_produce_static_hints_instead_of_crashing(self):
        texts = ['project="unexpected"\n', 'tool=[]\n', '[project]\nrequires-python=42\n',
                 '[project]\nrequires-python="' + 'x' * 513 + '"\n',
                 '[tool]\ncibuildwheel="wrong table type"\n']
        for text in texts:
            with self.subTest(text=text):
                hints = campaign_hints([{"path": "pyproject.toml", "content": text}], "python-wheel", "3.15")
                self.assertIn("malformed or unexpected metadata", " ".join(hints))
                task = self.prepare(SnapshotClient({"pyproject.toml": text}), kind="python-wheel", target="3.15")
                validate_task(task)
        deeply_nested = 'unrelated=' + '[' * 1200 + '0' + ']' * 1200
        hints = campaign_hints([{"path": "pyproject.toml", "content": deeply_nested}], "python-wheel", "3.15")
        self.assertIn("malformed or unexpected metadata", " ".join(hints))

    def test_serialized_prompt_obeys_the_supplied_source_allowance(self):
        task = self.prepare()
        source_bytes = sum(len(file["content"].encode()) + len(file["path"].encode()) for file in task["files"])
        prompt = build_prompt(task, max_context_bytes=source_bytes)
        self.assertLessEqual(len(prompt.encode()), source_bytes * 6 + 65536)
        with self.assertRaises(ValueError):
            build_prompt(task, max_context_bytes=source_bytes - 1)

    def test_many_diff_additions_are_stopped_by_a_changed_file_limit(self):
        task = self.prepare()
        sections = [f"diff --git a/new{i}.py b/new{i}.py\nnew file mode 100644\n--- /dev/null\n+++ b/new{i}.py\n@@ -0,0 +1 @@\n+pass\n" for i in range(101)]
        self.assertEqual(check_diff(task, "".join(sections[:100]))["status"], "matches_snapshot")
        result = check_diff(task, "".join(sections))
        self.assertEqual(result["status"], "invalid")
        self.assertIn("100 changed-file limit", result["detail"])


if __name__ == "__main__":
    unittest.main()
