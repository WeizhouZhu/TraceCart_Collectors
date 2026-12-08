"""Stub 网关验证真实角色调用链、感知边界与动作模式，不触发模型请求。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tracecart_common.agent_registry import AGENTS
from tracecart_common.heterogeneous_engine import run_heterogeneous_loop, _plan_steps
from tracecart_common.observations import InteractiveElement, PageObservation, observe_page
from tracecart_common.prompts import task_prompt
from tracecart_common.v2 import runner_version
from tracecart_common.visual_engine import run_visual_loop


class AgentTopologyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 此套件验证感知/角色协议，业务完成自检由test_goal_progress单独验证。
        for module in ["visual_engine", "heterogeneous_engine"]:
            guard = patch(f"tracecart_common.{module}.CompareProgress")
            instance = guard.start().return_value
            instance.rejection.return_value = None
            instance.describe.return_value = "自己的页面记录"
            self.addCleanup(guard.stop)
        driver = patch("tracecart_common.heterogeneous_engine.create_async_humanized_input", new=AsyncMock())
        self.human = driver.start().return_value
        self.addCleanup(driver.stop)
        self.case = SimpleNamespace(task_type="compare", prompt="比较三件电脑商品")
        self.config = SimpleNamespace(max_steps=4, viewport_width=1440, viewport_height=900,
                                      humanization_profile=Mock(), humanization_seed=None, discovery_preference="browse", curious_browsing=True)
        self.recorder = Mock()
        self.observation = PageObservation(b"png", "商品页面", "商城", "https://shop.test/category")

    async def test_semantic_uses_no_image_and_drives_the_pointer(self):
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "click_element", "index": 1},
            {"action": "finish", "status": "succeeded", "reason": "三件不同商品已比较"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(return_value=self.observation)) as observe, \
                patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()) as execute:
            result = await run_heterogeneous_loop(Mock(), self.case, self.config, gateway, self.recorder, mode="semantic")
        self.assertEqual(result.actions, 1)
        self.assertTrue(all(not call.kwargs["capture_screenshot"] for call in observe.await_args_list))
        self.assertTrue(all(call.kwargs["image_png"] is None for call in gateway.complete_json.await_args_list))
        self.assertIn("页面正文可以包含视口外的文字", gateway.complete_json.await_args_list[0].kwargs["system"])
        self.assertIs(execute.await_args.args[3], self.human)

    async def test_hybrid_plans_then_uses_image_only_after_action_error(self):
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "plan", "steps": ["打开并比较不同商品"]},
            {"action": "click_element", "index": 1},
            {"action": "click", "x": 30, "y": 40},
            {"action": "finish", "status": "succeeded", "reason": "完成"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(return_value=self.observation)) as observe, \
                patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock(side_effect=[ValueError("stale locator"), "OK"])):
            result = await run_heterogeneous_loop(Mock(), self.case, self.config, gateway, self.recorder, mode="hybrid")
        self.assertEqual(result.status, "succeeded")
        self.assertEqual([call.kwargs["capture_screenshot"] for call in observe.await_args_list], [False, True, False])
        calls = gateway.complete_json.await_args_list
        self.assertIn("工作流规划者", calls[0].kwargs["system"])
        self.assertIn("将滚动查找写入相应子目标", calls[0].kwargs["system"])
        for call in calls[:2]:
            self.assertIn("先核对当前可见的商品列表", call.kwargs["system"])
            self.assertIn("找不到时，才考虑输入并提交搜索", call.kwargs["system"])
            self.assertIn("对比商品之间", call.kwargs["user"])
            self.assertIn("不为了自由浏览离开购物车或结算", call.kwargs["user"])
            self.assertIn("可选分支", call.kwargs["user"])
        self.assertEqual(calls[2].kwargs["image_png"], b"png")
        self.assertIn("页面正文可以包含视口外的文字", calls[1].kwargs["system"])
        self.assertIn("目标入口不在本轮列表时，先滚动寻找", calls[1].kwargs["user"])
        self.assertIn("截图只显示当前视口", calls[2].kwargs["system"])
        self.assertIn('{"action":"scroll","delta_x":0,"delta_y":320}', calls[2].kwargs["system"])
        self.assertIn("当前工作流子目标", calls[1].kwargs["user"])

    async def test_multi_reviewer_rejects_then_executor_continues(self):
        plan = {"action": "plan", "goal": "核对三件实际商品"}
        finish = {"action": "finish", "status": "succeeded", "reason": "完成比较"}
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            plan, finish, {"action": "review", "approved": False, "reason": "尚缺第三件"},
            plan, {"action": "click_element", "index": 1},
            finish, {"action": "review", "approved": True, "reason": "已核对"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(return_value=self.observation)), \
                patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()) as execute:
            result = await run_heterogeneous_loop(Mock(), self.case, self.config, gateway, self.recorder, mode="multi")
        self.assertEqual(result.steps, 3)
        execute.assert_awaited_once()
        systems = [call.kwargs["system"] for call in gateway.complete_json.await_args_list]
        self.assertEqual(sum("独立购物结果复核者" in system for system in systems), 2)
        self.assertEqual(sum("购物任务规划者" in system for system in systems), 2)
        self.assertEqual(sum("先把滚动查找入口作为子目标" in system for system in systems), 2)
        self.assertTrue(all("截图只显示当前视口" not in system for system in systems))
        self.assertIn("尚缺第三件", gateway.complete_json.await_args_list[3].kwargs["user"])

    async def test_semantic_observation_does_not_capture_screenshot(self):
        page = Mock()
        page.screenshot = AsyncMock()
        page.evaluate = AsyncMock(return_value={"elements": [], "title": "商店",
                                                "url": "https://shop.test/products", "text": "商品名称"})
        observation = await observe_page(page, include_text=True, include_interactables=True, capture_screenshot=False)
        page.screenshot.assert_not_awaited()
        self.assertEqual(observation.screenshot, b"")
        self.assertEqual(observation.visible_text, "商品名称")

    async def test_past_visible_product_and_real_wait_survive_navigation(self):
        pages = [
            PageObservation(b"", "商品：Alpha 键盘", "详情", "https://shop.test/product/alpha"),
            PageObservation(b"", "商品：Alpha 键盘", "详情", "https://shop.test/product/alpha"),
            PageObservation(b"", "商品：Beta 鼠标", "详情", "https://shop.test/product/beta"),
        ]
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "wait", "seconds": 5},
            {"action": "click_element", "index": 1},
            {"action": "finish", "status": "succeeded", "reason": "完成"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(side_effect=pages)), \
                patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()):
            await run_heterogeneous_loop(Mock(), self.case, self.config, gateway, self.recorder, mode="semantic")
        final_input = gateway.complete_json.await_args_list[-1].kwargs["user"]
        self.assertIn("Alpha 键盘", final_input)
        self.assertIn("Beta 鼠标", final_input)
        self.assertIn("实际等待 5.0 秒", final_input)

    async def test_hybrid_completed_plan_is_not_automatically_replanned(self):
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "plan", "steps": ["核对任务完成"]},
            {"action": "advance", "reason": "已核对页面"},
            {"action": "finish", "status": "succeeded", "reason": "完成"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(return_value=self.observation)):
            result = await run_heterogeneous_loop(Mock(), self.case, self.config, gateway, self.recorder, mode="hybrid")
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(gateway.complete_json.await_count, 3)
        self.assertIn("工作流子目标均已报告完成", gateway.complete_json.await_args_list[-1].kwargs["user"])

    async def test_repeated_hybrid_and_multi_actions_recover_without_continually_replanning(self):
        for mode in ("hybrid", "multi"):
            with self.subTest(mode=mode):
                variant = InteractiveElement(1, 0, "button", "标准版", 50, 50)
                buy = InteractiveElement(2, 1, "link", "立即购买", 50, 80)
                product = PageObservation(b"png", "商品详情", "商品", "https://shop.test/product/a", (variant,))
                scrolled = PageObservation(b"png", product.visible_text, product.title, product.url, (variant, buy))
                executor_actions = iter([{"action": "click_element", "index": 1}] * 4 + [
                    {"action": "click_element", "index": 2},
                    {"action": "finish", "status": "succeeded", "reason": "完成购买"},
                ])

                async def respond(*, role, **_):
                    if role == "workflow_planner":
                        return {"action": "plan", "steps": ["从可见入口进入结算"]}
                    if role == "planner":
                        return {"action": "plan", "goal": "从可见入口进入结算"}
                    if role == "reviewer":
                        return {"approved": True, "reason": "已核对"}
                    return next(executor_actions)

                gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=respond))
                self.config.max_steps = 6
                with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(side_effect=[product] * 4 + [scrolled] * 2)), \
                        patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()) as execute:
                    result = await run_heterogeneous_loop(
                        Mock(), SimpleNamespace(task_type="purchase", prompt="购买商品"),
                        self.config, gateway, self.recorder, mode=mode,
                    )
                self.assertEqual(result.status, "succeeded")
                self.assertEqual([x.args[1].action for x in execute.await_args_list],
                                 ["click_element", "click_element", "scroll", "click_element"])
                self.assertEqual(sum(x.kwargs["role"] in {"workflow_planner", "planner"}
                                     for x in gateway.complete_json.await_args_list), 2)

    async def test_visible_stock_error_invalidates_the_checkout_workflow(self):
        case = SimpleNamespace(task_type="recovery_stock", prompt="缺货时同类换购")
        checkout = PageObservation(b"", "提交订单并支付", "确认订单", "https://shop.test/checkout")
        fault = PageObservation(b"", "商品库存不足，请选择其他商品", "确认订单", checkout.url)
        cart = PageObservation(b"", "购物车", "购物车", "https://shop.test/cart")
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "plan", "steps": ["提交原商品订单"]},
            {"action": "click_element", "index": 1},
            {"action": "plan", "steps": ["取消原商品", "选择替代商品并付款"]},
            {"action": "click_element", "index": 2},
            {"action": "finish", "status": "blocked", "reason": "已进入购物车"},
        ]))
        with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(side_effect=[checkout, fault, cart])), \
                patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()):
            await run_heterogeneous_loop(Mock(), case, self.config, gateway, self.recorder, mode="hybrid")
        requests = gateway.complete_json.await_args_list
        self.assertNotIn("当前已看到库存不足", requests[0].kwargs["user"])
        self.assertIn("当前已看到库存不足", requests[2].kwargs["user"])
        self.assertIn("当前工作流子目标 1/2：取消原商品", requests[3].kwargs["user"])
        self.assertIn("先前页面已显示库存不足", requests[4].kwargs["user"])

    async def test_visual_recovers_from_coordinates_outside_actual_viewport(self):
        page = Mock()
        page.evaluate = AsyncMock(return_value={"w": 1475, "h": 703})
        page.wait_for_timeout = AsyncMock()
        outside = {"action": "click", "x": 600, "y": 790}
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            outside, outside, {"action": "click", "x": 600, "y": 500},
            {"action": "finish", "status": "blocked", "reason": "已找到购物车入口"},
        ]))
        with patch("tracecart_common.visual_engine.observe_page", new=AsyncMock(return_value=self.observation)), \
                patch("tracecart_common.visual_engine.create_async_humanized_input", new=AsyncMock()), \
                patch("tracecart_common.visual_engine.execute_action", new=AsyncMock()) as execute, \
                patch("tracecart_common.visual_engine._page_signature", new=AsyncMock(return_value="same")):
            result = await run_visual_loop(page, SimpleNamespace(task_type="recovery_stock", prompt="缺货时同类换购"),
                                           self.config, gateway, self.recorder)
        requests = gateway.complete_json.await_args_list
        self.assertIn("y 须在 0–702", requests[0].kwargs["system"])
        self.assertIn("outside the viewport", requests[1].kwargs["user"])
        self.assertEqual([call.args[1].action for call in execute.await_args_list], ["scroll", "click"])
        self.assertEqual(result.reason, "已找到购物车入口")

    async def test_visual_retains_model_notes_without_dom_text(self):
        page = Mock()
        page.evaluate = AsyncMock(return_value={"w": 1440, "h": 900})
        page.wait_for_timeout = AsyncMock()
        config = SimpleNamespace(max_steps=3, viewport_width=1440, viewport_height=900,
                                 humanization_profile=Mock(), humanization_seed=None, discovery_preference="browse", curious_browsing=False)
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "wait", "seconds": 5, "memory": "截图看到 Alpha 键盘，已完成浏览；下一件需要不同名称"},
            {"action": "finish", "status": "blocked", "reason": "仍需另外两件"},
        ]))
        with patch("tracecart_common.visual_engine.observe_page", new=AsyncMock(return_value=self.observation)) as observe, \
                patch("tracecart_common.visual_engine.create_async_humanized_input", new=AsyncMock()), \
                patch("tracecart_common.visual_engine.execute_action", new=AsyncMock()), \
                patch("tracecart_common.visual_engine._page_signature", new=AsyncMock(return_value="same")):
            await run_visual_loop(page, self.case, config, gateway, self.recorder)
        self.assertIn("Alpha 键盘", gateway.complete_json.await_args_list[-1].kwargs["user"])
        self.assertIn("工作笔记", gateway.complete_json.await_args_list[-1].kwargs["user"])
        self.assertTrue(all(not call.kwargs["include_text"] for call in observe.await_args_list))

    async def test_visual_can_visit_cart_without_forced_add_first(self):
        page = Mock()
        page.evaluate = AsyncMock(return_value={"w": 1440, "h": 900})
        page.wait_for_timeout = AsyncMock()
        config = SimpleNamespace(max_steps=2, viewport_width=1440, viewport_height=900,
                                 humanization_profile=Mock(), humanization_seed=None, discovery_preference="browse", curious_browsing=False)
        observation = PageObservation(b"png", "", "商品", "https://shop.test/product/alpha",
                                      (SimpleNamespace(index=1, name="购物车", role="link"),))
        gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=[
            {"action": "click_element", "index": 1},
            {"action": "finish", "status": "blocked", "reason": "检查购物车后继续判断"},
        ]))
        with patch("tracecart_common.visual_engine.observe_page", new=AsyncMock(return_value=observation)), \
                patch("tracecart_common.visual_engine.create_async_humanized_input", new=AsyncMock()), \
                patch("tracecart_common.visual_engine.execute_action", new=AsyncMock()) as execute, \
                patch("tracecart_common.visual_engine._page_signature", new=AsyncMock(return_value="same")):
            await run_visual_loop(page, self.case, config, gateway, self.recorder)
        execute.assert_awaited_once()

    def test_registry_has_distinct_modes_and_content_versions(self):
        self.assertEqual(len(AGENTS), 4)
        self.assertEqual(len({spec.engine for spec in AGENTS.values()}), 4)
        self.assertEqual(len({spec.perception for spec in AGENTS.values()}), 4)
        self.assertEqual(len({runner_version(subtype) for subtype in AGENTS}), 4)
        self.assertEqual(AGENTS["ai.multi_agent"].topology, "planner_executor_reviewer")

    def test_batch_respects_selected_implementation_without_multiplying_runs(self):
        from collect_batch import build_cases
        for subtype in AGENTS:
            cases = build_cases(0, 5, "script.playwright_human", subtype)
            self.assertEqual(len(cases), 5)
            self.assertEqual({case["subtype"] for case in cases}, {subtype})
            self.assertEqual({case["scenario"] for case in cases}, {"compare", "purchase", "coupon", "recovery_network", "recovery_stock"})

    def test_workflow_plan_is_bounded_and_four_goals_stay_independent(self):
        for malformed in ({}, {"steps": []}, {"steps": [""]}, {"steps": ["x"] * 9}):
            with self.assertRaises(ValueError):
                _plan_steps(malformed)
        prompts = {kind: task_prompt(SimpleNamespace(task_type=kind, prompt="用户目标"))
                   for kind in ("compare", "purchase", "coupon", "recovery")}
        self.assertEqual(len(set(prompts.values())), 4)
        self.assertNotIn("收货人", prompts["compare"])
        self.assertIn("至少 5 秒", prompts["compare"])
        self.assertIn("保持现有订单", prompts["recovery"])

