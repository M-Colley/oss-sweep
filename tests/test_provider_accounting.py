import unittest
from unittest.mock import patch

from oss_sweep import providers


class ProviderAccountingTests(unittest.TestCase):
    def setUp(self):
        self.openai = {"kind": "openai", "model": "test-model"}
        self.ollama = {"kind": "ollama", "model": "test-model"}
        env = patch.dict("os.environ", {"OPENAI_API_KEY": "test-secret"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def call_error(self, config, response):
        with patch.object(providers, "_post", return_value=response), self.assertRaises(providers.ProviderError) as caught:
            providers.complete(config, "maintenance task", 100)
        return caught.exception

    def test_incomplete_openai_response_keeps_actual_usage(self):
        error = self.call_error(self.openai, {
            "status": "incomplete", "usage": {"input_tokens": 400, "output_tokens": 100}, "output": [],
        })
        self.assertEqual((error.input_tokens, error.output_tokens), (400, 100))

    def test_openai_refusal_and_malformed_content_keep_valid_accounting(self):
        for content in ([{"type": "refusal", "refusal": "No"}], None, []):
            with self.subTest(content=content):
                error = self.call_error(self.openai, {
                    "status": "completed", "usage": {"input_tokens": 15, "output_tokens": 2},
                    "output": [{"type": "message", "role": "assistant", "content": content}],
                })
                self.assertEqual((error.input_tokens, error.output_tokens), (15, 2))

    def test_ollama_unsupported_or_incomplete_output_keeps_usage(self):
        for message, done in (({"tool_calls": [{}]}, True), ({"content": ""}, True), ({}, False)):
            with self.subTest(message=message, done=done):
                error = self.call_error(self.ollama, {
                    "done": done, "message": message, "prompt_eval_count": 21, "eval_count": 0,
                })
                self.assertEqual((error.input_tokens, error.output_tokens), (21, 0))

    def test_partial_and_invalid_usage_never_becomes_authoritative(self):
        cases = [None, {}, {"input_tokens": 3}, {"input_tokens": 3, "output_tokens": True},
                 {"input_tokens": -1, "output_tokens": 3}, {"input_tokens": 1.5, "output_tokens": 3},
                 {"input_tokens": "3", "output_tokens": 3}]
        for usage in cases:
            with self.subTest(usage=usage):
                error = self.call_error(self.openai, {"status": "incomplete", "usage": usage})
                self.assertIsNone(error.input_tokens)
                self.assertIsNone(error.output_tokens)
        error = self.call_error(self.ollama, {"done": False, "prompt_eval_count": 1})
        self.assertIsNone(error.input_tokens)
        self.assertIsNone(error.output_tokens)

    def test_transport_failure_has_no_usage_and_remains_sanitized(self):
        with patch.object(providers, "_post", side_effect=providers.ProviderError("Provider connection failed.")):
            with self.assertRaises(providers.ProviderError) as caught:
                providers.complete(self.openai, "maintenance task", 100)
        self.assertIsNone(caught.exception.input_tokens)
        self.assertIsNone(caught.exception.output_tokens)
        self.assertNotIn("test-secret", str(caught.exception))

    def test_error_constructor_exposes_both_counts_or_neither(self):
        for inputs, outputs in ((1, None), (None, 2), (True, 1), (-1, 2), (1, "2")):
            error = providers.ProviderError("message", inputs, outputs)
            self.assertEqual((error.input_tokens, error.output_tokens), (None, None))
        error = providers.ProviderError("message", 0, 0)
        self.assertEqual((error.input_tokens, error.output_tokens), (0, 0))


if __name__ == "__main__":
    unittest.main()
