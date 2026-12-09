import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from tracecart_common.config import RunnerConfig
from tracecart_common.goal_progress import CompareProgress
from tracecart_common.heterogeneous_engine import run_heterogeneous_loop
from tracecart_common.observations import InteractiveElement, PageObservation

class GoalProgressTests(unittest.TestCase):
 def test_only_three_distinct_detail_stays_complete(self):
  now=[0.0];progress=CompareProgress(lambda:now[0])
  def see(path):progress.observe(SimpleNamespace(url='https://store.test'+path,title=path))
  see('/search?category=home');now[0]=20;see('/search?category=home')
  self.assertIsNotNone(progress.rejection())
  for index in range(3):
   see('/product/'+str(index));now[0]+=6;see('/product/'+str(index))
   if index<2:self.assertIsNotNone(progress.rejection())
  self.assertIsNone(progress.rejection())
 def test_variants_and_revisits_do_not_create_distinct_products(self):
  now=[0.0];progress=CompareProgress(lambda:now[0])
  for index in range(3):
   progress.observe(SimpleNamespace(url=f'https://store.test/product/one?variant={index}',title='one'))
   now[0]+=6
  progress.observe(SimpleNamespace(url='https://store.test/product/one',title='one'))
  self.assertIsNotNone(progress.rejection())

 def test_current_detail_guidance_moves_on_after_measured_dwell(self):
  now = [0.0]
  progress = CompareProgress(lambda: now[0])
  detail = SimpleNamespace(url="https://store.test/product/one", title="商品一")
  progress.observe(detail)
  self.assertTrue(progress.needs_dwell())
  self.assertIn("当前详情仍需浏览", progress.describe())
  now[0] = 5
  progress.observe(detail)
  self.assertFalse(progress.needs_dwell())
  self.assertIn("打开尚未达标的不同商品详情", progress.describe())

class GoalGuardIntegrationTests(unittest.IsolatedAsyncioTestCase):
 async def test_compare_credits_model_time_and_redirects_repeated_product_link(self):
  now = [0.0]
  detail = PageObservation(b"", "商品甲", "商品甲", "https://shop.test/product/a")
  listing = PageObservation(b"", "同类商品", "列表", "https://shop.test/search", (
   InteractiveElement(1, 0, "link", "商品甲", 10, 10, product_path="/product/a"),
   InteractiveElement(2, 1, "link", "商品乙", 30, 10, product_path="/product/b"),
  ))
  decision = 0

  async def respond(**_):
   nonlocal decision
   decision += 1
   if decision == 1:
    now[0] = 5.1
    return {"action": "keypress", "keys": "Alt+Left"}
   return {"action": "click_element", "index": 1 if decision == 2 else 2}

  gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=respond))
  with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(side_effect=[detail, listing, listing])), \
       patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()) as execute, \
       patch("tracecart_common.heterogeneous_engine.CompareProgress", return_value=CompareProgress(lambda: now[0])):
   config = RunnerConfig("https://shop.test", "test-key", "test-model", max_steps=3)
   await run_heterogeneous_loop(Mock(), SimpleNamespace(task_type="compare", prompt="比较三件"),
                                config, gateway, Mock(), mode="semantic")
  self.assertIn("E1 商品甲（已达标）", gateway.complete_json.await_args_list[1].kwargs["user"])
  self.assertEqual([call.args[1].action for call in execute.await_args_list], ["keypress", "click_element"])
  self.assertEqual(execute.await_args.args[1].values["index"], 2)

 async def test_changing_wait_duration_does_not_extend_a_stalled_comparison_list(self):
  request_count = 0

  async def respond(*, role, **_):
   nonlocal request_count
   if role == "workflow_planner":
    return {"steps": ["打开不同商品"]}
   request_count += 1
   return {"action": "wait", "seconds": 1 + request_count % 2}

  observation = PageObservation(b"", "分类商品", "分类", "https://store.test/search")
  gateway = SimpleNamespace(complete_json=AsyncMock(side_effect=respond))
  with patch("tracecart_common.heterogeneous_engine.observe_page", new=AsyncMock(return_value=observation)), \
       patch("tracecart_common.heterogeneous_engine.execute_action", new=AsyncMock()) as execute:
   config = RunnerConfig("https://store.test", "test-key", "test-model", max_steps=120)
   result = await run_heterogeneous_loop(Mock(), SimpleNamespace(task_type="compare", prompt="比较三件"),
                                         config, gateway, Mock(), mode="hybrid")
  self.assertEqual(result.reason, "no_visible_progress")
  self.assertEqual(request_count, 6)
  self.assertEqual([call.args[1].action for call in execute.await_args_list], ["wait", "wait", "scroll", "scroll"])

 async def test_list_only_success_claim_is_not_accepted_by_actor(self):
  gateway=SimpleNamespace(complete_json=AsyncMock(return_value={'action':'finish','status':'succeeded','reason':'列表看到三件'}))
  observation=PageObservation(b'', '三件列表商品', '分类', 'https://store.test/search')
  with patch('tracecart_common.heterogeneous_engine.observe_page',new=AsyncMock(return_value=observation)):
   config=RunnerConfig('https://store.test','test-key','test-model',max_steps=1,viewport_width=800,viewport_height=600)
   result=await run_heterogeneous_loop(Mock(),SimpleNamespace(task_type='compare',prompt='比较三件'),config,gateway,Mock(),mode='semantic')
  self.assertEqual(result.status,'failed')
  self.assertEqual(result.reason,'max_steps')

class ToolTypeTests(unittest.IsolatedAsyncioTestCase):
 async def test_wrong_control_type_fails_before_browser_operation(self):
  from tracecart_common.browser_actions import execute_action,AgentAction
  from tracecart_common.observations import InteractiveElement
  page=Mock()
  with self.assertRaisesRegex(ValueError,"不是下拉"):
   await execute_action(page,AgentAction("select_element",{"index":1,"label":"广州"}),(InteractiveElement(1,0,"button","关闭购物车",1,1),))
  page.locator.assert_not_called()
