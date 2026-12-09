import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from tracecart_common.browser_actions import validate_action
from tracecart_common.cases import CaseSpec
from tracecart_common.config import RunnerConfig
from tracecart_common.gateway import GatewayClient
from tracecart_common.recording import RunRecorder, safe_url, sanitize
from tracecart_common.prompts import stage_guidance


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.body).encode()


class CommonTests(unittest.TestCase):
    def test_config_requires_https_origin(self):
        env = {
            "TRACECART_BASE_URL": "http://example.test/path",
            "TRACECART_AGENT_API_KEY": "secret",
            "MODEL": "model",
        }
        with patch.dict(os.environ, env, clear=True), self.assertRaises(RuntimeError):
            RunnerConfig.from_env("MODEL")

    def test_sanitization_removes_fragments_and_secret_fields(self):
        self.assertEqual(safe_url("https://shop.test/c#secret"), "https://shop.test/c")
        value = sanitize({"url": "https://shop.test/c#secret", "apiKey": "abc", "cookie": "xyz"})
        self.assertEqual(value, {"url": "https://shop.test/c", "apiKey": "[REDACTED]", "cookie": "[REDACTED]"})

    def test_recorder_does_not_write_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = RunRecorder(Path(tmp), "test", "model")
            recorder.event("x", url="https://shop.test/c#token", authorization="Bearer secret")
            recorder.finish(final_page="https://shop.test/#token")
            text = "".join(path.read_text(encoding="utf-8") for path in recorder.directory.glob("*.json*"))
            self.assertNotIn("token", text)
            self.assertNotIn("Bearer secret", text)

    def test_visual_action_coordinates_are_bounded(self):
        action = validate_action({"action": "click", "x": 10, "y": 20}, 100, 100)
        self.assertEqual(action.values, {"x": 10, "y": 20})
        with self.assertRaises(ValueError):
            validate_action({"action": "click", "x": 100, "y": 20}, 100, 100)

    def test_visual_agent_rejects_retired_semantic_action(self):
        with self.assertRaises(ValueError):
            validate_action({"action": "click_text", "text": "购物车"}, 100, 100)

    def test_select_element_is_validated(self):
        action = validate_action(
            {"action": "select_element", "index": 7, "label": "广东省"},
            100, 100,
        )
        self.assertEqual(action.values, {"index": 7, "label": "广东省"})

    def test_checkout_stage_tells_agent_to_fill_every_required_field(self):
        case = CaseSpec(
            "c", "e", 1, "ai.visual_gui", "visual_gui_agent",
            "purchase", "s", "p", (), (), {},
        )
        hint = stage_guidance(case, "https://shop.test/checkout", "填写收货地址", [])
        self.assertIn("fill_element", hint)
        self.assertIn("占位灰色文字不算已填", hint)

    def test_gateway_recovers_action_json_from_reasoning_wrapper(self):
        wrapped = '<thinking>inspect page</thinking>\n<action>{"action":"wait","seconds":1}</action>'
        self.assertEqual(GatewayClient._parse_json(wrapped), {"action": "wait", "seconds": 1})
        self.assertEqual(
            GatewayClient._parse_json('{"type":"wait","seconds":1}'),
            {"type": "wait", "action": "wait", "seconds": 1},
        )

    def test_gateway_recovers_observed_malformed_element_indices(self):
        for raw in ('{"action":"click_element","index":19"}',
                    '{"action":"click_element","index":E19,"memory":"已核对商品"}'):
            with self.subTest(raw=raw):
                action = validate_action(GatewayClient._parse_json(raw), 100, 100)
                self.assertEqual(action.values, {"index": 19})

    def test_element_index_does_not_default_to_another_control(self):
        for invalid in (None, 0, 91, 1.5, True, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_action({"action": "click_element", "index": invalid}, 100, 100)
if __name__ == "__main__":
    unittest.main()

