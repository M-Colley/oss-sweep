"""Managed launcher tests with staged local sources and no GitHub traffic."""

from contextlib import chdir, closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from oss_sweep import cli, managed, verified_source


SOURCE = Path(__file__).resolve().parents[1]
FIRST = "1" * 40
SECOND = "2" * 40


def stage(destination, sha=FIRST):
    shutil.copytree(
        SOURCE / "oss_sweep",
        destination / "oss_sweep",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        SOURCE / "skills",
        destination / "skills",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copyfile(SOURCE / "pyproject.toml", destination / "pyproject.toml")
    (destination / "fixture.txt").write_text(sha)
    (destination / "oss_sweep" / "verified_source.py").write_text(
        "def latest(current, destination):\n"
        "    (destination.parent.parent / 'checked.txt').write_text(current)\n"
        "    raise RuntimeError('simulation: offline')\n",
        encoding="utf-8",
    )
    return sha


class ManagedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "managed app"
        self.launcher = self.home / "oss-sweep.py"
        self.work = self.root / "trusted workspace"
        self.work.mkdir()
        self.latest = self.enterContext(
            patch.object(
                verified_source,
                "latest",
                side_effect=lambda current, destination: stage(destination),
            )
        )

    def invoke(self, *args, code=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cli.main(["--json", *map(str, args)])
        self.assertEqual(result, code, output.getvalue())
        return json.loads(output.getvalue())

    def run_script(self, *args, code=0, script=None):
        result = subprocess.run(
            [sys.executable, "-I", str(script or self.launcher), *map(str, args)],
            cwd=self.work,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "PYTHONPATH": str(self.work)},
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def install(self):
        result = self.invoke("managed", "install", self.home)
        self.assertEqual(Path(result["launcher"]), self.launcher)
        self.assertEqual(result["revision"], FIRST)
        self.assertIsNone(self.latest.call_args.args[0])
        return managed._read(self.home)

    def test_opt_in_installation_is_isolated_and_supports_scheduled_monitor(self):
        self.invoke("--state-dir", self.root / "initial", "demo")
        self.latest.assert_not_called()
        gh = self.root / "tools" / "gh.exe"
        gh.parent.mkdir()
        gh.touch()
        with chdir(self.work):
            self.invoke("managed", "install", Path("..") / self.home.name, "--gh", gh)
        self.assertEqual(managed._read(self.home)["gh"], str(gh))
        (self.work / "oss_sweep.py").write_text("raise RuntimeError('wrong source')")
        help_text = self.run_script("monitor", "--help").stdout
        self.assertIn("--inbox", help_text)
        result = json.loads(self.run_script("--json", "demo").stdout)
        self.assertTrue(result["synthetic"])
        self.assertTrue(Path(result["report"]).is_relative_to(self.work))
        self.assertFalse((self.home / "checked.txt").exists())
        self.assertFalse(list((self.home / "versions").rglob("__pycache__")))

    def test_preserves_developer_directories_and_leaves_no_partial_install(self):
        (self.work / "edits.txt").write_text("local edits")
        self.invoke("managed", "install", self.work, code=2)
        self.latest.assert_not_called()
        self.assertEqual((self.work / "edits.txt").read_text(), "local edits")
        self.latest.side_effect = RuntimeError("upstream unavailable")
        self.invoke("managed", "install", self.home, code=2)
        self.assertFalse(self.home.exists())
        self.latest.side_effect = lambda current, destination: FIRST
        self.invoke("managed", "install", self.home, code=2)
        self.assertFalse(self.home.exists())

    def test_offline_fallback_daily_throttle_help_and_manual_disable(self):
        state = self.install()
        state["checked"] = 0
        managed._save(self.home, state)
        checked = self.home / "checked.txt"
        self.run_script("monitor", "--help")
        self.run_script("--no-update", "--json", "demo")
        self.run_script("updates", "disable")
        self.run_script("--json", "demo")
        self.assertFalse(checked.exists())
        self.run_script("updates", "enable")
        attempt = self.run_script("--json", "demo")
        self.assertTrue(json.loads(attempt.stdout)["synthetic"])
        self.assertIn("last verified version", attempt.stderr)
        self.assertEqual(checked.read_text(), FIRST)
        checked.unlink()
        self.run_script("--json", "demo")
        self.assertFalse(checked.exists())
        self.assertTrue(
            json.loads(self.run_script("updates", "status").stdout)["failed"]
        )
        self.run_script("updates", "refresh", code=2)
        self.assertEqual(checked.read_text(), FIRST)
        self.assertEqual(managed._read(self.home)["active"], state["active"])

    def test_successful_activation_integrity_failure_and_offline_rollback(self):
        state = self.install()
        now = state["checked"]
        fetch = Mock(
            side_effect=lambda current, destination: stage(destination, SECOND)
        )
        with patch.object(managed.runpy, "run_path", return_value={"latest": fetch}):
            managed._select(self.home, None, now=now + 86399)
            fetch.assert_not_called()
            changed, tree = managed._select(self.home, None, now=now + 86400)
            self.assertEqual(fetch.call_args.args[0], FIRST)
            self.assertEqual(tree.name, SECOND)
            self.assertEqual(changed["previous"], state["active"])
            self.assertEqual(changed["active"]["sha"], SECOND)
            fetch.side_effect = None
            fetch.return_value = None
            same, _ = managed._select(self.home, "refresh", now=now + 86401)
            self.assertEqual(same["previous"], state["active"])
        cache = tree / "oss_sweep" / "__pycache__"
        cache.mkdir()
        (cache / "junk.pyc").write_bytes(b"ignored")
        self.run_script("--json", "demo")
        (tree / "oss_sweep" / "cli.py").write_text(
            "raise AssertionError('changed source executed')"
        )
        error = self.run_script("--json", "demo", code=2)
        self.assertIn("rollback", error.stderr)
        rolled_back = json.loads(self.run_script("updates", "rollback").stdout)
        self.assertEqual(rolled_back["active"], state["active"])
        self.assertFalse(rolled_back["enabled"])
        self.run_script("--json", "demo")
        self.run_script("updates", "rollback", code=2)

    def test_failed_probe_and_concurrent_launch_keep_the_working_version(self):
        state = self.install()

        def broken(current, destination):
            sha = stage(destination, SECOND)
            (destination / "oss_sweep" / "cli.py").write_text(
                "raise RuntimeError('cannot start')"
            )
            return sha

        with patch.object(managed.runpy, "run_path", return_value={"latest": broken}):
            with self.assertRaisesRegex(ValueError, "Update failed"):
                managed._select(self.home, "refresh", now=1)
        self.assertFalse((self.home / "versions" / SECOND).exists())
        self.assertEqual(managed._read(self.home)["active"], state["active"])
        with closing(sqlite3.connect(self.home / "updates.lock")) as lock:
            lock.execute("BEGIN IMMEDIATE")
            self.run_script("--json", "demo")
            self.run_script("updates", "refresh", code=2)
        self.assertFalse((self.home / "checked.txt").exists())

    def test_managed_skill_tracks_the_stable_launcher_and_its_own_workspace(self):
        state = self.install()
        skill = self.root / "installed-skill"
        installed = json.loads(
            self.run_script("--json", "skill", "install", "--path", skill).stdout
        )
        self.assertEqual(Path(installed["workspace"]), self.work)
        pointer = json.loads((skill / "skill.local.json").read_text())
        self.assertEqual(Path(pointer["managed_launcher"]), self.launcher)
        state["checked"] = 0
        managed._save(self.home, state)
        result = self.run_script("--json", "demo", script=installed["launcher"])
        self.assertTrue(
            Path(json.loads(result.stdout)["report"]).is_relative_to(self.work)
        )
        self.assertEqual((self.home / "checked.txt").read_text(), FIRST)
