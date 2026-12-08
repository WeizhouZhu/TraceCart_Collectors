"""Run TraceCart's five shared shopping tasks through the visible browser UI.

Tickets are issued via HTTPS /api/collect and verdicts via HTTPS /api/verify
(the SSH CLI is gone, so there is no sshd connection throttling).  No token,
cookie, or raw trajectory is saved in the local summary.

Pointer input is driven by ``tracecart_common.human_input``; the library plans
and executes a continuous route while the defender extension alone owns the
research sampling interval. Source labels are bound only by trusted tickets;
the task browser does not declare its identity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from tracecart_common.browser_window import prepare_browser_window_sync
from tracecart_common.checkout_profile import choose_payment, make_checkout_profile
from tracecart_common.config import CURIOUS_BROWSING_PROBABILITY
from tracecart_common.browser_extension import extension_browser_sync, finalize_extension_sync, bind_extension_sync
from tracecart_common.human_input import (
    HumanInput,
    HumanizationProfile,
    StockInput,
    create_sync_humanized_input,
)


SCENARIOS = ("compare", "purchase", "coupon", "recovery_network", "recovery_stock")
SUBTYPES = ("script.playwright", "script.playwright_human")
ROOT = Path(__file__).resolve().parents[2]
CONTROL_ORIGIN = os.environ.get("TRACECART_CONTROL_ORIGIN", "https://42.193.237.190:3101").rstrip("/")

# Parity with the human arm: a real Chrome window opened maximised, no window
# automation banner, and the automation flag the driver normally sets cleared so
# navigator.webdriver matches a hand-launched browser.
LAUNCH_ARGS = [
    "--start-maximized",
    "--disable-blink-features=AutomationControlled",
]
IGNORE_ARGS = ["--enable-automation"]


def _api_key() -> str:
    key = os.environ.get("TRACECART_SCRIPT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("TRACECART_SCRIPT_API_KEY is not set")
    return key


def _post(endpoint: str, payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{CONTROL_ORIGIN}{endpoint}", data=body, method="POST",
        headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTPS {endpoint} failed: HTTP {exc.code} {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"HTTPS {endpoint} failed: {exc.reason}") from None


def issue_ticket(batch: str, scenario_id: str, version: str, browser_version: str,
                 fault: str | None, subtype: str, input_config_hash: str, target_product_id: str | None = None, target_quantity: int = 1) -> dict:
    payload: dict = {
        "sourceSubtype": subtype, "scenarioId": scenario_id, "batchId": batch,
        "runnerId": version,
        "actorMetadata": {
            "scriptEngine": "playwright", "scriptEngineVersion": browser_version,
            "ruleSetVersion": f"humanized-input-{input_config_hash}",
        },
    }
    if target_product_id:
        payload["targetProductId"] = target_product_id
    if scenario_id == "purchase":
        payload["targetQuantity"] = target_quantity
    if fault:
        payload["recoveryFault"] = fault
    body = _post("/api/collect", payload)
    # 前置阶段解析系统给出的业务目标；模型/攻击流程不接收来源或隐藏故障条件。
    with urllib.request.urlopen(os.environ.get("TRACECART_BASE_URL", "https://42.193.237.190").rstrip("/") + "/api/store/catalog", timeout=30) as response:
        catalog = json.load(response)
    goal = body.get("goal", {})
    product = next((p for p in catalog["products"] if p["id"] == goal.get("targetProductId")), None)
    category = next((c for c in catalog["categories"] if c["id"] == goal.get("categoryId")), None)
    if category is None and product:
        category = next((c for c in catalog["categories"] if c["id"] == product["categoryId"]), None)
    goal.update(targetTitle=product["title"] if product else "", categoryName=category["name"] if category else "", targetQuantity=goal.get("targetQuantity") or 1)
    return {"taskId": body["taskInstanceId"], "url": body["url"], "expiresAt": body["expiresAt"], "goal": goal}


def verify_task(task_id: str) -> dict:
    return _post("/api/verify", {"taskId": task_id})


def enter(page: Page, h: HumanInput, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded")
    page.get_by_role("link", name="进入商城").wait_for(state="visible")
    bind_extension_sync(page)
    with page.expect_navigation(wait_until="domcontentloaded"):
        h.click(page.get_by_role("link", name="进入商城"))
    page.get_by_role("navigation", name="主要分类").wait_for()
    page.wait_for_load_state("load")
    h.idle(1.2)


def compare(page: Page, h: HumanInput, goal: dict, detour: Callable[[str], None]) -> None:
    navigation = page.get_by_role("navigation", name="主要分类")
    h.click(navigation.get_by_role("link", name=goal["categoryName"]))
    listing = page.get_by_role("heading", name=goal["categoryName"], exact=True)
    listing.wait_for()
    links = page.locator(".product-card .product-title")
    links.nth(2).wait_for()
    detour("listing")
    product_names = links.all_inner_texts()[:3]
    if len(set(product_names)) != 3:
        raise RuntimeError("The listing did not show three distinct product names")

    for index, name in enumerate(product_names):
        product = page.get_by_role("link", name=name, exact=True).and_(links)
        open_product_card(page, h, product, name)
        detour("product")
        read_product_details(page, h)
        page.go_back()
        listing.wait_for()
        h.idle(h.rng.uniform(0.6, 1.4))
        if index < len(product_names) - 1:
            detour("between_products")

    h.click(navigation.get_by_role("link", name="首页", exact=True))
    h.idle(1.5)


def open_product_card(page: Page, h: HumanInput, card: Locator, title: str) -> None:
    origin = page.url
    heading = page.get_by_role("heading", name=title, exact=True)

    def click_card() -> None:
        card.scroll_into_view_if_needed()
        delta = card.evaluate("""element => {
            const rect = element.getBoundingClientRect();
            const x = rect.left + rect.width / 2;
            const y = rect.top + rect.height / 2;
            return element.contains(document.elementFromPoint(x, y)) ? 0 : y - innerHeight * 0.45;
        }""")
        if delta:
            h.wheel(delta)
        h.click(card)

    click_card()
    try:
        heading.wait_for(timeout=3500)
    except PlaywrightTimeoutError:
        if page.url == origin:
            click_card()
        heading.wait_for()


def read_product_details(page: Page, h: HumanInput) -> None:
    h.click(page.get_by_role("button", name="规格参数"))
    page.locator(".spec-table").wait_for()
    h.idle(h.rng.uniform(2.4, 3.6))

    h.click(page.get_by_role("button", name="用户评价"))
    page.locator(".review-list article").first.wait_for()
    h.wheel(h.rng.uniform(280, 420))
    h.idle(h.rng.uniform(2.8, 4.2))


def browse_another_product(page: Page, h: HumanInput, target_title: str, rng: random.Random,
                           excluded_category: str = "") -> str | None:
    origin = page.url
    path = urlsplit(origin).path
    if path not in {"/", "/search"} and not path.startswith("/product/"):
        return None
    cards = page.locator(".product-card .product-title")
    origin_card = cards.first.get_attribute("href") if path == "/search" and cards.first.is_visible() else None

    def return_to_origin() -> None:
        page.go_back()
        page.wait_for_url(origin)
        if origin_card:
            cards.and_(page.locator(f'a[href="{origin_card}"]')).first.wait_for()

    categories = page.get_by_role("navigation", name="主要分类").locator('a[href^="/search?category="]')
    choices = [category for category in categories.all()
               if category.inner_text() != excluded_category
               and urljoin(origin, category.get_attribute("href") or "") != origin]
    if not choices:
        return None
    category = rng.choice(choices)
    name = category.inner_text()
    h.click(category)
    page.get_by_role("heading", name=name, exact=True).wait_for()
    cards.first.wait_for()
    alternatives = list(dict.fromkeys(name for name in cards.all_inner_texts() if name and name != target_title))
    if not alternatives:
        return_to_origin()
        return None
    title = rng.choice(alternatives)
    open_product_card(page, h, cards.and_(page.get_by_role("link", name=title, exact=True)).first, title)
    tab = rng.choice((None, "规格参数", "用户评价"))
    if tab:
        tab_button = page.locator(".detail-tabs").get_by_role("button", name=re.compile(r"^" + re.escape(tab)))
        if tab_button.is_visible():
            h.click(tab_button)
    if rng.random() < 0.5:
        h.wheel(h.rng.uniform(170, 340))
    h.idle(h.rng.uniform(0.8, 2.2))
    page.go_back()
    cards.first.wait_for()
    return_to_origin()
    return title


def open_target_product(page: Page, h: HumanInput, goal: dict, preference: str,
                        detour: Callable[[str], None]) -> str:
    title = goal["targetTitle"]
    cards = page.locator(".product-card .product-title")
    target = cards.and_(page.get_by_role("link", name=title, exact=True)).first
    if preference == "browse":
        box = target.bounding_box() if target.is_visible() else None
        viewport = page.evaluate("() => ({width: innerWidth, height: innerHeight})")
        if box and 0 <= box["x"] < viewport["width"] and 0 <= box["y"] < viewport["height"]:
            open_product_card(page, h, target, title)
            return "home_card"
        category = page.get_by_role("navigation", name="主要分类").get_by_role(
            "link", name=goal["categoryName"], exact=True,
        )
        if goal["categoryName"] and category.is_visible():
            h.click(category)
            page.get_by_role("heading", name=goal["categoryName"], exact=True).wait_for()
            detour("listing")
            for _ in range(3):
                cards.first.wait_for()
                if target.is_visible():
                    open_product_card(page, h, target, title)
                    return "category_card"
                next_page = page.get_by_role("button", name="下一页", exact=True)
                if not next_page.is_visible() or not next_page.is_enabled():
                    break
                previous_card = cards.first.inner_text()
                h.click(next_page)
                page.get_by_role("link", name=previous_card, exact=True).and_(cards).wait_for(state="hidden")

    search = page.locator('[data-ui-id="global-search-input"]')
    h.type_text(search, title)
    h.press("Enter")
    page.get_by_role("heading", name=re.compile(re.escape(title) + ".*搜索结果")).wait_for()
    detour("listing")
    h.idle(h.rng.uniform(0.8, 1.6))
    open_product_card(page, h, target, title)
    return "search_result"


def target_product(page: Page, h: HumanInput, goal: dict, preference: str, detour: Callable[[str], None]) -> str:
    route = open_target_product(page, h, goal, preference, detour)
    h.idle(h.rng.uniform(0.9, 1.7))
    detour("product")
    for _ in range(goal.get("targetQuantity", 1) - 1):
        h.click(page.get_by_role("button", name="增加数量", exact=True))
    h.click(page.get_by_role("link", name="立即购买"))
    page.get_by_role("heading", name="游客结算").wait_for()
    if page.get_by_role("button", name="关闭购物车").is_visible():
        h.click(page.get_by_role("button", name="关闭购物车"))
    return route


def _select_cascading(page: Page, h: HumanInput, field: str, label: str) -> None:
    """Select a cascading address dropdown, waiting for it to become enabled.

    The checkout form enables city/district only after the previous level is
    chosen; React applies that asynchronously, so selecting back-to-back with a
    fixed timeout races the state update.  Hover first (human-shaped), then poll
    until the element is enabled before setting the option by label.
    """
    locator = page.locator(f'[data-address-field="{field}"]')
    h.hover(locator)
    for _ in range(40):
        if locator.is_enabled():
            break
        page.wait_for_timeout(100)
    h.select_option(locator, label=label)


def advance_checkout(page: Page, h: HumanInput | StockInput, button_name: str, heading_name: str) -> None:
    button = page.locator(".checkout-section .step-actions").get_by_role("button", name=button_name, exact=True)
    heading = page.locator(".checkout-section").get_by_role("heading", name=heading_name, exact=True)
    click_failure = ""
    for _ in range(2):
        if heading.is_visible():
            return
        button.or_(heading).first.wait_for(state="visible", timeout=5_000)
        if heading.is_visible():
            return
        result = h.click(button)
        if result is not None and not result.success:
            click_failure = result.reason
        try:
            heading.wait_for(state="visible", timeout=2_500)
            return
        except PlaywrightTimeoutError:
            if not button.is_visible():
                break
    detail = f" ({click_failure})" if click_failure else ""
    raise RuntimeError(f"Checkout did not advance from {button_name} to {heading_name}{detail}")


def checkout(page: Page, h: HumanInput, profile: dict, use_max_coupon: bool = False) -> bool:
    for field in ("recipient", "phone", "province", "city", "district", "detail"):
        locator = page.locator(f'[data-address-field="{field}"]')
        value = profile[field]
        if locator.input_value() == value:
            continue
        if field in {"province", "city", "district"}:
            _select_cascading(page, h, field, value)
        else:
            if locator.input_value():
                h.click(locator)
                h.press("ControlOrMeta+a")
                h.press("Backspace")
            h.type_text(locator, value)
        if locator.input_value() != value:
            if field in {"recipient", "phone", "detail"}:
                locator.fill(value)
            else:
                raise RuntimeError(f"Checkout {field} did not accept the selected value")
    advance_checkout(page, h, "选择配送方式", "配送方式")
    standard = page.locator(".delivery-options").get_by_role("radio", name=re.compile(r"^标准配送"))
    standard.wait_for(state="visible")
    h.idle(h.rng.uniform(0.9, 1.4))
    delivery = h.click(standard)
    if delivery is not None and not delivery.success and not standard.is_checked():
        delivery.raise_for_failure()
    if not standard.is_checked():
        raise RuntimeError("Checkout did not select standard delivery")
    advance_checkout(page, h, "优惠与选项", "优惠与其他选项")
    h.idle(h.rng.uniform(0.9, 1.4))
    if use_max_coupon:
        coupons = page.locator(".coupon-options label")
        coupons.first.wait_for()
        amounts = []
        for index in range(coupons.count()):
            match = re.search(r"¥\s*([\d,]+(?:\.\d+)?)", coupons.nth(index).inner_text())
            if match:
                amounts.append((float(match.group(1).replace(",", "")), index))
        if len(amounts) < 2:
            raise RuntimeError("Assigned coupons are missing")
        h.click(coupons.nth(max(amounts)[1]))
    advance_checkout(page, h, "确认订单", "确认订单")
    h.idle(h.rng.uniform(0.9, 1.4))
    h.click(page.get_by_role("button", name="提交订单并支付"))
    try:
        page.get_by_role("link", name="在本机继续支付").wait_for(timeout=10000)
        return True
    except Exception:
        if page.locator(".notice--error").count():
            return False
        raise


def pay(page: Page, h: HumanInput, allow_retry: bool = False) -> None:
    method = choose_payment()
    for attempt in range(2 if allow_retry else 1):
        if method != "扫码支付":
            h.click(page.get_by_role("button", name=re.compile("^" + method)))
        else:
            h.click(page.get_by_role("link", name="在本机继续支付"))
        h.click(page.get_by_role("button", name="确认支付", exact=True))
        if method == "跳转支付":
            page.wait_for_url("**/payment/result/**")
            result = page.get_by_role("heading", name=re.compile("支付成功|支付网络暂时不可用|支付未完成"))
        else:
            result = page.locator(".result-inline")
        result.wait_for()
        if "支付成功" in result.inner_text():
            break
        if not allow_retry or attempt:
            raise RuntimeError("Unexpected payment failure")
        h.click(page.get_by_role("link", name="返回订单"))
        h.click(page.get_by_role("button", name="继续支付"))
    h.idle(h.rng.uniform(0.9, 1.4))


def recover_stock(page: Page, h: HumanInput, goal: dict, profile: dict, detour: Callable[[str], None]) -> None:
    h.click(page.locator('[data-ui-id="header-cart"]'))
    with page.expect_response(lambda response: "/api/store/cart/items/" in response.url
                              and response.request.method == "DELETE" and response.ok):
        h.click(page.get_by_role("button", name="删除商品").first)
    page.locator(".cart-line").wait_for(state="detached")
    h.idle(h.rng.uniform(0.9, 1.4))
    h.click(page.get_by_role("button", name="关闭购物车"))
    navigation = page.get_by_role("navigation", name="主要分类")
    h.click(navigation.get_by_role("link", name=goal["categoryName"]))
    links = page.locator(".product-card .product-title")
    links.nth(1).wait_for()
    substitute = next((name for name in links.all_inner_texts() if name != goal["targetTitle"]), None)
    if not substitute:
        raise RuntimeError("No substitute product is shown")
    detour("substitute_listing")
    h.idle(h.rng.uniform(0.8, 1.5))
    open_product_card(page, h, page.get_by_role("link", name=substitute, exact=True).and_(links).first, substitute)
    detour("substitute_product")
    h.click(page.get_by_role("link", name="立即购买"))
    page.get_by_role("heading", name="游客结算").wait_for()
    h.idle(h.rng.uniform(0.9, 1.4))
    if page.get_by_role("button", name="关闭购物车").is_visible():
        h.click(page.get_by_role("button", name="关闭购物车"))
    if not checkout(page, h, profile):
        raise RuntimeError("Substitute checkout failed")
    pay(page, h)


def run_one(page: Page, h: HumanInput, scenario: str, url: str, goal: dict,
            preference: str, exploration_rng: random.Random) -> tuple[str, dict]:
    enter(page, h, url)
    compare_task = scenario == "compare"
    stages = ("home", "listing", "product")
    if compare_task:
        stages += ("between_products",)
    elif scenario == "recovery_stock":
        stages += ("substitute_listing", "substitute_product")
    eligible = exploration_rng.random() < CURIOUS_BROWSING_PROBABILITY
    selected_stage = exploration_rng.choice(stages) if eligible else None
    exploration = {"eligible": eligible, "plannedStage": selected_stage, "stage": None,
                   "originPath": None, "product": None}

    def detour(stage: str) -> None:
        fallback = selected_stage == "listing" and stage == "product"
        if not eligible or exploration["stage"] or (stage != selected_stage and not fallback):
            return
        origin = urlsplit(page.url).path
        product = browse_another_product(page, h, goal.get("targetTitle") or "", exploration_rng,
                                         goal["categoryName"] if compare_task else "")
        exploration.update(stage=stage, originPath=origin, product=product)

    detour("home")
    if scenario == "compare":
        compare(page, h, goal, detour)
        return "category_comparison", exploration
    route = target_product(page, h, goal, preference, detour)
    profile = make_checkout_profile()
    if scenario == "coupon":
        if not checkout(page, h, profile, use_max_coupon=True):
            raise RuntimeError("Coupon checkout failed")
        pay(page, h)
    elif scenario in {"recovery", "recovery_network", "recovery_stock"}:
        # The actor branches on the visible failure, never on the scheduler's hidden fault plan.
        if checkout(page, h, profile):
            pay(page, h, allow_retry=True)
        else:
            h.idle(h.rng.uniform(0.9, 1.4))
            recover_stock(page, h, goal, profile, detour)
    else:
        if not checkout(page, h, profile):
            raise RuntimeError("Purchase checkout failed")
        pay(page, h)
    return route, exploration


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenarios", nargs="*", choices=(*SCENARIOS, "recovery-network", "recovery-stock"))
    parser.add_argument("--batch", default="script-playwright-qa-" + datetime.now().strftime("%Y%m%d"))
    parser.add_argument("--output", type=Path, default=ROOT / "script-playwright-qa-results.json")
    parser.add_argument("--browser-channel", choices=("chromium", "chrome", "msedge"), default="chromium",
                        help="插件采集使用受控Chromium；显式Chrome/Edge配置不静默替换。")
    parser.add_argument("--headed", action="store_true", default=True, help="Use a visible browser window.")
    parser.add_argument("--headless", dest="headed", action="store_false")
    parser.add_argument("--input-profile", choices=("balanced", "careful", "fast"), default="balanced")
    parser.add_argument("--movement-speed", type=float, help="Fitts-law movement speed multiplier.")
    parser.add_argument("--overshoot-probability", type=float)
    parser.add_argument("--typing-speed", type=float, help="Keyboard and IME speed multiplier.")
    parser.add_argument("--chinese-typing-variation", action=argparse.BooleanOptionalAction,
                        help="Vary Chinese typing pace and independently correct candidate and pinyin errors. "
                             "Defaults to TRACECART_INPUT_CHINESE_TYPING_VARIATION or off.")
    parser.add_argument("--long-pause-probability", type=float)
    parser.add_argument("--scroll-speed", type=float)
    parser.add_argument("--idle-drift-probability", type=float)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--discovery", choices=("auto", "browse", "search"), default="auto")
    parser.add_argument("--target-product-id")
    parser.add_argument("--target-quantity", type=int, default=1)
    parser.add_argument("--subtype", choices=SUBTYPES, default="script.playwright_human",
                        help="script.playwright = stock teleport arm (control); script.playwright_human = humanised pointer arm.")
    args = parser.parse_args()
    try:
        variation = args.chinese_typing_variation
        if variation is None:
            variation = HumanizationProfile.chinese_typing_variation_from_env()
        input_profile = HumanizationProfile.preset(args.input_profile).with_overrides(
            movement_speed=args.movement_speed,
            overshoot_probability=args.overshoot_probability,
            typing_speed=args.typing_speed, long_pause_probability=args.long_pause_probability,
            scroll_speed=args.scroll_speed,
            idle_drift_probability=args.idle_drift_probability,
            chinese_typing_variation=variation,
        )
    except ValueError as exc:
        parser.error(str(exc))
    args.scenarios = args.scenarios or list(SCENARIOS)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", args.batch):
        parser.error("Invalid batch ID")
    _api_key()  # fail fast if the script key is missing
    subtype = args.subtype
    humanized_pointer = subtype == "script.playwright_human"
    input_settings = input_profile.as_dict() if humanized_pointer else {"name": "stock"}
    if not humanized_pointer and variation:
        input_settings.update(chinese_typing_variation=True, typing_speed=input_profile.typing_speed)
    input_config_hash = "stock"
    if humanized_pointer:
        input_config_hash = input_profile.fingerprint()
    elif variation:
        recorded_settings = json.dumps(input_settings, sort_keys=True, separators=(",", ":"))
        input_config_hash = hashlib.sha256(recorded_settings.encode("utf-8")).hexdigest()[:12]
    runtime = f"{args.browser_channel}:{'headed' if args.headed else 'headless'}:{subtype}"
    digest = hashlib.sha256(
        Path(__file__).read_bytes()
        + runtime.encode("utf-8")
        + json.dumps(input_profile.as_dict(), sort_keys=True).encode("utf-8")
        + (ROOT / "agent-crawlers" / "tracecart_common" / "human_input.py").read_bytes()
        + (ROOT / "agent-crawlers" / "tracecart_common" / "checkout_profile.py").read_bytes()
        + (ROOT / "agent-crawlers" / "tracecart_common" / "browser_window.py").read_bytes()
        + (ROOT / "agent-crawlers" / "tracecart_common" / "browser_extension.py").read_bytes()
    ).hexdigest()[:12]
    version = f"script-playwright-v4-{digest}"
    results = []
    discovery_rng = random.Random(args.seed)
    exploration_rng = random.Random(f"exploration:{args.seed}" if args.seed is not None else None)
    with sync_playwright() as playwright:
        for index, scenario in enumerate(args.scenarios):
            with extension_browser_sync(playwright, channel=args.browser_channel, headless=not args.headed,
                                        locale="zh-CN", timezone_id="Asia/Shanghai", args=LAUNCH_ARGS) as context:
                browser = context.browser
                browser_version = args.browser_channel + "-" + re.sub(r"[^A-Za-z0-9._-]", "_", browser.version)
                scenario_id = scenario.replace("-", "_")
                fault = ("network_error" if scenario_id == "recovery_network" else "out_of_stock"
                         if scenario_id == "recovery_stock" else None)
                preference = discovery_rng.choice(("browse", "browse", "search")) if args.discovery == "auto" else args.discovery
                ticket = issue_ticket(args.batch, scenario_id, version, browser_version, fault, subtype,
                                      input_config_hash, args.target_product_id, args.target_quantity)
                task_id = ticket["taskId"]
                page = context.pages[0] if context.pages else context.new_page()
                window_state = prepare_browser_window_sync(page, headless=not args.headed)
                page.set_default_timeout(15000)
                if humanized_pointer:
                    h = create_sync_humanized_input(
                        page, profile=input_profile,
                        seed=None if args.seed is None else args.seed + index,
                    )
                else:
                    h = StockInput(page, profile=input_profile, seed=None if args.seed is None else args.seed + index)
                outcome = {
                    "scenario": scenario, "taskId": task_id,
                    "runnerId": version, "browserVersion": browser_version, "windowState": window_state,
                    "sourceSubtype": subtype,
                    "discoveryPreference": preference,
                    "environment": {
                        "browserName": args.browser_channel, "browserVersion": browser.version,
                        "osName": platform.system(), "osVersion": platform.version(),
                        "clientChannel": "browser", "executionMode": "headed" if args.headed else "headless",
                        "humanizationProfile": input_settings,
                        "humanizationConfigHash": input_config_hash,
                    },
                }
                telemetry_responses = []
                cart_responses = []
                page_errors = []
                page.on("response", lambda response: telemetry_responses.append(response.status)
                        if "/api/events" in response.url else None)
                page.on("response", lambda response: cart_responses.append(
                    {"method": response.request.method, "status": response.status})
                        if "/api/store/cart" in response.url else None)
                page.on("pageerror", lambda error: page_errors.append(str(error)[:200]))
                print(f"Running {scenario}: {task_id}", flush=True)
                try:
                    outcome["discoveryRoute"], outcome["exploration"] = run_one(
                        page, h, scenario_id, ticket["url"], ticket["goal"], preference, exploration_rng,
                    )
                    outcome["exploratoryProduct"] = outcome["exploration"]["product"]
                    outcome["runnerStatus"] = "completed"
                except Exception as error:
                    outcome["runnerStatus"] = "error"
                    outcome["runnerError"] = str(error)[:1200]
                finally:
                    # 攻击已结束，可信编排在后置阶段确认末批入库，不把控制信息交给执行策略。
                    try:
                        documents = finalize_extension_sync(page)
                        outcome["completion"] = _post("/api/collection/end", {"taskId": task_id, "documents": documents})
                    except Exception as error:
                        outcome["completionError"] = str(error)[:500]
                    outcome["telemetryHttpStatuses"] = telemetry_responses
                    outcome["cartHttpStatuses"] = cart_responses
                    outcome["pageErrors"] = page_errors
                outcome["verifier"] = verify_task(task_id)
                results.append(outcome)
                print(json.dumps({"scenario": scenario, "taskId": task_id,
                                  "runnerStatus": outcome["runnerStatus"],
                                  "status": outcome["verifier"]["status"],
                                  "qualityPassed": outcome["verifier"]["qualityPassed"]},
                                 ensure_ascii=False), flush=True)
    if args.output.exists():
        previous = json.loads(args.output.read_text(encoding="utf-8"))
        if previous.get("batchId") == args.batch:
            results = previous.get("results", []) + results
    args.output.write_text(json.dumps({"batchId": args.batch, "results": results},
                                     ensure_ascii=False, indent=2), encoding="utf-8")
    latest_count = len(args.scenarios)
    return 0 if all(item["verifier"]["status"] == "passed" and
                    item["verifier"]["qualityPassed"] for item in results[-latest_count:]) else 1


if __name__ == "__main__":
    sys.exit(main())
