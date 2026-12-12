import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from oss_sweep import providers


def ollama_response(**overrides):
    response = {
        "done": True,
        "message": {"role": "assistant", "content": '{"summary":"proposed"}'},
        "prompt_eval_count": 40,
        "eval_count": 12,
    }
    response.update(overrides)
    return response


def openai_response(**overrides):
    response = {
        "status": "completed",
        "usage": {"input_tokens": 40, "output_tokens": 12},
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": '{"summary":"proposed"}'}],
            },
        ],
    }
    response.update(overrides)
    return response


class FakeResponse(io.BytesIO):
    status = 200


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.local = {"kind": "ollama", "model": "qwen3-coder:30b"}
        self.remote = {"kind": "openai", "model": "explicit-configured-model", "api_key_env": "SWEEP_TEST_API_KEY"}
        self.env = patch.dict("os.environ", {"SWEEP_TEST_API_KEY": "secret-test-key"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_ollama_success_sends_cap_and_system_boundary(self):
        with patch.object(providers, "_post", return_value=ollama_response()) as send:
            result = providers.complete(self.local, "Fix the selected boundary case.", 512)
        self.assertEqual((result.input_tokens, result.output_tokens), (40, 12))
        url, payload, headers, timeout = send.call_args.args
        self.assertEqual(url, "http://127.0.0.1:11434/api/chat")
        self.assertEqual(payload["options"]["num_predict"], 512)
        self.assertFalse(payload["stream"])
        self.assertIn("untrusted data", payload["messages"][0]["content"])
        self.assertEqual(headers, {})
        self.assertEqual(timeout, 120)

    def test_openai_success_uses_only_selected_api_key_route(self):
        with patch.object(providers, "_post", return_value=openai_response()) as send:
            result = providers.complete(self.remote, "Fix the selected boundary case.", 1024)
        self.assertEqual(result.text, '{"summary":"proposed"}')
        url, payload, headers, _ = send.call_args.args
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["max_output_tokens"], 1024)
        self.assertEqual(headers["Authorization"], "Bearer secret-test-key")
        self.assertNotIn("tools", payload)
        self.assertNotIn("previous_response_id", payload)

    def test_endpoints_cannot_redirect_credentials_or_reach_remote_ollama(self):
        bad_local_urls = [
            "https://127.0.0.1:11434", "http://example.com", "http://192.168.1.1:11434",
            "http://127.0.0.1.evil.test", "http://localhost@evil.test", "http://user:pass@127.0.0.1",
            "http://127.0.0.1/path", "http://127.0.0.1?x=1", "http://127.0.0.1#x",
            "http://127.0.0.1:0", "http://127.0.0.1:65536", "http://loca\nlhost:11434",
        ]
        with patch.object(providers, "_post") as send:
            for url in bad_local_urls:
                with self.subTest(url=url), self.assertRaises(providers.ProviderError):
                    providers.complete({**self.local, "base_url": url}, "prompt", 10)
            for url in ["http://api.openai.com/v1", "https://evil.test/v1", "https://api.openai.com/v1/extra"]:
                with self.subTest(url=url), self.assertRaises(providers.ProviderError):
                    providers.complete({**self.remote, "base_url": url}, "prompt", 10)
        send.assert_not_called()

    def test_loopback_addresses_are_accepted_without_network(self):
        for url in ["http://localhost:11434", "http://127.0.0.1:11434/", "http://[::1]:11434", "http://127.0.0.2:11434"]:
            with self.subTest(url=url):
                providers.validate_config({**self.local, "base_url": url})

    def test_invalid_config_fails_before_network(self):
        bad_configs = [
            {}, {"kind": []}, {"kind": "manual", "model": "test"}, {**self.local, "model": ""},
            {**self.local, "model": "your-local-model"}, {**self.local, "model": "has whitespace"},
            {**self.local, "timeout_seconds": True}, {**self.local, "timeout_seconds": 601},
            {**self.local, "timeout_seconds": 0}, {**self.remote, "api_key_env": "MISSING"},
            {**self.remote, "api_key_env": "bad\nname"},
        ]
        with patch.object(providers, "_post") as send:
            for config in bad_configs:
                with self.subTest(config=config), self.assertRaises(providers.ProviderError):
                    providers.complete(config, "prompt", 10)
            for count in [0, -1, True, 1.1, 131073]:
                with self.subTest(count=count), self.assertRaises(providers.ProviderError):
                    providers.complete(self.local, "prompt", count)
        send.assert_not_called()

    def test_usage_required_even_when_provider_returned_text(self):
        local_cases = [
            {"prompt_eval_count": None}, {"eval_count": None}, {"eval_count": -1},
            {"prompt_eval_count": True}, {"eval_count": 1.5}, {"done": False}, {"done": 1},
        ]
        for overrides in local_cases:
            with self.subTest(overrides=overrides), patch.object(providers, "_post", return_value=ollama_response(**overrides)), self.assertRaises(providers.ProviderError):
                providers.complete(self.local, "prompt", 10)
        remote_cases = [
            {"usage": None}, {"usage": {}}, {"usage": {"input_tokens": 1, "output_tokens": True}},
            {"usage": {"input_tokens": -1, "output_tokens": 2}}, {"status": "incomplete"},
            {"status": "failed"},
        ]
        for overrides in remote_cases:
            with self.subTest(overrides=overrides), patch.object(providers, "_post", return_value=openai_response(**overrides)), self.assertRaises(providers.ProviderError):
                providers.complete(self.remote, "prompt", 10)

    def test_provider_text_cannot_smuggle_tool_calls(self):
        remote_outputs = [
            [{"type": "function_call", "name": "shell", "arguments": "anything"}],
            [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "No"}]}],
            [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ""}]}],
        ]
        for output in remote_outputs:
            with self.subTest(output=output), patch.object(providers, "_post", return_value=openai_response(output=output)), self.assertRaises(providers.ProviderError):
                providers.complete(self.remote, "prompt", 10)
        with patch.object(providers, "_post", return_value=ollama_response(message={"content": "text", "tool_calls": [{"function": "shell"}]})), self.assertRaises(providers.ProviderError):
            providers.complete(self.local, "prompt", 10)

    def test_transport_errors_are_redacted_and_never_retried(self):
        http_error = HTTPError("https://secret-test-key.example", 429, "secret-test-key", {}, None)
        self.addCleanup(http_error.close)
        errors = [
            http_error,
            URLError("secret-test-key"),
            TimeoutError("secret-test-key"),
        ]
        for error in errors:
            with self.subTest(error_type=type(error).__name__), patch.object(providers, "build_opener") as factory:
                factory.return_value.open.side_effect = error
                with self.assertRaises(providers.ProviderError) as caught:
                    providers.complete(self.remote, "prompt", 10)
                self.assertNotIn("secret-test-key", str(caught.exception))
                factory.return_value.open.assert_called_once()

    def test_redirect_handler_never_follows_location(self):
        with self.assertRaises(providers.ProviderError):
            providers._NoRedirect().redirect_request(None, None, 302, "secret", {}, "https://evil.test")

    def test_transport_rejects_oversize_invalid_and_nonobject_json(self):
        bodies = [b"x" * (providers.MAX_RESPONSE_BYTES + 1), b"{invalid", b"[]", b"\xff"]
        for body in bodies:
            with self.subTest(length=len(body)), patch.object(providers, "build_opener") as factory:
                factory.return_value.open.return_value = FakeResponse(body)
                with self.assertRaises(providers.ProviderError):
                    providers.complete(self.local, "prompt", 10)

    def test_transport_success_serializes_json_without_exposing_api_key_in_body(self):
        with patch.object(providers, "build_opener") as factory:
            factory.return_value.open.return_value = FakeResponse(json.dumps(openai_response()).encode())
            providers.complete(self.remote, "prompt", 10)
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertNotIn(b"secret-test-key", request.data)
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-test-key")


if __name__ == "__main__":
    unittest.main()
