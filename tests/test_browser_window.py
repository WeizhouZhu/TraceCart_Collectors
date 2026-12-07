import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from tracecart_common.browser_window import prepare_browser_window,prepare_browser_window_sync

class BrowserWindowTests(unittest.IsolatedAsyncioTestCase):
 async def test_minimized_actual_window_is_restored_and_verified(self):
  session=SimpleNamespace(send=AsyncMock(side_effect=[{'windowId':7,'bounds':{'windowState':'minimized'}},{},{},{'windowId':7,'bounds':{'windowState':'maximized'}}]),detach=AsyncMock())
  page=SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=session)),bring_to_front=AsyncMock(),evaluate=AsyncMock(return_value={'visibility':'visible','focus':True}))
  result=await prepare_browser_window(page)
  self.assertEqual(result['after']['bounds']['windowState'],'maximized')
  states=[call.args[1]['bounds']['windowState'] for call in session.send.await_args_list if call.args[0]=='Browser.setWindowBounds']
  self.assertEqual(states,['normal','maximized'])
  session.detach.assert_awaited_once()
 async def test_headless_does_not_attempt_native_window_control(self):
  page=Mock();self.assertEqual(await prepare_browser_window(page,headless=True),{'headless':True});page.context.new_cdp_session.assert_not_called()

class SyncBrowserWindowTests(unittest.TestCase):
 def test_normal_actual_window_is_maximized(self):
  session=SimpleNamespace(send=Mock(side_effect=[{'windowId':8,'bounds':{'windowState':'normal'}},{},{'windowId':8,'bounds':{'windowState':'maximized'}}]),detach=Mock())
  page=SimpleNamespace(context=SimpleNamespace(new_cdp_session=Mock(return_value=session)),bring_to_front=Mock(),evaluate=Mock(return_value={'visibility':'visible','focus':True}))
  self.assertEqual(prepare_browser_window_sync(page)['after']['bounds']['windowState'],'maximized')
