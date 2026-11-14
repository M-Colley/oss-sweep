import hashlib
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from oss_sweep import dependencies
from oss_sweep.tasks import validate_task


class SnapshotClient:
    def __init__(self, files):
        self.content, self.entries, self.calls = {}, [], 0
        for path, content in files.items():
            raw = content.encode()
            sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            self.content[sha] = content
            self.entries.append({"path": path, "type": "blob", "mode": "100644", "sha": sha, "size": len(raw)})

    def snapshot(self, repo):
        self.calls += 1
        return {"license": {"spdx_id": "MIT"}}, "a" * 40, {"tree": self.entries}

    def blob(self, repo, sha, max_bytes):
        return self.content[sha]


class DependencyInventoryTests(unittest.TestCase):
    def inventory(self, files):
        return dependencies.dependency_inventory([{"path": path, "content": content} for path, content in files.items()])

    def test_python_runtime_optional_build_and_group_requirements_remain_scoped(self):
        text = '''[project]
dependencies = ['Requests[security]>=2; python_version < "3.15"', 'zope.interface>=6']
[project.optional-dependencies]
test = ['pytest>=8']
[build-system]
requires = ['setuptools>=68']
[dependency-groups]
docs = ['sphinx>=7', {include-group = 'shared'}]
'''
        inventory = self.inventory({"pyproject.toml": text})
        records = {item["name"]: item for item in inventory["dependencies"]}
        self.assertEqual(inventory["ecosystems"], ["python"])
        self.assertEqual(records["requests"]["scope"], "runtime")
        self.assertIn('python_version < "3.15"', records["requests"]["specifier"])
        self.assertEqual(records["zope-interface"]["specifier"], ">=6")
        self.assertEqual(records["pytest"]["scope"], "optional:test")
        self.assertEqual(records["setuptools"]["scope"], "build")
        self.assertEqual(records["sphinx"]["scope"], "group:docs")
        self.assertIn("not evaluated", " ".join(inventory["notes"]))

    def test_requirements_and_setup_cfg_do_not_execute_or_follow_references(self):
        inventory = self.inventory({
            "requirements-dev.txt": '# comment\nFlask==3.0 # pinned\n-r https://private.example/secret\npack @ https://private.example/secret.whl\n-e .\n--extra-index-url https://private.example\n',
            "setup.cfg": '[options]\ninstall_requires =\n numpy>=2\nsetup_requires =\n Cython>=3\n[options.extras_require]\ntest =\n pytest>=8\n',
            "setup.py": "raise RuntimeError('must never execute')\n",
        })
        self.assertEqual({item["name"] for item in inventory["dependencies"]}, {"flask", "numpy", "cython", "pytest"})
        self.assertNotIn("private.example", json.dumps(inventory))
        self.assertIn("no nested files or URLs were followed", " ".join(inventory["notes"]))
        self.assertIn("setup.py was not executed", " ".join(inventory["notes"]))

    def test_node_and_unity_scopes_skip_aliases_urls_and_workspace_dependencies(self):
        node = {"dependencies": {"react": "^18.0.0", "alias": "npm:real@1", "short": "owner/repo", "gh": "github:owner/repo", "local": "workspace:*", "cat": "catalog:"},
                "devDependencies": {"typescript": "~5.0.0"}, "peerDependencies": {"react": ">=18"}, "optionalDependencies": {"fsevents": "^2"}}
        unity = {"dependencies": {"com.unity.mathematics": "1.3.2", "com.company.git": "https://private.example/repo.git"}}
        inventory = self.inventory({"package.json": json.dumps(node), "Packages/manifest.json": json.dumps(unity)})
        self.assertEqual(inventory["ecosystems"], ["node", "unity"])
        self.assertEqual({item["name"] for item in inventory["dependencies"]}, {"react", "typescript", "fsevents", "com.unity.mathematics"})
        self.assertEqual({item["scope"] for item in inventory["dependencies"] if item["name"] == "react"}, {"dependencies", "peerDependencies"})
        self.assertNotIn("private.example", json.dumps(inventory))
        self.assertIn("Nonregistry", " ".join(inventory["notes"]))

    def test_continued_requirements_keep_markers_and_hashes_on_their_package(self):
        text = ('requests>=2; \\\n    python_version >= "3.9" and \\\n    sys_platform != "win32"\n'
                'urllib3==2.0 \\\n    --hash=sha256:abc \\\n    --hash=sha256:def\n'
                'incomplete>=1 \\\n')
        inventory = self.inventory({"requirements.txt": text})
        records = {item["name"]: item for item in inventory["dependencies"]}
        self.assertEqual(set(records), {"requests", "urllib3"})
        self.assertIn('python_version >= "3.9" and', records["requests"]["specifier"])
        self.assertIn('sys_platform != "win32"', records["requests"]["specifier"])
        self.assertEqual(records["urllib3"]["specifier"], "==2.0")
        self.assertIn("Unterminated", " ".join(inventory["notes"]))

    def test_malformed_dynamic_and_deep_manifests_become_notes_without_execution(self):
        inventory = self.inventory({"pyproject.toml": 'project="unexpected"\n', "package.json": '{"dependencies": []}', "setup.cfg": '[broken'})
        self.assertEqual(inventory["dependencies"], [])
        self.assertTrue(any("Malformed" in note for note in inventory["notes"]))
        deep = "unrelated=" + "[" * 1200 + "0" + "]" * 1200
        self.assertEqual(self.inventory({"pyproject.toml": deep})["dependencies"], [])
        dynamic = self.inventory({"pyproject.toml": '[project]\ndynamic=["dependencies"]\n'})
        self.assertIn("not executed", " ".join(dynamic["notes"]))

    def test_inventory_has_resource_bounds_and_deduplicates_exact_declarations(self):
        inventory = self.inventory({"requirements.txt": "\n".join(f"dep{i}==1" for i in range(501)) + "\ndep0==1\n"})
        self.assertEqual(len(inventory["dependencies"]), 500)
        self.assertIn("limited to 500", " ".join(inventory["notes"]))
        for files in [[{"path": "../outside", "content": "x"}], [{"path": "requirements.txt", "content": "x\0y"}], [{"path": "requirements.txt", "content": "x" * 1000001}]]:
            with self.subTest(length=len(files)), self.assertRaises(ValueError):
                dependencies.dependency_inventory(files)


class DependencyTaskTests(unittest.TestCase):
    limits = {"max_files": 12, "max_file_bytes": 16000, "max_context_bytes": 48000}

    def test_dependency_preparation_prioritizes_manifests_and_locks_without_registry_calls(self):
        files = {"CONTRIBUTING.md": "contribution guide", "README.md": "readme", "src/a.py": "pass\n",
                 "pyproject.toml": '[project]\ndependencies=["requests>=2"]\n', "requirements.txt": "pytest>=8\n",
                 "setup.cfg": "[options]\n", "package.json": '{"dependencies":{"react":"^18"}}',
                 "package-lock.json": "{}", "pnpm-lock.yaml": "lockfileVersion: 9\n"}
        client = SnapshotClient(files)
        with patch.object(dependencies, "build_opener") as network:
            task = dependencies.prepare_dependency_task(client, "owner/example", {**self.limits, "max_files": 6}, target_python="3.15")
        network.assert_not_called()
        self.assertEqual({file["path"] for file in task["files"]}, {"pyproject.toml", "requirements.txt", "setup.cfg", "package.json", "package-lock.json", "pnpm-lock.yaml"})
        self.assertEqual(task["kind"], "dependency-upgrade")
        self.assertIn("return an empty diff", task["objective"])
        self.assertIn("major version", task["objective"])
        validate_task(task, self.limits["max_context_bytes"])

    def test_package_filters_normalize_python_names_and_preserve_task_identity(self):
        client = SnapshotClient({"pyproject.toml": '[project]\ndependencies=["foo-bar>=1", "other>=2"]\n'})
        first = dependencies.prepare_dependency_task(client, "owner/example", self.limits, packages=["pypi:Foo_Bar"])
        second = dependencies.prepare_dependency_task(client, "owner/example", self.limits, packages=["pypi:Foo_Bar"])
        self.assertEqual(first["id"], second["id"])
        declared = " ".join(hint for hint in first["hints"] if hint.startswith("Declared dependencies"))
        self.assertIn('"name":"foo-bar"', declared)
        self.assertNotIn('"name":"other"', declared)
        validate_task(first)

    def test_bad_filters_and_python_targets_fail_before_source_requests(self):
        client = SnapshotClient({"requirements.txt": "requests>=2"})
        for kwargs in [{"target_python": "3.latest"}, {"packages": ["bad name"]}, {"packages": ["bogus:thing"]}, {"packages": ["@scope/name/extra"]}, {"objective": "x" * 2001}]:
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(ValueError):
                dependencies.prepare_dependency_task(client, "owner/example", self.limits, **kwargs)
        self.assertEqual(client.calls, 0)

    def test_large_inventory_remains_within_task_hint_and_metadata_bounds(self):
        client = SnapshotClient({"requirements.txt": "\n".join(f"dependency{i}>=1" for i in range(300))})
        task = dependencies.prepare_dependency_task(client, "owner/example", self.limits)
        validate_task(task)
        self.assertLessEqual(len(task["hints"]), 20)
        self.assertTrue(all(len(hint) <= 2048 for hint in task["hints"]))
        self.assertIn("bounded hints", " ".join(task["hints"]))


class FakeResponse(io.BytesIO):
    status = 200


class RegistryMetadataTests(unittest.TestCase):
    def test_pypi_accepts_large_release_history_while_npm_keeps_its_smaller_bound(self):
        payload = {"info": {"name": "example", "version": "2.0", "requires_python": ">=3.11"},
                   "release_history_placeholder": "x" * (1024 * 1024 + 1)}
        with patch.object(dependencies, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps(payload).encode())
            self.assertEqual(dependencies.PyPIClient().latest("example")["version"], "2.0")
        npm_payload = {"name": "example", "version": "2.0.0", "description": "x" * (1024 * 1024)}
        with patch.object(dependencies, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps(npm_payload).encode())
            with self.assertRaises(dependencies.NpmError) as caught:
                dependencies.NpmClient().latest("example")
            self.assertIn("1 MiB", str(caught.exception))
        with patch.object(dependencies, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(b"x" * (8 * 1024 * 1024 + 1))
            with self.assertRaises(dependencies.PyPIError) as caught:
                dependencies.PyPIClient().latest("example")
            self.assertIn("8 MiB", str(caught.exception))

    def test_pypi_uses_one_bounded_public_get_and_returns_unverified_candidate(self):
        payload = {"info": {"name": "Friendly_Bard", "version": "2.10.0", "requires_python": ">=3.11", "yanked": False}, "releases": {"99.0": []}}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "secret-api-key"}), patch.object(dependencies, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps(payload).encode())
            result = dependencies.PyPIClient().latest("Friendly.Bard")
        self.assertEqual(result["version"], "2.10.0")
        self.assertEqual(result["requires_python"], ">=3.11")
        self.assertTrue(result["metadata_only"])
        self.assertEqual(result["compatibility"], "not_verified")
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://pypi.org/pypi/friendly-bard/json")
        self.assertEqual(request.method, "GET")
        self.assertIsNone(request.data)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(factory.return_value.open.call_args.kwargs["timeout"], 10)
        self.assertEqual(factory.call_args.args[0].proxies, {})
        factory.return_value.open.assert_called_once()

    def test_npm_encodes_scoped_package_and_records_node_engine_without_resolution(self):
        payload = {"name": "@scope/tool", "version": "3.2.1", "engines": {"node": ">=20"}, "scripts": {"install": "must never execute"}}
        with patch.object(dependencies, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps(payload).encode())
            result = dependencies.NpmClient().latest("@scope/tool")
        self.assertEqual(result["node"], ">=20")
        self.assertEqual(result["compatibility"], "not_verified")
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://registry.npmjs.org/@scope%2Ftool/latest")
        self.assertEqual(request.method, "GET")
        self.assertNotIn("scripts", result)
        self.assertIsNone(request.get_header("Authorization"))

    def test_invalid_package_names_fail_without_a_request(self):
        with patch.object(dependencies, "build_opener") as factory:
            for client in [dependencies.PyPIClient(), dependencies.NpmClient()]:
                for name in ["../other", "https://other.example", "name?query", "name\n", "x" * 201]:
                    with self.subTest(client=type(client).__name__, name=name), self.assertRaises(ValueError):
                        client.latest(name)
        factory.assert_not_called()

    def test_pypi_prereleases_complex_versions_and_yanked_releases_are_not_guessed(self):
        for version in ["2.0rc1", "2.0.dev1", "1!2.0", "2.0.post1", "2.0+local"]:
            payload = {"info": {"name": "example", "version": version}}
            with self.subTest(version=version), patch.object(dependencies, "_registry_json", return_value=payload), self.assertRaises(dependencies.PyPIError):
                dependencies.PyPIClient().latest("example")
        with patch.object(dependencies, "_registry_json", return_value={"info": {"name": "example", "version": "2.0", "yanked": True}}), self.assertRaises(dependencies.PyPIError):
            dependencies.PyPIClient().latest("example")

    def test_npm_prerelease_deprecation_and_malformed_runtime_metadata_are_rejected(self):
        for payload in [
            {"name": "example", "version": "2.0.0-beta.1"},
            {"name": "example", "version": "2.0.0", "deprecated": "use another package"},
            {"name": "example", "version": "2.0.0", "engines": []},
            {"name": "example", "version": "2.0.0", "engines": {"node": [">=20"]}},
            {"name": "different", "version": "2.0.0"},
        ]:
            with self.subTest(payload=payload), patch.object(dependencies, "_registry_json", return_value=payload), self.assertRaises(dependencies.NpmError):
                dependencies.NpmClient().latest("example")

    def test_bad_metadata_is_redacted_for_both_registries(self):
        for client, error_type in [(dependencies.PyPIClient(), dependencies.PyPIError), (dependencies.NpmClient(), dependencies.NpmError)]:
            for raw in [b'{"private":"never-print-me"}', b"[]", b"{malformed", b"x" * (1024 * 1024 + 1)]:
                with self.subTest(client=type(client).__name__, length=len(raw)), patch.object(dependencies, "build_opener") as factory:
                    factory.return_value.open.return_value = FakeResponse(raw)
                    with self.assertRaises(error_type) as caught:
                        client.latest("example")
                    self.assertNotIn("never-print-me", str(caught.exception))

    def test_network_errors_are_sanitized_and_never_retried(self):
        for client, error_type in [(dependencies.PyPIClient(), dependencies.PyPIError), (dependencies.NpmClient(), dependencies.NpmError)]:
            for error in [URLError("secret-token"), HTTPError("https://secret-token.example", 429, "secret-token", {}, None)]:
                with self.subTest(client=type(client).__name__, error_type=type(error).__name__), patch.object(dependencies, "build_opener") as factory:
                    factory.return_value.open.side_effect = error
                    with self.assertRaises(error_type) as caught:
                        client.latest("example")
                    self.assertNotIn("secret-token", str(caught.exception))
                    factory.return_value.open.assert_called_once()
        with self.assertRaises(dependencies.RegistryError):
            dependencies._NoRedirect().redirect_request(None, None, 302, "secret-token", {}, "https://other.example")


if __name__ == "__main__":
    unittest.main()
