import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oss_sweep import skill_install


PROJECT = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT / "skills" / "oss-sweep" / "scripts" / "oss_sweep.py"


class SkillInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.source = self.base / "source"
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "SKILL.md").write_text('---\nname: oss-sweep\ndescription: "Test portable maintenance skill."\n---\n\n# OSS Sweep\n', encoding="utf-8")
        shutil.copyfile(LAUNCHER, self.source / "scripts" / "oss_sweep.py")
        self.destination = self.base / "installed" / "oss-sweep"
        self.workspace, self.unrelated = self.base / "shared", self.base / "other-cwd"
        self.workspace.mkdir()
        self.unrelated.mkdir()

    def install(self, **kwargs):
        return skill_install.install_skill(self.source, self.destination, PROJECT, self.workspace, **kwargs)

    def launch(self, path, *arguments, environment=None):
        env = os.environ.copy()
        env.pop("OSS_SWEEP_ROOT", None)
        if environment:
            env.update(environment)
        return subprocess.run([sys.executable, str(path), *map(str, arguments)], cwd=self.unrelated,
                              env=env, text=True, capture_output=True, timeout=30, check=False)

    def load_launcher(self, path):
        spec = importlib.util.spec_from_file_location("oss_sweep_skill_launcher_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_install_has_private_pointers_without_copying_local_configuration(self):
        (self.source / "skill.local.json").write_text('{"secret":"never-copy-me"}', encoding="utf-8")
        (self.source / "scripts" / "__pycache__").mkdir()
        (self.source / "scripts" / "__pycache__" / "junk.pyc").write_bytes(b"private cache")
        (self.source / ".env").write_text("API_KEY=never-copy-me", encoding="utf-8")
        result = self.install()
        pointer = json.loads((self.destination / "skill.local.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "skill_installed")
        self.assertEqual(pointer, {"project_root": str(PROJECT), "workspace": str(self.workspace)})
        self.assertNotIn("never-copy-me", json.dumps(pointer))
        self.assertFalse((self.destination / ".env").exists())
        self.assertFalse((self.destination / "scripts" / "__pycache__").exists())
        self.assertIn("never-copy-me", (self.source / "skill.local.json").read_text())
        self.assertEqual(Path(result["launcher"]), self.destination / "scripts" / "oss_sweep.py")

    def test_installed_launcher_uses_one_shared_workspace_from_unrelated_cwd(self):
        result = self.install()
        completed = self.launch(result["launcher"], "--json", "demo")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        event = json.loads(completed.stdout)
        self.assertEqual(event["status"], "demo_ready")
        self.assertEqual(event["calls_made"], 0)
        self.assertTrue(Path(event["task"]).is_relative_to(self.workspace))
        self.assertTrue(Path(event["report"]).is_file())
        self.assertFalse((self.unrelated / ".oss-sweep").exists())
        second = self.launch(result["launcher"], "--json", "repos", "list")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(Path(json.loads(second.stdout)["registry"]).parent, self.workspace)

    def test_workspace_and_pythonpath_cannot_shadow_the_validated_tool(self):
        result = self.install()
        shadow = self.workspace / "oss_sweep"
        shadow.mkdir()
        (shadow / "__init__.py").write_text("")
        (shadow / "__main__.py").write_text("raise SystemExit(93)\n")
        completed = self.launch(result["launcher"], "--json", "demo", environment={"PYTHONPATH": str(self.workspace)})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "demo_ready")

    def test_existing_destination_is_refused_without_changing_any_file(self):
        self.install()
        sentinel = self.destination / "keep.txt"
        sentinel.write_text("user content")
        before = {file.relative_to(self.destination): file.read_bytes() for file in self.destination.rglob("*") if file.is_file()}
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.install()
        after = {file.relative_to(self.destination): file.read_bytes() for file in self.destination.rglob("*") if file.is_file()}
        self.assertEqual(after, before)

    def test_source_destination_overlap_traversal_and_wrong_project_are_refused(self):
        for destination in [self.source, self.source / "nested", self.source.parent]:
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                skill_install.install_skill(self.source, destination, PROJECT, self.workspace)
        with self.assertRaises(ValueError):
            skill_install.install_skill(self.source, self.base / "missing" / ".." / "unsafe", PROJECT, self.workspace)
        wrong = self.base / "different-project"
        (wrong / "oss_sweep").mkdir(parents=True)
        (wrong / "oss_sweep" / "__main__.py").write_text("")
        (wrong / "pyproject.toml").write_text('[project]\nname="other-project"\n')
        with self.assertRaisesRegex(ValueError, "Project root"):
            skill_install.install_skill(self.source, self.destination, wrong, self.workspace)
        self.assertFalse(self.destination.parent.exists())

    def test_installed_package_mode_persists_workspace_and_invokes_isolated_module(self):
        with patch.object(skill_install, "_package_available", return_value=True), patch("oss_sweep.skill_install.Path.cwd", return_value=self.workspace):
            result = skill_install.install_skill(self.source, self.destination, project_root=None)
        pointer = json.loads((self.destination / "skill.local.json").read_text())
        self.assertIsNone(pointer["project_root"])
        self.assertEqual(pointer["workspace"], str(self.workspace))
        launcher = self.load_launcher(result["launcher"])
        with patch.dict("os.environ", {"OSS_SWEEP_ROOT": ""}), patch.object(launcher, "_package_available", return_value=True), patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=7)) as child:
            self.assertEqual(launcher.main(["--json", "repos", "list"]), 7)
        self.assertEqual(child.call_args.args[0], [sys.executable, "-I", "-m", "oss_sweep", "--json", "repos", "list"])
        self.assertEqual(child.call_args.kwargs["cwd"], self.workspace)
        self.assertNotIn("shell", child.call_args.kwargs)
        self.assertNotIn("env", child.call_args.kwargs)

    def test_missing_package_or_malformed_source_cannot_leave_partial_installations(self):
        with patch.object(skill_install, "_package_available", return_value=False), self.assertRaisesRegex(ValueError, "not installed"):
            skill_install.install_skill(self.source, self.destination, project_root=None, workspace=self.workspace)
        self.assertFalse(self.destination.parent.exists())
        (self.source / "SKILL.md").write_text('---\nname: another-skill\ndescription: test\n---\n')
        with self.assertRaisesRegex(ValueError, "name: oss-sweep"):
            self.install()
        self.assertFalse(self.destination.parent.exists())

    def test_copy_failure_cleans_only_its_staging_directory(self):
        self.destination.parent.mkdir()
        sentinel = self.destination.parent / "unrelated.txt"
        sentinel.write_text("keep")
        with patch("oss_sweep.skill_install.shutil.copyfile", side_effect=OSError("copy failed")), self.assertRaises(OSError):
            self.install()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [sentinel])

    def test_source_symlinks_are_refused_without_following_their_contents(self):
        external = self.base / "external-secret.txt"
        external.write_text("private")
        try:
            (self.source / "linked.txt").symlink_to(external)
        except OSError:
            self.skipTest("Creating symlinks is unavailable for this Windows account")
        with self.assertRaisesRegex(ValueError, "symlinks"):
            self.install()
        self.assertEqual(external.read_text(), "private")
        self.assertFalse(self.destination.parent.exists())

    def test_bad_pointer_is_actionable_and_explicit_paths_can_repair_the_invocation(self):
        result = self.install()
        pointer = self.destination / "skill.local.json"
        pointer.write_text('{"private":"never-print-this", broken', encoding="utf-8")
        completed = self.launch(result["launcher"], "--json", "demo")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("skill.local.json", completed.stderr)
        self.assertNotIn("never-print-this", completed.stderr)
        self.assertFalse((self.workspace / ".oss-sweep").exists())
        repaired = self.launch(result["launcher"], "--project-root", PROJECT, "--workspace", self.workspace,
                               "--json", "repos", "list")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(Path(json.loads(repaired.stdout)["registry"]).parent, self.workspace)
        self.assertIn("never-print-this", pointer.read_text())
        via_environment = self.launch(result["launcher"], "--workspace", self.workspace, "--json", "repos", "list",
                                      environment={"OSS_SWEEP_ROOT": str(PROJECT)})
        self.assertEqual(via_environment.returncode, 0, via_environment.stderr)

    def test_workspace_override_is_deliberate_and_does_not_change_saved_pointers(self):
        result = self.install()
        original = (self.destination / "skill.local.json").read_bytes()
        completed = self.launch(result["launcher"], "--workspace", self.unrelated, "--json", "demo")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(Path(json.loads(completed.stdout)["task"]).is_relative_to(self.unrelated))
        self.assertFalse((self.workspace / ".oss-sweep").exists())
        self.assertEqual((self.destination / "skill.local.json").read_bytes(), original)

    def test_canonical_launcher_can_locate_checkout_without_a_machine_pointer(self):
        completed = self.launch(LAUNCHER, "--workspace", self.workspace, "--json", "repos", "list")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(Path(json.loads(completed.stdout)["registry"]).parent, self.workspace)

    def test_launcher_and_cli_help_and_child_failure_codes_are_forwarded(self):
        result = self.install()
        launcher_help = self.launch(result["launcher"], "--help")
        self.assertEqual(launcher_help.returncode, 0)
        self.assertIn("Launcher flags", launcher_help.stdout)
        cli_help = self.launch(result["launcher"], "worker", "--help")
        self.assertEqual(cli_help.returncode, 0, cli_help.stderr)
        self.assertIn("--max-jobs", cli_help.stdout)
        failed = self.launch(result["launcher"], "definitely-no-such-command")
        self.assertEqual(failed.returncode, 2)
        self.assertIn("invalid choice", failed.stderr)

    def test_invalid_environment_root_is_not_silently_replaced_by_saved_root(self):
        result = self.install()
        completed = self.launch(result["launcher"], "--json", "demo", environment={"OSS_SWEEP_ROOT": "not-an-absolute-checkout"})
        self.assertEqual(completed.returncode, 2)
        self.assertIn("OSS_SWEEP_ROOT", completed.stderr)
        self.assertFalse((self.workspace / ".oss-sweep").exists())


if __name__ == "__main__":
    unittest.main()
