from __future__ import annotations

import unittest
from unittest.mock import patch, MagicMock
from bot.models import ModelEndpoint, ModelFallbackRotator, DEFAULT_FREE_ENDPOINTS


class TestModelFallbackRotator(unittest.TestCase):
    def test_default_endpoints(self):
        rotator = ModelFallbackRotator()
        self.assertTrue(len(rotator.endpoints) > 0)

    @patch("requests.post")
    def test_successful_query(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"generated_text": "Hello from Llama!"}]
        mock_post.return_value = mock_resp

        rotator = ModelFallbackRotator(endpoints=[
            ModelEndpoint(provider="huggingface", model_name="test-model", base_url="https://api.test/v1", format_type="huggingface")
        ])
        text, provider, model = rotator.query("Say hello")
        self.assertEqual(text, "Hello from Llama!")
        self.assertEqual(provider, "huggingface")
        self.assertEqual(model, "test-model")

    @patch("requests.post")
    def test_rate_limit_fallback_rotation(self, mock_post):
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.text = "Rate limit exceeded"

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {"choices": [{"message": {"content": "Fallback success!"}}]}

        mock_post.side_effect = [resp_429, resp_200]

        endpoints = [
            ModelEndpoint(provider="prov1", model_name="model1", base_url="https://api.test/1", format_type="openai"),
            ModelEndpoint(provider="prov2", model_name="model2", base_url="https://api.test/2", format_type="openai"),
        ]
        rotator = ModelFallbackRotator(endpoints=endpoints)
        text, provider, model = rotator.query("Test prompt")
        self.assertEqual(text, "Fallback success!")
        self.assertEqual(provider, "prov2")
        self.assertEqual(model, "model2")
        self.assertGreater(endpoints[0].cooldown_until, 0)


if __name__ == "__main__":
    unittest.main()
