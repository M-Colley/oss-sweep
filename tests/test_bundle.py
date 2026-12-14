import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from oss_sweep.bundle import add_bundle_parser, bundle_command, prepare_bundle
from oss_sweep.config import DEFAULT_CONFIG
from oss_sweep.tasks import task_id, validate_task


@unittest.skipUnless(shutil.which("git"), "Git is required for local bundle tests")
class BundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        temporary = TemporaryDirectory(prefix="oss-sweep-bundle-")
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.checkout = cls.root / "synthetic checkout"
        cls.checkout.mkdir()
        cls.git("init", "--quiet", "--object-format=sha1", "--template=")
        cls.git("config", "core.autocrlf", "false")
        cls.git("config", "user.email", "fixture@example.test")
        cls.git("config", "user.name", "Fixture")
        (cls.checkout / "source").mkdir()
        (cls.checkout / "source" / "example.py").write_bytes(
            b"value = 'caf\xc3\xa9'\r\n"
        )
        (cls.checkout / "source" / "literal[1].py").write_bytes(b"literal = True\n")
        (cls.checkout / "source" / "literal1.py").write_bytes(b"other = True\n")
        (cls.checkout / "invalid.bin").write_bytes(b"\xff")
        (cls.checkout / "binary.bin").write_bytes(b"text\0")
        (cls.checkout / "large.txt").write_bytes(b"x" * 1000)
        cls.git("add", "--force", ".")
        link_sha = cls.git("hash-object", "-w", "--stdin", data=b"source/example.py")
        cls.git("update-index", "--add", "--cacheinfo", f"120000,{link_sha},link.txt")
        cls.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture")
        cls.commit = cls.git("rev-parse", "HEAD")
        cls.git("tag", "--no-sign", "-a", "fixture", "-m", "Fixture tag")
        cls.tag = cls.git("rev-parse", "refs/tags/fixture")
        (cls.checkout / "source" / "example.py").write_bytes(b"value = 'uncommitted'\n")
        cls.mirror = cls.root / "mirror.git"
        cls.git(
            "clone", "--quiet", "--bare", "--local", str(cls.checkout), str(cls.mirror)
        )

    @classmethod
    def git(cls, *args, data=None):
        completed = subprocess.run(
            ["git", *args],
            input=data,
            cwd=cls.checkout,
            capture_output=True,
            check=False,
            timeout=30,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        if completed.returncode:
            raise AssertionError(completed.stderr.decode("utf-8", errors="replace"))
        return completed.stdout.decode("utf-8").strip()

    def prepare(self, **override):
        arguments = {
            "checkout": self.checkout,
            "repository_url": "https://gitlab.com/mirror/example",
            "commit": self.commit,
            "kind": "bugfix",
            "objective": "Fix an example boundary condition",
            "target": "",
            "files": ["source/example.py"],
            "limits": tomllib.loads(DEFAULT_CONFIG)["limits"],
        }
        return prepare_bundle(**(arguments | override))

    def test_reads_pinned_bytes_from_checkout_and_bare_mirror(self):
        task = self.prepare()
        mirror_task = self.prepare(checkout=self.mirror)
        self.assertEqual(task["id"], mirror_task["id"])
        self.assertEqual(task["files"][0]["content"], "value = 'café'\r\n")
        self.assertEqual(task["repository"], "mirror/example")
        self.assertEqual(task["validation_status"], "not_run")
        self.assertEqual(task["base_sha"], self.commit)
        validate_task(task)

    def test_hosts_are_distinct_parts_of_the_task_identity(self):
        hosts = ("github.com", "gitlab.com", "codeberg.org")
        tasks = [
            self.prepare(repository_url=f"https://{host}/mirror/example")
            for host in hosts
        ]
        self.assertEqual(len({task["id"] for task in tasks}), 3)
        self.assertEqual(
            [task["repository_url"] for task in tasks],
            [f"https://{host}/mirror/example" for host in hosts],
        )
        changed = deepcopy(tasks[1])
        changed["repository_url"] = "https://gitlab.com/mirror/other"
        changed["id"] = task_id(changed)
        with self.assertRaisesRegex(ValueError, "URL does not match"):
            validate_task(changed)

    def test_foreign_task_rejects_github_issue_context(self):
        task = self.prepare(repository_url="https://codeberg.org/mirror/example")
        task["issue"] = {"url": "https://github.com/mirror/example/issues/1"}
        task["id"] = task_id(task)
        with self.assertRaisesRegex(ValueError, "only for GitHub"):
            validate_task(task)

    def test_rejects_noncanonical_urls(self):
        for url in (
            "http://gitlab.com/mirror/example",
            "https://gitlab.example/mirror/example",
            "https://user@gitlab.com/mirror/example",
            "https://gitlab.com:443/mirror/example",
            "https://gitlab.com/mirror/group/example",
            "https://gitlab.com/mirror/example?query=yes",
            "https://codeberg.org/mirror/example/#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.prepare(repository_url=url)

    def test_requires_a_local_full_commit_hash(self):
        for revision in ("HEAD", self.commit[:12], "f" * 40, self.tag):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.prepare(commit=revision)

    def test_accepts_literal_paths_and_rejects_nonregular_or_binary_files(self):
        literal = self.prepare(files=["source/literal[1].py"])
        self.assertEqual(literal["files"][0]["content"], "literal = True\n")
        for path in (
            "../source/example.py",
            "source",
            "source/missing.py",
            "link.txt",
            "invalid.bin",
            "binary.bin",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.prepare(files=[path])

    def test_honors_file_count_and_byte_limits(self):
        with self.assertRaisesRegex(ValueError, "file count"):
            self.prepare(files=[])
        with self.assertRaisesRegex(ValueError, "byte limit"):
            self.prepare(
                files=["large.txt"],
                limits={
                    "max_files": 2,
                    "max_file_bytes": 20,
                    "max_context_bytes": 100,
                },
            )
        with self.assertRaisesRegex(ValueError, "byte limit"):
            self.prepare(
                files=["source/example.py", "source/literal[1].py"],
                limits={
                    "max_files": 2,
                    "max_file_bytes": 100,
                    "max_context_bytes": 65,
                },
            )

    def test_ignores_inherited_git_repository_overrides(self):
        with patch.dict(
            os.environ, {"GIT_DIR": str(self.root / "bad"), "GIT_ALLOW_PROTOCOL": "all"}
        ):
            self.assertEqual(self.prepare()["base_sha"], self.commit)

    def test_command_writes_a_valid_task_and_reports_no_tests(self):
        parser = argparse.ArgumentParser()
        add_bundle_parser(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(
            [
                "bundle",
                "https://codeberg.org/mirror/example",
                "--checkout",
                str(self.mirror),
                "--commit",
                self.commit,
                "--objective",
                "Fix example behavior",
                "--file",
                "source/example.py",
            ]
        )
        with patch("oss_sweep.cli._emit") as emit:
            self.assertEqual(
                bundle_command(args, tomllib.loads(DEFAULT_CONFIG), self.root), 0
            )
        result = emit.call_args.args[0]
        self.assertEqual(result["status"], "bundle_prepared")
        self.assertEqual(result["calls_made"], 0)
        self.assertEqual(result["tests"], "not_run")
        task = json.loads(Path(result["task"]).read_text(encoding="utf-8"))
        validate_task(task)
