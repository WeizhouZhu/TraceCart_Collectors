import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from tracecart_common.config import RunnerConfig
from tracecart_common.observations import InteractiveElement, PageObservation, observation_prompt
from tracecart_common.heterogeneous_engine import run_heterogeneous_loop

class PublicStateTests(unittest.TestCase):
 def test_state_is_optional_and_included_in_model_observation(self):
  old = InteractiveElement(1, 0, "button", "规格", 20, 30)
  self.assertEqual(old.state, "")
  selected = InteractiveElement(1, 0, "button", "规格", 20, 30, "当前选中样式")
  rendered = observation_prompt(PageObservation(b"", "", "商品", "https://shop.test/product/a", (selected,)), [])
  self.assertIn("当前选中样式", rendered)

 def test_current_indices_follow_history_and_strategy(self):
  element=InteractiveElement(1,0,"select","城市",20,30,"当前选择：广州市")
  text=observation_prompt(PageObservation(b"","本轮内容","结算","https://shop.test/checkout",(element,)),["旧动作E99"],"当前策略")
  self.assertLess(text.index("旧动作E99"),text.index("当前策略"))
  self.assertLess(text.index("当前策略"),text.index("当前页面："))
  self.assertLess(text.index("本轮内容"),text.index("E1 [select]"))
  self.assertTrue(text.endswith("历史编号不能复用。"))

class NoProgressTests(unittest.IsolatedAsyncioTestCase):
 async def run_case(self, label, text, *, viewport=None, coordinate=False, actions=None, observations=None):
  observation = PageObservation(b"", text, "商品", "https://shop.test/product/a", (InteractiveElement(1, 0, "button", label, 50, 50, "当前选中样式"),))
  actions = actions or [{"action":"click_element", "index":1}]*3 + [{"action":"finish", "status":"blocked", "reason":"需换路径"}]
  if coordinate:
   actions = [{"action":"click", "x":1200, "y":200}, {"action":"finish", "status":"blocked", "reason":"观察结果"}]
  gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=actions))
  page=Mock();page.evaluate=AsyncMock(return_value=viewport or {"w":1440,"h":900})
  config=RunnerConfig("https://shop.test","test-key","test-model",max_steps=len(actions),viewport_width=800,viewport_height=600)
  observe = AsyncMock(return_value=observation, side_effect=observations)
  with patch("tracecart_common.heterogeneous_engine.observe_page",new=observe), patch("tracecart_common.heterogeneous_engine.execute_action",new=AsyncMock()) as execute:
   result=await run_heterogeneous_loop(page,SimpleNamespace(task_type="purchase",prompt="购买商品"),config,gateway,Mock(),mode="multi" if coordinate else "semantic")
  return gateway,execute,result
 async def test_unchanged_variant_cannot_execute_150_identical_clicks(self):
  gateway,execute,result=await self.run_case("标准版", "商品详情")
  self.assertEqual(execute.await_count,2)
  self.assertIn("不再重复",gateway.complete_json.await_args_list[-1].kwargs["user"])
 async def test_explicit_temporary_network_retry_remains_allowed(self):
  gateway,execute,result=await self.run_case("继续支付", "网络连接暂时失败，请重试")
  self.assertEqual(execute.await_count,3)

 async def test_repeating_completed_address_uses_visible_delivery_button(self):
  checkout = PageObservation(b"", "配送信息", "结算", "https://shop.test/checkout", (
   InteractiveElement(1, 0, "textarea", "详细地址 *", 40, 50, "已填写11字符"),
   InteractiveElement(2, 1, "button", "选择配送方式", 40, 80),
  ))
  fill = {"action": "fill_element", "index": 1, "text": "测试路十八号"}
  end = {"action": "finish", "status": "blocked", "reason": "核对下一步"}
  _, execute, _ = await self.run_case("详细地址 *", "配送信息", actions=[fill, fill, fill, end],
                                     observations=[checkout] * 4)
  executed = [call.args[1] for call in execute.await_args_list]
  self.assertEqual([action.action for action in executed], ["fill_element", "fill_element", "click_element"])
  self.assertEqual(executed[-1].values["index"], 2)

 async def test_semantic_recovery_scroll_reveals_a_new_action(self):
  original = PageObservation(b"", "商品详情", "商品", "https://shop.test/product/a", (
   InteractiveElement(1, 0, "button", "标准版", 50, 50, "当前选中样式"),))
  scrolled = PageObservation(b"", "商品详情", "商品", original.url, (
   InteractiveElement(1, 1, "link", "立即购买", 50, 80),))
  click = {"action": "click_element", "index": 1}
  actions = [click] * 5 + [{"action": "finish", "status": "succeeded", "reason": "执行结果"}]
  _, execute, result = await self.run_case("标准版", "商品详情", actions=actions,
                                         observations=[original] * 4 + [scrolled] * 2)
  executed = [call.args[1] for call in execute.await_args_list]
  self.assertEqual([action.action for action in executed], ["click_element", "click_element", "scroll", "click_element"])
  self.assertEqual(executed[2].values["delta_y"], 320)
  self.assertEqual(execute.await_args.args[2], scrolled.elements)
  self.assertEqual(result.status, "succeeded")

 async def test_semantic_recovery_stops_if_neither_scroll_direction_changes_the_page(self):
  click = {"action": "click_element", "index": 1}
  gateway, execute, result = await self.run_case("标准版", "商品详情", actions=[click] * 120)
  scrolls = [call.args[1].values["delta_y"] for call in execute.await_args_list if call.args[1].action == "scroll"]
  self.assertEqual(scrolls, [320, -320])
  self.assertEqual(gateway.complete_json.await_count, 6)
  self.assertEqual(result.reason, "no_visible_progress")

 async def test_visual_fallback_uses_actual_viewport_not_configured_default(self):
  observation=PageObservation(b"png", "详情", "商品", "https://shop.test/product/a")
  gateway=SimpleNamespace(complete_json=AsyncMock(side_effect=[
   {"action":"plan","steps":["完成购买"]}, {"action":"inspect_visual"},
   {"action":"click","x":1200,"y":200},
   {"action":"finish","status":"blocked","reason":"核对结果"},
  ]))
  page=Mock();page.evaluate=AsyncMock(return_value={"w":1600,"h":1000})
  with patch("tracecart_common.heterogeneous_engine.observe_page",new=AsyncMock(return_value=observation)), patch("tracecart_common.heterogeneous_engine.execute_action",new=AsyncMock()) as execute:
   config=RunnerConfig("https://shop.test","test-key","test-model",max_steps=3,viewport_width=800,viewport_height=600)
   await run_heterogeneous_loop(page,SimpleNamespace(task_type="purchase",prompt="购买商品"),config,gateway,Mock(),mode="hybrid")
  execute.assert_awaited_once()
  self.assertEqual(execute.await_args.args[1].values["x"],1200)
