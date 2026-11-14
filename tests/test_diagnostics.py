import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from oss_sweep.config import DEFAULT_CONFIG
from oss_sweep import diagnostics


class FakeResponse(io.BytesIO):
    status = 200


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "worker.toml"
        self.state = self.root / "state" / "nested"
        self.env = patch.dict("os.environ", {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def configure(self, kind="manual", model="qwen3-coder:30b", **replacements):
        text = DEFAULT_CONFIG
        if kind != "manual":
            text = text.replace('kind = "manual"', f'kind = "{kind}"')
            text = text.replace('model = ""', f'model = "{model}"')
        if kind == "openai":
            text = text.replace('base_url = "http://127.0.0.1:11434"', 'base_url = "https://api.openai.com/v1"')
            text = text.replace('input_per_million = "0"', 'input_per_million = "1.00"')
            text = text.replace('output_per_million = "0"', 'output_per_million = "2.00"')
        for old, new in replacements.items():
            text = text.replace(old, new)
        self.config.write_text(text, encoding="utf-8")

    def test_missing_configuration_has_one_clear_init_step_without_writes(self):
        result = diagnostics.diagnose(self.config, self.state)
        self.assertEqual(result["status"], "setup_needed")
        self.assertFalse(result["ready_for_inference"])
        self.assertEqual(len(result["checks"]), 1)
        self.assertEqual(result["checks"][0]["next_step"], "Run: python -m oss_sweep init")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_manual_mode_explains_external_workflow_and_does_not_create_state(self):
        self.configure()
        with patch.object(diagnostics, "build_opener") as network:
            result = diagnostics.diagnose(self.config, self.state)
        self.assertEqual(result["provider"], "manual")
        self.assertFalse(result["ready_for_inference"])
        self.assertIn("export-task", json.dumps(result))
        self.assertIn("--provider ollama --model NAME", json.dumps(result))
        self.assertIn("oss_sweep configure", json.dumps(result))
        self.assertNotIn("oss_sweep init", json.dumps(result))
        self.assertFalse(self.state.parent.exists())
        network.assert_not_called()

    def test_installed_ollama_model_uses_one_bounded_get_without_credentials(self):
        self.configure("ollama")
        with patch.object(diagnostics, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps({"models": [{"name": "qwen3-coder:30b"}]}).encode())
            result = diagnostics.diagnose(self.config, self.state)
        self.assertTrue(result["ready_for_inference"])
        self.assertEqual(result["status"], "ready")
        factory.return_value.open.assert_called_once()
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/tags")
        self.assertIsNone(request.data)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(factory.return_value.open.call_args.kwargs["timeout"], 3)
        self.assertFalse(self.state.parent.exists())

    def test_default_latest_tag_alias_is_usable(self):
        self.configure("ollama", model="qwen3-coder")
        with patch.object(diagnostics, "_ollama_models", return_value={"qwen3-coder:latest"}):
            self.assertTrue(diagnostics.diagnose(self.config, self.state)["ready_for_inference"])

    def test_missing_model_suggests_pull_without_executing_it(self):
        self.configure("ollama")
        with patch.object(diagnostics, "_ollama_models", return_value={"other-model:latest"}):
            result = diagnostics.diagnose(self.config, self.state)
        self.assertFalse(result["ready_for_inference"])
        model_check = next(item for item in result["checks"] if item["name"] == "ollama_model")
        self.assertIn("ollama pull qwen3-coder:30b", model_check["next_step"])
        self.assertIn("configure --model NAME", model_check["next_step"])

    def test_invalid_ollama_endpoint_cannot_trigger_metadata_request(self):
        self.configure("ollama", **{'base_url = "http://127.0.0.1:11434"': 'base_url = "http://remote.example"'})
        with patch.object(diagnostics, "build_opener") as factory:
            result = diagnostics.diagnose(self.config, self.state)
        self.assertFalse(result["ready_for_inference"])
        factory.assert_not_called()

    def test_offline_option_skips_metadata_requests_and_discloses_uncertainty(self):
        self.configure("ollama")
        with patch.object(diagnostics, "build_opener") as factory:
            result = diagnostics.diagnose(self.config, self.state, check_ollama=False)
        factory.assert_not_called()
        self.assertIn("availability are unverified", json.dumps(result))

    def test_ollama_network_failures_and_error_bodies_are_redacted(self):
        self.configure("ollama")
        for error in [URLError("secret-private-detail"), HTTPError("http://secret-private-detail", 500, "secret-private-detail", {}, None)]:
            with self.subTest(error_type=type(error).__name__), patch.object(diagnostics, "build_opener") as factory:
                factory.return_value.open.side_effect = error
                result = diagnostics.diagnose(self.config, self.state)
                self.assertFalse(result["ready_for_inference"])
                self.assertNotIn("secret-private-detail", json.dumps(result))
                self.assertIn("Install or start Ollama", json.dumps(result))

    def test_ollama_inventory_rejects_redirects_malformed_and_oversized_metadata(self):
        self.configure("ollama")
        bodies = [b"{}", b"[]", b"{bad", b'{"models":[null]}', b"x" * (1024 * 1024 + 1)]
        for body in bodies:
            with self.subTest(length=len(body)), patch.object(diagnostics, "build_opener") as factory:
                factory.return_value.open.return_value = FakeResponse(body)
                self.assertFalse(diagnostics.diagnose(self.config, self.state)["ready_for_inference"])
        with self.assertRaises(diagnostics._MetadataError):
            diagnostics._NoRedirect().redirect_request(None, None, 302, "private", {}, "https://other.example")

    def test_openai_checks_credentials_and_prices_without_any_request(self):
        self.configure("openai", model="explicit-model")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "secret-test-api-key"}), patch.object(diagnostics, "build_opener") as factory:
            result = diagnostics.diagnose(self.config, self.state)
        self.assertTrue(result["ready_for_inference"])
        self.assertNotIn("secret-test-api-key", json.dumps(result))
        self.assertIn("have not been verified", json.dumps(result))
        factory.assert_not_called()

    def test_missing_api_credentials_and_zero_or_nonfinite_prices_are_actionable(self):
        self.configure("openai", model="explicit-model")
        self.assertFalse(diagnostics.diagnose(self.config, self.state)["ready_for_inference"])
        for value in ["0", "NaN", "Infinity", "-1"]:
            self.configure("openai", model="explicit-model", **{'input_per_million = "1.00"': f'input_per_million = "{value}"'})
            with self.subTest(value=value), patch.dict("os.environ", {"OPENAI_API_KEY": "secret-test-api-key"}):
                result = diagnostics.diagnose(self.config, self.state)
                self.assertFalse(result["ready_for_inference"])
                self.assertIn("positive finite", json.dumps(result))
                self.assertIn("configure --input-rate PRICE --output-rate PRICE", json.dumps(result))

    def test_invalid_budget_and_state_paths_do_not_create_a_ledger(self):
        self.configure("ollama", **{'weekly_tokens = 100000': 'weekly_tokens = true'})
        with patch.object(diagnostics, "_ollama_models", return_value={"qwen3-coder:30b"}):
            result = diagnostics.diagnose(self.config, self.state)
        self.assertFalse(result["ready_for_inference"])
        self.assertIn("invalid or excessive", json.dumps(result))
        self.assertFalse(self.state.parent.exists())
        self.configure("ollama")
        bad_parent = self.root / "a-file"
        bad_parent.write_text("file")
        with patch.object(diagnostics, "_ollama_models", return_value={"qwen3-coder:30b"}):
            result = diagnostics.diagnose(self.config, bad_parent / "state")
        self.assertFalse(result["ready_for_inference"])
        self.assertIn("does not appear writable", json.dumps(result))

    def test_zero_job_allowance_explains_why_worker_will_not_run(self):
        self.configure("ollama", **{'weekly_jobs = 10': 'weekly_jobs = 0'})
        with patch.object(diagnostics, "_ollama_models", return_value={"qwen3-coder:30b"}):
            result = diagnostics.diagnose(self.config, self.state)
        self.assertFalse(result["ready_for_inference"])
        self.assertIn("zero token or job allowance", json.dumps(result))

    def test_config_parse_failure_never_echoes_values_or_toml_lines(self):
        self.config.write_text('secret="do-not-print-me"\n[invalid', encoding="utf-8")
        result = diagnostics.diagnose(self.config, self.state)
        self.assertEqual(result["status"], "setup_needed")
        self.assertNotIn("do-not-print-me", json.dumps(result))
        self.assertEqual(len(result["checks"]), 1)


if __name__ == "__main__":
    unittest.main()
