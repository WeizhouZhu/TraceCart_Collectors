"""浏览器前置窗口准备：显式恢复并最大化目标窗口，不依赖启动参数。"""
from __future__ import annotations
import asyncio
import time

_GEOMETRY = "() => ({innerWidth,innerHeight,outerWidth,outerHeight,screenX,screenY,availWidth:screen.availWidth,availHeight:screen.availHeight,visibility:document.visibilityState,focus:document.hasFocus()})"

def _needs_restore(state):
    return state in {"minimized", "fullscreen"}

async def prepare_browser_window(page, *, headless=False):
    if headless:
        return {"headless": True}
    session = await page.context.new_cdp_session(page)
    try:
        original = await session.send("Browser.getWindowForTarget")
        window_id = original["windowId"]
        if _needs_restore(original["bounds"].get("windowState")):
            await session.send("Browser.setWindowBounds", {"windowId":window_id,"bounds":{"windowState":"normal"}})
        await session.send("Browser.setWindowBounds", {"windowId":window_id,"bounds":{"windowState":"maximized"}})
        await page.bring_to_front()
        for _ in range(30):
            actual = await session.send("Browser.getWindowForTarget")
            geometry = await page.evaluate(_GEOMETRY)
            if actual["bounds"].get("windowState")=="maximized" and geometry["visibility"]=="visible" and geometry["focus"]:
                return {"before":original,"after":actual,"geometry":geometry}
            await asyncio.sleep(.1)
        raise RuntimeError("浏览器未能进入最大化且前台可见状态；不启动攻击阶段")
    finally:
        await session.detach()

def prepare_browser_window_sync(page, *, headless=False):
    if headless:
        return {"headless": True}
    session = page.context.new_cdp_session(page)
    try:
        original = session.send("Browser.getWindowForTarget")
        window_id = original["windowId"]
        if _needs_restore(original["bounds"].get("windowState")):
            session.send("Browser.setWindowBounds", {"windowId":window_id,"bounds":{"windowState":"normal"}})
        session.send("Browser.setWindowBounds", {"windowId":window_id,"bounds":{"windowState":"maximized"}})
        page.bring_to_front()
        for _ in range(30):
            actual = session.send("Browser.getWindowForTarget")
            geometry = page.evaluate(_GEOMETRY)
            if actual["bounds"].get("windowState")=="maximized" and geometry["visibility"]=="visible" and geometry["focus"]:
                return {"before":original,"after":actual,"geometry":geometry}
            time.sleep(.1)
        raise RuntimeError("浏览器未能进入最大化且前台可见状态；不启动攻击阶段")
    finally:
        session.detach()
