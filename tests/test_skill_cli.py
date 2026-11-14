"""Exercise skill installation through the public CLI without model access."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import cli, providers


class SkillCLITests(unittest.TestCase):
    def test_personal_install_is_discoverable_and_keeps_one_shared_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            def invoke(*arguments):
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    code = cli.main(["--json", "--config", str(root / "uninitialized.toml"), *map(str, arguments)])
                return code, json.loads(output.getvalue() or error.getvalue())
            with patch.object(Path, "home", return_value=root / "home"), patch.object(providers, "complete") as model:
                code, result = invoke("skill", "install", "--workspace", workspace)
                self.assertEqual(code, 0, result)
                target = root / "home" / ".agents" / "skills" / "oss-sweep"
                self.assertEqual(Path(result["destination"]), target)
                self.assertTrue((target / "SKILL.md").is_file())
                pointer = json.loads((target / "skill.local.json").read_text())
                self.assertEqual(Path(pointer["workspace"]), workspace)
                installed = (target / "SKILL.md").read_bytes()
                code, shown = invoke("skill", "show")
                self.assertEqual(code, 0)
                self.assertTrue(shown["installed"])
                self.assertNotIn("next_command", shown)
                self.assertEqual(shown["invocation"], "$oss-sweep")
                code, repeated = invoke("skill", "install", "--workspace", workspace)
                self.assertEqual(code, 2)
                self.assertIn("already exists", repeated["error"])
                self.assertEqual((target / "SKILL.md").read_bytes(), installed)
                code, claude = invoke("skill", "show", "--agent", "claude")
                self.assertEqual(code, 0)
                self.assertIn("--agent claude", claude["next_command"])
                self.assertFalse(Path(claude["destination"]).exists())
                model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
