"""Fresh Playwright runtime and native input drivers for screenshot agents."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlsplit

from .config import RunnerConfig
from .browser_window import prepare_browser_window
from .browser_extension import extension_browser, bind_extension


async def wait_for_claim(page: Any, base_url: str, timeout_seconds: float = 30) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    expected = urlsplit(base_url)
    while asyncio.get_running_loop().time() < deadline:
        current = urlsplit(page.url)
        if current.netloc == expected.netloc and current.path != "/c" and not current.fragment:
            return
        await asyncio.sleep(0.2)
    raise RuntimeError("The one-use link did not claim and redirect to the storefront")


async def wait_for_storefront_ready(page: Any, timeout_seconds: float = 30) -> None:
    """Wait for the hydrated React storefront, not merely the initial HTML response."""
    timeout_ms = int(timeout_seconds * 1000)
    await page.locator("#root").wait_for(state="attached", timeout=timeout_ms)
    await page.locator("#root > *").first.wait_for(state="visible", timeout=timeout_ms)
    await page.locator("#ssr-content").wait_for(state="detached", timeout=timeout_ms)


@dataclass
class BrowserRuntime:
    browser: Any
    context: Any
    page: Any
    browser_name: str
    browser_version: str
    window_state: dict | None = None
    telemetry_transport: list[dict] | None = None


@asynccontextmanager
async def fresh_browser(config: RunnerConfig, claim_url: str, actor_subtype: str | None = None,
                        *, before_homepage: Callable[[], Awaitable[None]] | None = None) -> AsyncIterator[BrowserRuntime]:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        async with extension_browser(playwright, channel=config.browser_channel, headless=config.headless,
                                     locale=config.locale, timezone_id=config.timezone_id,
                                     args=["--start-maximized", "--disable-blink-features=AutomationControlled"]) as context:
            browser = context.browser
            page = context.pages[0] if context.pages else await context.new_page()
            window_state = await prepare_browser_window(page, headless=config.headless)
            # 防御方只记录采集传输状态，不把这些诊断反馈给攻击模型。
            telemetry_transport = []
            async def record_transport(response):
                path = urlsplit(response.url).path
                if path not in {"/api/events", "/api/client-info"}:
                    return
                entry = {"at": time.time(), "path": path, "status": response.status}
                try:
                    payload = await response.json()
                    entry["ack"] = {key: payload[key] for key in ["committed", "ignored", "accepted", "duplicateCount", "rejectedCount", "code", "message"] if key in payload}
                    sent = json.loads(response.request.post_data or "{}")
                    if isinstance(sent.get("events"), list): entry["submitted"] = len(sent["events"])
                except Exception:
                    entry["responseReadable"] = False
                telemetry_transport.append(entry)
                del telemetry_transport[:-200]
            def record_transport_failure(request):
                path = urlsplit(request.url).path
                if path in {"/api/events", "/api/client-info"}:
                    telemetry_transport.append({"at":time.time(),"path":path,"failure":request.failure})
                    del telemetry_transport[:-200]
            page.on("response", record_transport)
            page.on("requestfailed", record_transport_failure)
            started = False

            async def restrict_network(route: Any) -> None:
                target = urlsplit(route.request.url)
                is_storefront = target.netloc == config.origin_host
                is_catalog_image = (
                    route.request.method == "GET"
                    and route.request.resource_type == "image"
                    and target.netloc in config.asset_hosts
                )
                if target.scheme in {"data", "blob", "about"} or is_storefront or is_catalog_image:
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", restrict_network)
            try:
                await page.goto(claim_url, wait_until="domcontentloaded", timeout=30_000)
                link = page.get_by_role("link", name="进入商城")
                await link.wait_for(state="visible", timeout=30_000)
                await bind_extension(page)
                if before_homepage is not None:
                    await before_homepage()
                started = True
                await link.click(timeout=30_000)
                await wait_for_claim(page, config.base_url)
                await wait_for_storefront_ready(page)
                if before_homepage is not None and not started:
                    raise RuntimeError("storefront start boundary was not observed")
                yield BrowserRuntime(browser, context, page, config.browser_channel, browser.version, window_state, telemetry_transport)
            finally:
                pass  # 扩展上下文管理器负责关闭独立浏览器及清理配置。

