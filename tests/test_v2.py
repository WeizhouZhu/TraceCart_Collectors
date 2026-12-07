import json
import unittest
from unittest.mock import patch

from tracecart_common.v2 import V2TaskClient


class Response:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps({
            "taskInstanceId": "task-1", "url": "https://shop.example/c#opaque",
            "expiresAt": "2026-11-15T00:30:00Z",
            "task": {"text": "比较商品后提交选择，不下单。", "answerRequired": True},
        }).encode()


class V2TaskTests(unittest.TestCase):
    def test_dispatch_keeps_truth_out_of_model_prompt(self):
        seen = {}

        def opener(request, timeout):
            seen.update(json.loads(request.data))
            self.assertEqual(timeout, 30)
            return Response()

        with patch.dict("os.environ", {"TRACECART_V2_BATCH_ID": "pilot", "TRACECART_V2_PURPOSE": "qa"}, clear=True):
            issued = V2TaskClient("https://shop.example", "secret", opener=opener).issue(
                "ai.visual_gui", "compare", "model-a", "visual-v2-hash", "abc123"
            )
        self.assertNotIn("label", seen)
        self.assertEqual(seen["actorMetadata"]["modelVersion"], "unresolved-qa")
        self.assertEqual(seen["actorMetadata"]["ruleSetVersion"], "humanized-input-abc123")
        self.assertEqual(issued.case.prompt, "比较商品后提交选择，不下单。")
        self.assertNotIn("ai.visual_gui", issued.case.prompt)
        self.assertTrue(issued.case.environment["v2"])

    def test_candidate_requires_explicit_model_version(self):
        with patch.dict("os.environ", {"TRACECART_V2_PURPOSE": "candidate"}, clear=True):
            with self.assertRaisesRegex(ValueError, "LLM_MODEL_VERSION"):
                V2TaskClient("https://shop.example", "secret").issue(
                    "ai.visual_gui", "purchase", "model-a", "visual-v2-hash"
                )


if __name__ == "__main__":
    unittest.main()
