"""局部裁剪/遮挡的离线真实DOM验证，不连接商城或模型网关。"""
import os
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tracecart_common.observations import _visible_interactables


@unittest.skipUnless(os.environ.get("TRACECART_LOCAL_DOM_TEST") == "1", "explicit offline DOM browser check")
class ViewportGeometryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cart_observation_waits_for_drawer_controls(self):
        from playwright.async_api import async_playwright
        from tracecart_common.observations import observe_page

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            await page.set_content("""
                <button aria-label="关闭购物车" style="position:fixed;inset:0"></button>
                <aside hidden style="position:fixed;right:0;top:0;width:250px;background:white">
                  <button aria-label="关闭">×</button>
                  <button>删除商品</button><a href="/cart">查看购物车</a>
                </aside>
            """)
            self.assertEqual([item.name for item in await _visible_interactables(page)], ["关闭购物车"])
            await page.evaluate("() => { setTimeout(() => document.querySelector('aside').hidden = false, 100); }")
            observed = await observe_page(page, include_text=True, include_interactables=True, capture_screenshot=False)
            self.assertIn("删除商品", [item.name for item in observed.elements])
            self.assertIn("查看购物车", [item.name for item in observed.elements])
            await browser.close()

    async def test_product_image_link_uses_name_and_public_product_path(self):
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            await page.route("https://shop.test/search", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<a href="/product/a?variant=1"><img alt="商品甲" width="50" height="40"></a>',
            ))
            await page.goto("https://shop.test/search")
            elements = await _visible_interactables(page)
            self.assertEqual([(item.name, item.product_path) for item in elements], [("商品甲", "/product/a")])
            await browser.close()

    async def test_wheel_recovers_an_offscreen_purchase_control_for_all_dom_modes(self):
        from playwright.async_api import async_playwright
        from tracecart_common.config import RunnerConfig
        from tracecart_common.heterogeneous_engine import run_heterogeneous_loop

        async def next_action(**kwargs):
            if kwargs["role"] == "workflow_planner":
                return {"steps": ["寻找购买入口"]}
            if kwargs["role"] == "planner":
                return {"goal": "寻找购买入口"}
            if kwargs["role"] == "reviewer":
                return {"approved": True, "reason": "已打开结算"}
            observation = kwargs["user"].split("本轮可交互元素")[-1]
            if page.url.endswith("#checkout"):
                return {"action": "finish", "status": "succeeded", "reason": "已打开结算"}
            purchase = re.search(r"E(\d+) \[link\] 立即购买", observation)
            return {"action": "click_element", "index": int(purchase[1]) if purchase else 1}

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            for mode in ("semantic", "hybrid", "multi"):
                with self.subTest(mode=mode):
                    page = await browser.new_page(viewport={"width": 1000, "height": 600})
                    await page.set_content("""
                        <button class="selected">标准版</button>
                        <div style="height:690px"></div><a href="#checkout">立即购买</a>
                    """)
                    config = RunnerConfig("https://shop.test", "test-key", "test-model",
                                          max_steps=10, humanization_seed=9)
                    recorder = Mock()
                    result = await run_heterogeneous_loop(
                        page, SimpleNamespace(task_type="purchase", prompt="购买商品"), config,
                        SimpleNamespace(complete_json=AsyncMock(side_effect=next_action)), recorder, mode=mode,
                    )
                    self.assertEqual(result.status, "succeeded")
                    self.assertTrue(page.url.endswith("#checkout"))
                    event = "semantic_recovery_scroll" if mode == "semantic" else "agent_recovery_scroll"
                    recorder.event.assert_any_call(event, step=4, delta_y=320)
                    await page.close()
            await browser.close()

    async def test_visual_scroll_recovers_after_out_of_view_coordinates(self):
        from playwright.async_api import async_playwright
        from tracecart_common.config import RunnerConfig
        from tracecart_common.visual_engine import run_visual_loop

        async def next_action(**kwargs):
            self.assertTrue(kwargs["image_png"])
            if page.url.endswith("#cart"):
                return {"action": "finish", "status": "blocked", "reason": "已进入购物车"}
            box = await page.get_by_role("link", name="购物车").bounding_box()
            return {"action": "click", "x": int(box["x"] + box["width"] / 2), "y": int(box["y"] + box["height"] / 2)}

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page(viewport={"width": 1000, "height": 600})
            await page.set_content('<div style="height:690px"></div><a href="#cart">购物车</a>')
            config = RunnerConfig("https://shop.test", "test-key", "test-model",
                                  max_steps=8, humanization_seed=9)
            recorder = Mock()
            result = await run_visual_loop(
                page, SimpleNamespace(task_type="recovery_stock", prompt="缺货时同类换购"), config,
                SimpleNamespace(complete_json=AsyncMock(side_effect=next_action)), recorder,
            )
            self.assertEqual(result.reason, "已进入购物车")
            self.assertTrue(page.url.endswith("#cart"))
            recorder.event.assert_any_call("agent_recovery_scroll", step=2, delta_y=320)
            await browser.close()

    async def test_checkout_observation_does_not_click_cart_undo_after_render(self):
        from playwright.async_api import async_playwright
        from tracecart_common.browser_actions import execute_action, validate_action
        from tracecart_common.observations import INTERACTIVE_SELECTOR, observe_page

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            await page.set_content('<main><button>配送信息</button></main>')
            observed = await observe_page(page, include_text=True, include_interactables=True, capture_screenshot=False)
            target = observed.elements[0]
            await page.locator("main").evaluate("""main => {
                main.innerHTML = '<button onclick="window.undo = true">撤销删除</button>';
            }""")
            action = validate_action({"action": "click_element", "index": target.index}, 1280, 720)
            await page.locator(INTERACTIVE_SELECTOR).nth(target.dom_index).click()
            self.assertTrue(await page.evaluate("window.undo === true"))
            await page.evaluate("window.undo = false")
            with self.assertRaisesRegex(ValueError, "页面或控件已变化"):
                await execute_action(page, action, observed.elements)
            self.assertFalse(await page.evaluate("window.undo"))
            current = await observe_page(page, include_text=True, include_interactables=True, capture_screenshot=False)
            await execute_action(page, action, current.elements)
            self.assertTrue(await page.evaluate("window.undo"))
            await browser.close()

    async def test_scroll_clip_viewport_occlusion_and_partial_intersection(self):
        from playwright.async_api import async_playwright
        brands = "".join(f'<button style="display:block;width:140px;height:24px">品牌{i}</button>' for i in range(75))
        offscreen = "".join(f'<button style="position:absolute;top:2000px">远处{i}</button>' for i in range(260))
        html = f"""<html><head><style>*{{box-sizing:border-box}}body{{margin:0}}</style></head><body>
            <div style="position:absolute;left:0;top:0;width:150px;height:80px;overflow:auto">{brands}</div>
            {offscreen}
            <a href="#product" style="display:block;position:absolute;left:250px;top:100px;width:200px;height:40px">可见商品 Alpha</a>
            <div style="position:absolute;left:0;top:200px;width:100px;height:40px;overflow:hidden">
                <button style="position:absolute;left:80px;top:20px;width:100px;height:40px">局部裁剪商品</button>
            </div>
            <button style="position:absolute;left:300px;top:300px;width:100px;height:40px">被遮挡按钮</button>
            <div style="position:absolute;left:300px;top:300px;width:100px;height:40px;background:black;z-index:10">遮罩</div>
            <a href="#negative" style="position:absolute;left:-200px;top:500px;width:100px;height:20px">视口左侧</a>
            </body></html>"""
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page(viewport={"width": 800, "height": 600})
                await page.set_content(html)
                elements = await _visible_interactables(page)
                names = [item.name for item in elements]
                self.assertIn("可见商品 Alpha", names)
                self.assertIn("局部裁剪商品", names)
                self.assertNotIn("被遮挡按钮", names)
                self.assertNotIn("视口左侧", names)
                self.assertFalse(any(name.startswith("远处") for name in names))
                self.assertLessEqual(sum(name.startswith("品牌") for name in names), 4)
                product = next(item for item in elements if item.name == "可见商品 Alpha")
                self.assertGreater(product.dom_index, 250)
                partial = next(item for item in elements if item.name == "局部裁剪商品")
                self.assertTrue(80 <= partial.x < 100)
                self.assertTrue(220 <= partial.y < 240)
                # 原始DOM索引仍可用于实际定位，编号仅映射过滤后的可见清单。
                await page.locator("a, button, input, textarea, select, label, [role=button], [role=link], [role=checkbox], [role=radio], [role=option]").nth(product.dom_index).click()
                self.assertTrue(page.url.endswith("#product"))
            finally:
                await browser.close()


    async def test_public_control_states_without_input_content(self):
        from playwright.async_api import async_playwright
        html = """<html><body style="display:grid;gap:12px;width:320px">
        <button class="active" aria-pressed="true">标准版</button>
        <input type="checkbox" aria-label="选中商品" checked>
        <select aria-label="省份"><option>请选择</option><option selected>广东省</option></select>
        <input type="password" value="secret-password-value">
        <input aria-label="收货人" value="private-person-name">
        <button disabled>不可用按钮</button>
        </body></html>"""
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page(viewport={"width":800,"height":600})
                await page.set_content(html)
                elements = await _visible_interactables(page)
                by_name = {element.name:element for element in elements}
                self.assertIn("当前选中样式",by_name["标准版"].state)
                self.assertIn("已勾选",by_name["选中商品"].state)
                self.assertTrue(any("当前选择：广东省" in item.state for item in elements))
                self.assertIn("不可用",by_name["不可用按钮"].state)
                text = str(elements)
                self.assertNotIn("secret-password-value",text)
                self.assertNotIn("private-person-name",text)
                self.assertIn("已填写",by_name["收货人"].state)
            finally:
                await browser.close()

    async def test_native_controls_replace_wrapping_labels_but_hidden_checkbox_label_remains(self):
        from playwright.async_api import async_playwright
        html = """<html><body style="display:grid;gap:14px;width:320px">
        <label>省份<select><option>请选择</option><option selected>广东省</option></select></label>
        <label>收货人<input value="private-name"></label>
        <label>备注<textarea>private-text</textarea></label>
        <label>选券<input type="checkbox" style="display:none"></label>
        </body></html>"""
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                page=await browser.new_page(viewport={"width":800,"height":600})
                await page.set_content(html)
                elements=await _visible_interactables(page)
                self.assertEqual(sum(item.name.startswith("省份") for item in elements),1)
                self.assertEqual(sum(item.name=="收货人" for item in elements),1)
                self.assertEqual(sum(item.name=="备注" for item in elements),1)
                self.assertTrue(any(item.name=="选券" and item.role=="label" and "未勾选" in item.state for item in elements))
                self.assertEqual([item.index for item in elements],list(range(1,len(elements)+1)))
                self.assertNotIn("private-name",str(elements))
                self.assertNotIn("private-text",str(elements))
            finally:
                await browser.close()

    async def test_screenshot_and_marker_coordinates_use_css_pixels_at_high_dpi(self):
        from playwright.async_api import async_playwright
        from tracecart_common.observations import observe_page
        from PIL import Image
        from io import BytesIO
        async with async_playwright() as playwright:
            browser=await playwright.chromium.launch(channel="chrome",headless=True)
            try:
                context=await browser.new_context(viewport={"width":800,"height":600},device_scale_factor=2)
                page=await context.new_page()
                await page.set_content('<button style="position:absolute;left:300px;top:200px">目标</button>')
                observation=await observe_page(page,include_text=False,include_interactables=True,annotate_screenshot=True)
                self.assertEqual(Image.open(BytesIO(observation.screenshot)).size,(800,600))
                self.assertTrue(any(300<=item.x<=400 and 200<=item.y<=240 for item in observation.elements))
            finally:
                await browser.close()
