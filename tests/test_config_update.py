from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep.config import DEFAULT_CONFIG, load_config, update_config


class ConfigUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "worker.toml"
        self.path.write_text(DEFAULT_CONFIG, encoding="utf-8")

    def unchanged_on_error(self, changes):
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            update_config(self.path, changes)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_requested_values_change_without_touching_comments_or_other_tables(self):
        text = DEFAULT_CONFIG.replace('model = ""\n', 'model = ""  # keep this model comment\n')
        text += '\n[custom]\nmodel = "keep this"\nweekly_tokens = 77\n# model = "comment only"\n'
        self.path.write_text(text, encoding="utf-8")
        result = update_config(self.path, {"provider": {"kind": "ollama", "model": "local-code:7b"},
                                           "budget": {"weekly_tokens": 25000}})
        updated = self.path.read_text(encoding="utf-8")
        self.assertIn('model = "local-code:7b"  # keep this model comment', updated)
        self.assertIn('# To run inference: kind = "ollama", model = "<installed model name>".', updated)
        self.assertIn('model = "keep this"\nweekly_tokens = 77\n# model = "comment only"', updated)
        self.assertEqual(result["provider"]["model"], "local-code:7b")
        self.assertEqual(result["budget"]["weekly_tokens"], 25000)
        self.assertEqual(result["limits"], load_config(self.path)["limits"])
        self.assertEqual(result["limits"]["max_files"], 12)

    def test_missing_known_assignment_is_inserted_in_its_own_table(self):
        result = update_config(self.path, {"provider": {"api_key_env": "SWEEP_OPENAI_API_KEY"}})
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(result["provider"]["api_key_env"], "SWEEP_OPENAI_API_KEY")
        self.assertLess(text.index('api_key_env = "SWEEP_OPENAI_API_KEY"'), text.index("[rates]"))
        self.assertEqual(text.count('api_key_env = "SWEEP_OPENAI_API_KEY"'), 1)

    def test_string_escaping_and_hash_comments_preserve_actual_values(self):
        self.path.write_text(DEFAULT_CONFIG.replace('model = ""', 'model = "old#inside" # actual comment'), encoding="utf-8")
        value = 'a"quoted\\model#name'
        result = update_config(self.path, {"provider": {"model": value}})
        self.assertEqual(result["provider"]["model"], value)
        self.assertIn("# actual comment", self.path.read_text(encoding="utf-8"))
        self.assertNotIn("old#inside", self.path.read_text(encoding="utf-8"))

    def test_crlf_and_unknown_multiline_tables_are_preserved(self):
        text = DEFAULT_CONFIG + '\n[custom]\nnotes = """keep this\n[provider]\nmodel = "leave it"\nend"""\n'
        before = text.replace("\n", "\r\n").encode()
        self.path.write_bytes(before)
        result = update_config(self.path, {"provider": {"model": "new-local-model"}})
        self.assertEqual(result["custom"]["notes"], 'keep this\n[provider]\nmodel = "leave it"\nend')
        after = self.path.read_bytes()
        self.assertNotIn(b"\n", after.replace(b"\r\n", b""))
        self.assertIn(b'model = "leave it"', after)

    def test_multiline_or_dotted_assignments_in_requested_table_are_refused_unchanged(self):
        variants = [
            DEFAULT_CONFIG.replace('model = ""', 'model = """first\nsecond"""'),
            DEFAULT_CONFIG.replace('model = ""', 'model.name = "nested"'),
            DEFAULT_CONFIG.replace('model = ""', 'models = [\n  "one",\n]\nmodel = ""'),
        ]
        for text in variants:
            with self.subTest(text_length=len(text)):
                self.path.write_text(text, encoding="utf-8")
                self.unchanged_on_error({"provider": {"model": "new-model"}})

    def test_implicit_or_quoted_table_and_repeated_tables_are_not_rewritten(self):
        variants = [
            DEFAULT_CONFIG.replace("[provider]", '["provider"]'),
            DEFAULT_CONFIG + '\n[provider]\nother = "duplicate"\n',
            DEFAULT_CONFIG.replace("[provider]", "[provider.nested]"),
        ]
        for text in variants:
            with self.subTest(text_length=len(text)):
                self.path.write_text(text, encoding="utf-8")
                self.unchanged_on_error({"provider": {"model": "new-model"}})

    def test_invalid_changes_never_modify_or_create_files(self):
        for changes in [
            {}, {"custom": {"model": "other"}}, {"provider": {"api_key": "secret-never-store"}},
            {"provider": {"api_key_env": "sk-secret-never-store"}}, {"provider": {"model": "line\nbreak"}},
            {"budget": {"weekly_tokens": True}}, {"budget": {"weekly_tokens": "100"}},
            {"budget": {"weekly_tokens": -1}}, {"limits": {"max_files": 0}},
            {"limits": {"max_files": 101}}, {"provider": {}},
        ]:
            with self.subTest(fields=list(changes)):
                self.unchanged_on_error(changes)

    def test_failed_atomic_replace_keeps_original_and_removes_temporary_file(self):
        before = self.path.read_bytes()
        with patch("oss_sweep.config.os.replace", side_effect=OSError("cannot replace")), self.assertRaises(OSError):
            update_config(self.path, {"budget": {"weekly_tokens": 20000}})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_insert_at_eof_without_newline_remains_valid(self):
        self.path.write_bytes(DEFAULT_CONFIG.rstrip().encode())
        result = update_config(self.path, {"limits": {"max_files": 8}, "provider": {"api_key_env": "ANOTHER_API_KEY"}})
        self.assertEqual(result["limits"]["max_files"], 8)
        self.assertEqual(result["provider"]["api_key_env"], "ANOTHER_API_KEY")


if __name__ == "__main__":
    unittest.main()
