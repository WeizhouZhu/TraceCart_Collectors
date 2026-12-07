"""防御方扩展运行时：独立配置、显式浏览器选择、私有后台收尾。"""
from __future__ import annotations
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import asyncio
import os

EXTENSION_DIST = Path(__file__).resolve().parents[2] / "tracecart-platform/data-platform/extension/dist"
_STATUS = "() => typeof globalThis.tracecartExtensionStatus === 'function' ? globalThis.tracecartExtensionStatus() : null"

def _options(channel, headless, locale, timezone_id, args):
    if channel != "chromium":
        raise RuntimeError("插件采集必须显式选择 chromium；不会把配置的Chrome/Edge静默替换。请设置TRACECART_BROWSER_CHANNEL=chromium或--browser-channel chromium")
    directory = Path(os.environ.get("TRACECART_EXTENSION_DIST", str(EXTENSION_DIST))).resolve()
    if not (directory / "manifest.json").is_file():
        raise RuntimeError("插件尚未构建，缺少extension/dist/manifest.json；不回退页面SDK")
    executable = os.environ.get("TRACECART_CHROMIUM_EXECUTABLE", "").strip()
    if executable and not Path(executable).is_file():
        raise RuntimeError("显式配置的Chromium可执行文件不存在")
    return dict(**({"executable_path": executable} if executable else {}), headless=headless, no_viewport=True, locale=locale, timezone_id=timezone_id,
                args=[*args, f"--disable-extensions-except={directory}", f"--load-extension={directory}"],
                ignore_default_args=["--enable-automation", "--disable-extensions"])

async def extension_worker(context):
    for _ in range(100):
        for worker in context.service_workers:
            if not worker.url.startswith("chrome-extension://"):
                continue
            try:
                status = await worker.evaluate(_STATUS)
                if isinstance(status, dict) and status.get("ready") is True:
                    return worker
            except Exception:
                pass
        await asyncio.sleep(.1)
    raise RuntimeError("插件后台未就绪；不启动攻击或伪造采集成功")

def extension_worker_sync(context):
    import time
    for _ in range(100):
        for worker in context.service_workers:
            if not worker.url.startswith("chrome-extension://"):
                continue
            try:
                status = worker.evaluate(_STATUS)
                if isinstance(status, dict) and status.get("ready") is True:
                    return worker
            except Exception:
                pass
        # Playwright事件队列需要通过API调用推进，不用纯time.sleep阻塞全部事件。
        if context.pages: context.pages[0].wait_for_timeout(100)
        else: time.sleep(.1)
    raise RuntimeError("插件后台未就绪；不启动攻击或伪造采集成功")

@asynccontextmanager
async def extension_browser(playwright, *, channel, headless, locale, timezone_id, args=()):
    options = _options(channel, headless, locale, timezone_id, args)
    with TemporaryDirectory(prefix="tracecart-extension-", ignore_cleanup_errors=True) as profile:
        context = await playwright.chromium.launch_persistent_context(profile, **options)
        try:
            await extension_worker(context)
            yield context
        finally:
            await context.close()

@contextmanager
def extension_browser_sync(playwright, *, channel, headless, locale, timezone_id, args=()):
    options = _options(channel, headless, locale, timezone_id, args)
    with TemporaryDirectory(prefix="tracecart-extension-", ignore_cleanup_errors=True) as profile:
        context = playwright.chromium.launch_persistent_context(profile, **options)
        try:
            extension_worker_sync(context)
            yield context
        finally:
            context.close()

def _tab_id(status, url):
    tabs = status.get("tabs", []) if isinstance(status, dict) else []
    matches = [row["tabId"] for row in tabs if row.get("url") == url and isinstance(row.get("tabId"), int)]
    if len(matches) != 1:
        raise RuntimeError("无法唯一关联插件业务标签页，拒绝使用其他页面的结束清单")
    return matches[0]

def _documents(result):
    if not isinstance(result, dict) or result.get("confirmed") is not True:
        raise RuntimeError("扩展末批尚未得到真实提交确认")
    documents = result.get("documents")
    if not isinstance(documents, list) or not documents:
        raise RuntimeError("扩展未返回文档结束清单")
    return documents

async def finalize_extension(page):
    worker = await extension_worker(page.context)
    tab_id = _tab_id(await worker.evaluate(_STATUS), page.url)
    return _documents(await worker.evaluate("tabId => globalThis.tracecartExtensionFinalize(tabId)", tab_id))

def finalize_extension_sync(page):
    worker = extension_worker_sync(page.context)
    tab_id = _tab_id(worker.evaluate(_STATUS), page.url)
    return _documents(worker.evaluate("tabId => globalThis.tracecartExtensionFinalize(tabId)", tab_id))


_RESOLVE_TAB = """async url => {
 const tabs = await chrome.tabs.query({}); const matches=tabs.filter(tab=>tab.url===url);
 if(matches.length!==1) throw new Error('target tab is ambiguous'); return matches[0].id;
}"""

def _claimed_session(binding, status):
    session_id = binding.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise RuntimeError("claimed session id missing")
    if binding.get("paused") is True:
        raise RuntimeError("collection version changed before capture; claim a new task")
    revision = binding.get("collectionRevision")
    if status.get("runtimeDataVersion") and type(revision) is not int:
        raise RuntimeError("target does not provide an active collection version")
    expected = os.environ.get("TRACECART_EXPECTED_COLLECTION_REVISION")
    if expected is not None and (type(revision) is not int or str(revision) != expected):
        raise RuntimeError("collection version changed during the batch; start a new batch")
    return session_id


async def bind_extension(page):
    """领取后、首页攻击前冻结会话；Cookie变化不能把旧队列写到新任务。"""
    worker = await extension_worker(page.context)
    status = await worker.evaluate(_STATUS)
    response = await page.context.request.get(status['origin'] + '/api/client-session')
    if not response.ok: raise RuntimeError('cannot obtain claimed session')
    session_id = _claimed_session(await response.json(), status)
    tab_id = await worker.evaluate(_RESOLVE_TAB, page.url)
    result = await worker.evaluate('args => globalThis.tracecartExtensionBind(args.tabId,args.sessionId)', {'tabId':tab_id,'sessionId':session_id})
    if not isinstance(result,dict) or result.get('bound') is not True: raise RuntimeError('extension session binding was not confirmed')
    return result

def bind_extension_sync(page):
    worker = extension_worker_sync(page.context)
    status = worker.evaluate(_STATUS)
    response = page.context.request.get(status['origin'] + '/api/client-session')
    if not response.ok: raise RuntimeError('cannot obtain claimed session')
    session_id = _claimed_session(response.json(), status)
    tab_id = worker.evaluate(_RESOLVE_TAB, page.url)
    result = worker.evaluate('args => globalThis.tracecartExtensionBind(args.tabId,args.sessionId)', {'tabId':tab_id,'sessionId':session_id})
    if not isinstance(result,dict) or result.get('bound') is not True: raise RuntimeError('extension session binding was not confirmed')
    return result
