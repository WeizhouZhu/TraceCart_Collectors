"""五任务、硬时限和可信前后置协议；使用本地stub，不发网关请求。"""
import base64
import hashlib
import json
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tracecart_common.collection_lifecycle import CollectionLifecycleClient, finalize_browser_collection
from tracecart_common.config import GatewayConfig, RunnerConfig
from tracecart_common.gateway import GatewayClient
from tracecart_common.managed_runtime import AgentProfile, EngineResult, run_managed
from tracecart_common.recording import RunRecorder
from tracecart_common.v2 import SCENARIOS, V2TaskClient, v2_scenario


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.body).encode()


class TrustedLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_reasoning_effort_is_explicit_and_versioned(self):
        from tracecart_common.v2 import runner_version
        normal = GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash", thinking_mode="enabled")
        low = GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash", thinking_mode="enabled", reasoning_effort="low", max_output_tokens=4096)
        self.assertEqual(low.public_settings["reasoning_effort"], "low")
        self.assertNotEqual(runner_version("ai.browser_semantic", gateway_settings=normal.public_settings), runner_version("ai.browser_semantic", gateway_settings=low.public_settings))

    def test_thinking_payload_defaults_and_explicit_mode_are_versioned(self):
        from tracecart_common.v2 import runner_version
        seen = []
        def opener(request, timeout):
            seen.append(json.loads(request.data))
            return Response({"choices": [{"message": {"content": '{"action":"wait","seconds":1}'}, "finish_reason": "stop"}]})
        configs = [GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash"),
                   GatewayConfig("key", "https://gateway.test", "other-model"),
                   GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash", thinking_mode="enabled")]
        for config in configs:
            GatewayClient(config, opener=opener)._complete_json_sync("system", "user", None, 2048)
        self.assertEqual(seen[0]["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", seen[1])
        self.assertEqual(seen[2]["thinking"], {"type": "enabled"})
        self.assertEqual(seen[0]["max_tokens"], 2048)
        self.assertNotEqual(runner_version("ai.browser_semantic", gateway_settings=configs[0].public_settings),
                            runner_version("ai.browser_semantic", gateway_settings=configs[2].public_settings))

    def test_empty_content_length_retries_are_finite_and_logged(self):
        calls = []
        def opener(request, timeout):
            calls.append(json.loads(request.data))
            return Response({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})
        with tempfile.TemporaryDirectory() as tmp:
            recorder = RunRecorder(Path(tmp), "stub", "deepseek/deepseek-flash")
            client = GatewayClient(GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash"),
                                   opener=opener, sleep=lambda _: None, recorder=recorder)
            with self.assertRaisesRegex(RuntimeError, "no JSON content"):
                client._complete_json_sync("system", "user", None, 2048)
            records = recorder.export_context()["context"]
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum(row["kind"] == "gateway_retry" for row in records), 2)
        self.assertEqual(records[0]["parameters"]["thinking"], {"type": "disabled"})

    def test_empty_content_length_can_recover_to_action(self):
        responses = iter([{"choices": [{"message": {"content": None}, "finish_reason": "length"}]},
                          {"choices": [{"message": {"content": '{"action":"wait","seconds":1}'}, "finish_reason": "stop"}]}])
        client = GatewayClient(GatewayConfig("key", "https://gateway.test", "deepseek/deepseek-flash"),
                               opener=lambda *_args, **_kwargs: Response(next(responses)), sleep=lambda _: None)
        self.assertEqual(client._complete_json_sync("system", "user", None, 2048)["action"], "wait")

    def test_whitespace_stop_is_retried_with_archived_protocol_feedback(self):
        calls=[]
        responses=iter([{"choices":[{"message":{"content":"  \n  "},"finish_reason":"stop"}]},
                        {"choices":[{"message":{"content":'{"action":"wait","seconds":1}'},"finish_reason":"stop"}]}])
        def opener(request, timeout):
            calls.append(json.loads(request.data))
            return Response(next(responses))
        client=GatewayClient(GatewayConfig("key","https://gateway.test","deepseek/deepseek-flash"),opener=opener,sleep=lambda _:None)
        self.assertEqual(client._complete_json_sync("system","current page",None,4096)["action"],"wait")
        self.assertEqual(len(calls),2)
        self.assertIn("仅为空白",calls[1]["messages"][1]["content"])

    def test_planner_json_mode_always_receives_explicit_json_instruction(self):
        def opener(request,timeout):
            body=json.loads(request.data)
            self.assertIn("json",body["messages"][0]["content"].lower())
            return Response({"choices":[{"message":{"content":'{"action":"plan","steps":["选择商品"]}'},"finish_reason":"stop"}]})
        client=GatewayClient(GatewayConfig("key","https://gateway.test","model"),opener=opener)
        self.assertEqual(client._complete_json_sync("购物规划者","当前页面",None,2048)["steps"],["选择商品"])

    def test_attack_timeout_cannot_exceed_300_seconds(self):
        with patch.dict("os.environ", {"TRACECART_BASE_URL": "https://shop.test", "TRACECART_AGENT_API_KEY": "key",
                                       "LLM_MODEL": "model", "AGENT_TIMEOUT_SECONDS": "301"}):
            with self.assertRaisesRegex(RuntimeError, "between 30 and 300"):
                RunnerConfig.from_env("LLM_MODEL")

    def test_five_scenarios_and_legacy_alias_and_custom_target(self):
        self.assertTrue({"compare", "purchase", "coupon", "recovery_network", "recovery_stock", "recovery"} <= SCENARIOS)
        requests = []
        def opener(request, timeout):
            requests.append(json.loads(request.data))
            return Response({"taskInstanceId": "task-1", "url": "https://shop.test/c#ticket", "expiresAt": "later",
                             "task": {"text": "在家居分类中比较三件不同商品，每件至少五秒，不购买。"}})
        with patch.dict("os.environ", {"TRACECART_V2_PURPOSE": "qa", "TRACECART_V2_BATCH_ID": "stub", "TRACECART_V2_RECOVERY_FAULT": ""}, clear=True):
            issued = V2TaskClient("https://shop.test", "key", opener=opener).issue(
                "ai.browser_semantic", "purchase", "model", "runner", target_product_id="product-x", target_quantity=2)
        self.assertEqual(requests[0]["targetQuantity"], 2)
        self.assertEqual(requests[0]["targetProductId"], "product-x")
        self.assertIn("家居分类", issued.case.prompt)

    def test_context_parts_reconstruct_exact_utf8_and_contain_images(self):
        parts = []
        def opener(request, timeout):
            payload = json.loads(request.data)
            parts.append(payload)
            return Response({"committed": True, "archived": payload["partIndex"] == payload["partCount"] - 1})
        context = {"runId": "run-1", "messages": "商品😀" * 150_000,
                   "artifacts": [{"path": "image.png", "base64": base64.b64encode(b"png").decode()}]}
        response = CollectionLifecycleClient("https://control.test", "trusted-secret", opener=opener).archive("task-1", context)
        raw = "".join(part["content"] for part in parts).encode()
        self.assertEqual(json.loads(raw), context)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), parts[0]["sha256"])
        self.assertTrue(response["archived"])
        self.assertTrue(all(len(part["content"].encode("utf-16-le")) // 2 <= 256_000 for part in parts))
        self.assertNotIn("trusted-secret", raw.decode())

    def test_all_supplementary_unicode_parts_always_advance(self):
        pieces=[]
        def opener(request,timeout):
            payload=json.loads(request.data);pieces.append(payload["content"])
            return Response({"committed":True,"archived":payload["partIndex"]==payload["partCount"]-1})
        context={"runId":"unicode","messages":"😀"*300000}
        CollectionLifecycleClient("https://control.test","key",opener=opener).archive("task",context)
        self.assertTrue(all(piece and len(piece.encode("utf-16-le"))//2<=256000 for piece in pieces))
        self.assertEqual(json.loads("".join(pieces)),context)

    async def test_gateway_archives_public_context_and_images_but_no_credentials_or_private_reasoning(self):
        def opener(request, timeout):
            self.assertIn(b"image_url", request.data)
            return Response({"model": "model", "usage": {"completion_tokens": 3}, "choices": [{"finish_reason": "stop", "message": {
                "content": '{"action":"wait","seconds":1}', "reasoning_content": "private hidden thought"}}]})
        with tempfile.TemporaryDirectory() as tmp:
            recorder = RunRecorder(Path(tmp), "stub", "model")
            recorder.protect("gateway-key", "trusted-key")
            gateway = GatewayClient(GatewayConfig("gateway-key", "https://gateway.test", "model"), opener=opener, recorder=recorder)
            await gateway.complete_json(system="公开系统指令", user="公开任务", image_png=b"png", role="reviewer")
            recorder.context("tool_result", note="echo gateway-key", authorization="trusted-key", cookie="session-secret")
            archive = recorder.export_context()
            text = json.dumps(archive, ensure_ascii=False)
            self.assertNotIn("gateway-key", text)
            self.assertNotIn("trusted-key", text)
            self.assertNotIn("session-secret", text)
            self.assertNotIn("private hidden thought", text)
            self.assertIn("公开系统指令", text)
            self.assertEqual(archive["context"][0]["role"], "reviewer")
            self.assertEqual(archive["context"][1]["usage"]["completion_tokens"], 3)
            self.assertEqual(base64.b64decode(archive["artifacts"][0]["base64"]), b"png")

    async def test_expired_gateway_never_opens_a_request(self):
        opener = Mock()
        gateway = GatewayClient(GatewayConfig("key", "https://gateway.test", "model"), opener=opener)
        gateway.deadline = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            await gateway.complete_json(system="task", user="page")
        opener.assert_not_called()

    async def test_unacknowledged_finalizer_cannot_complete(self):
        worker = SimpleNamespace(url="chrome-extension://trusted/background.js", evaluate=AsyncMock(side_effect=[
            {"ready": True}, {"ready": True, "tabs": [{"tabId": 4, "url": "https://shop.test/"}]},
            {"confirmed": False, "documents": []},
        ]))
        page = SimpleNamespace(url="https://shop.test/", context=SimpleNamespace(service_workers=[worker]), evaluate=AsyncMock())
        with self.assertRaises(RuntimeError):
            await finalize_browser_collection(page)
        page.evaluate.assert_not_called()

    async def test_managed_successful_phases_end_before_archive_and_final_verify(self):
        await self._verify_managed_archive("passed", 0)

    async def test_managed_incomplete_task_is_archived_and_remains_unsuccessful(self):
        await self._verify_managed_archive("incomplete", 1)

    async def _verify_managed_archive(self, status, expected_exit_code):
        order = []
        page = SimpleNamespace(url="https://shop.test/", screenshot=AsyncMock(return_value=b"png"))
        config = RunnerConfig("https://shop.test", "trusted-key", "model")
        issued = SimpleNamespace(task_id="task-1", url="https://shop.test/c#ticket", case=SimpleNamespace(
            case_id="task-1", task_type="compare", scenario_id="compare", experiment_id="stub", replicate=1))
        client = Mock()
        client.start.side_effect = lambda *_: order.append("start") or {"committed": True}
        client.end.side_effect = lambda *_: order.append("end") or {"committed": True}
        client.archive.side_effect = lambda *_: order.append("archive") or {"committed": True, "archived": True}
        gateway = SimpleNamespace(settle=AsyncMock())

        @asynccontextmanager
        async def browser(*args, before_homepage):
            order.append("claim")
            await before_homepage()
            yield SimpleNamespace(page=page, browser_name="stub", browser_version="1")
            order.append("close")

        async def engine(*args):
            order.append("attack")
            self.assertLessEqual(gateway.deadline - time.monotonic(), 290)
            return EngineResult("succeeded", "model_claim", 1, 0)

        async def flush(*args):
            order.append("flush")
            return [{"documentId": "doc", "finalSequence": 1, "eventCount": 2}]

        def verify(*args, **kwargs):
            order.append("verify")
            return {"status": status, "qualityPassed": order.count("verify") == 2}

        with tempfile.TemporaryDirectory() as tmp, \
                patch("tracecart_common.managed_runtime.RunnerConfig.from_env", return_value=config), \
                patch("tracecart_common.managed_runtime.GatewayConfig.from_env", return_value=GatewayConfig("gateway-key", "https://gateway.test", "model")), \
                patch("tracecart_common.managed_runtime.GatewayClient", return_value=gateway), \
                patch("tracecart_common.managed_runtime.CollectionLifecycleClient", return_value=client), \
                patch("tracecart_common.managed_runtime.V2TaskClient") as task_client, \
                patch("tracecart_common.managed_runtime.fresh_browser", new=browser), \
                patch("tracecart_common.managed_runtime.finalize_browser_collection", new=flush), \
                patch("tracecart_common.managed_runtime._verify_task", side_effect=verify), \
                patch.dict("os.environ", {"TRACECART_V2_SCENARIO": "compare"}):
            task_client.return_value.issue.return_value = issued
            result = await run_managed(AgentProfile("ai.browser_semantic", "browser_semantic_agent", "visible_dom", "native_dom_locator", "single_agent"), Path(tmp), engine)
        self.assertEqual(result, expected_exit_code)
        self.assertEqual(order, ["claim", "start", "attack", "flush", "end", "close", "verify", "archive", "verify"])

