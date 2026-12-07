import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from tracecart_common.config import RunnerConfig
from tracecart_common.goal_progress import CompareProgress
from tracecart_common.heterogeneous_engine import run_heterogeneous_loop
from tracecart_common.observations import PageObservation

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

class GoalGuardIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
