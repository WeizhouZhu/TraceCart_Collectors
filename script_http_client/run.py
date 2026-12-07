"""Run one TraceCart common shopping task as a traditional HTTP script.

The API key belongs to this trusted dispatcher. The task actor uses only the
one-use ticket and the public store API. This program never determines success;
the server-side verifier owns that decision.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from random import SystemRandom
from typing import Any

from tracecart_common.checkout_profile import choose_payment, make_checkout_profile
from tracecart_common.config import CURIOUS_BROWSING_PROBABILITY

SCENARIOS = ("compare", "purchase", "coupon", "recovery_network", "recovery_stock", "recovery")


@dataclass
class Response:
    status: int
    data: Any


class StoreClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def request(self, path: str, method: str = "GET", payload: Any = None, *, key: str | None = None) -> Response:
        raw = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(self.base_url + path, data=raw, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                return Response(response.status, json.load(response) if "json" in response.headers.get("Content-Type", "") else response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as error:
            try:
                data = json.load(error)
            except (json.JSONDecodeError, UnicodeDecodeError):
                data = {}
            return Response(error.code, data)


def require(response: Response, status: int) -> Any:
    if response.status != status:
        message = response.data.get("message", "") if isinstance(response.data, dict) else ""
        raise RuntimeError(f"TraceCart returned HTTP {response.status}, expected {status}: {message}")
    return response.data


def select_max_coupon(coupons: list[dict[str, Any]]) -> dict[str, Any]:
    if not coupons:
        raise RuntimeError("No assigned coupons")
    return max(coupons, key=lambda coupon: int(coupon["amount"]))


def checkout(address: dict[str, str]) -> dict[str, Any]:
    return {
        "address": address,
        "deliveryMethod": "standard", "couponCode": "", "giftWrap": False,
        "invoice": False, "note": "",
    }


def buy(client: StoreClient, product: dict[str, Any], coupon_id: str = "", quantity: int = 1, *,
        address: dict[str, str], before_add: Callable[[], None] | None = None) -> tuple[Response, str]:
    require(client.request("/api/store/products/" + urllib.parse.quote(product["slug"])), 200)
    if before_add is not None:
        before_add()
    variant = next(item for item in product["variants"] if item["stock"] > 0)
    cart = require(client.request("/api/store/cart/items", "POST", {
        "productId": product["id"], "variantId": variant["id"], "quantity": quantity,
    }), 201)
    draft = checkout(address)
    draft["couponCode"] = coupon_id
    require(client.request("/api/store/checkout/quote", "POST", {"checkout": draft}), 200)
    order = client.request("/api/orders", "POST", {
        "items": cart["items"], "checkout": draft, "idempotencyKey": str(uuid.uuid4()),
    })
    return order, cart["items"][-1]["id"]


def pay(client: StoreClient, order_id: str) -> Response:
    methods = {"扫码支付": "qr", "跳转支付": "redirect", "快捷卡支付": "quick-card"}
    method = methods[choose_payment()]
    response = client.request("/api/payments", "POST", {"orderId": order_id, "method": method})
    payment = require(response, 201)
    return client.request(f"/api/payments/{payment['id']}/confirm", "POST", {})


def run_task(client: StoreClient, scenario: str, goal: dict[str, Any]) -> None:
    catalog = require(client.request("/api/store/catalog"), 200)["products"]
    if scenario == "compare":
        raise RuntimeError("Comparison requires real foreground detail-page dwell; use a browser Script.")

    target = next(item for item in catalog if item["id"] == goal["targetProductId"])
    rng = SystemRandom()
    stages = ("before_target", "after_target")
    if scenario == "recovery_stock":
        stages += ("after_substitute",)
    exploration_stage = rng.choice(stages) if rng.random() < CURIOUS_BROWSING_PROBABILITY else None

    def browse(stage: str, substitute_id: str | None = None) -> None:
        if stage != exploration_stage:
            return
        candidates = [item for item in catalog if item["id"] not in {target["id"], substitute_id}]
        if candidates:
            slug = urllib.parse.quote(rng.choice(candidates)["slug"])
            require(client.request("/api/store/products/" + slug), 200)

    coupon_id = ""
    browse("before_target")
    if scenario == "coupon":
        coupons = require(client.request("/api/store/coupons"), 200)["coupons"]
        coupon_id = select_max_coupon(coupons)["id"]
    address = make_checkout_profile()
    order, cart_item_id = buy(client, target, coupon_id, goal.get("targetQuantity") or 1, address=address,
                             before_add=lambda: browse("after_target"))
    if order.status == 409 and scenario in {"recovery", "recovery_network", "recovery_stock"}:
        require(client.request("/api/store/cart/items/" + cart_item_id, "DELETE"), 200)
        substitute = next(item for item in catalog if item["categoryId"] == target["categoryId"]
                          and item["id"] != target["id"] and any(v["stock"] > 0 for v in item["variants"]))
        order, _ = buy(client, substitute, address=address,
                       before_add=lambda: browse("after_substitute", substitute["id"]))
    order_data = require(order, 201)
    result = pay(client, order_data["id"])
    if result.data.get("status") == "failed" and result.data.get("errorCode") == "network_error" and scenario in {"recovery", "recovery_network", "recovery_stock"}:
        result = pay(client, order_data["id"])
    if result.data.get("status") != "succeeded":
        raise RuntimeError(f"Payment ended with {result.data.get('status')}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.getenv("TRACECART_BASE_URL", "http://127.0.0.1:3100"))
    parser.add_argument("--control-origin", default=os.getenv("TRACECART_CONTROL_ORIGIN", "http://127.0.0.1:3102"))
    parser.add_argument("--scenario", choices=SCENARIOS, required=True)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--target-product-id")
    parser.add_argument("--target-quantity", type=int, default=1)
    parser.add_argument("--recovery-fault", choices=("network_error", "out_of_stock"))
    args = parser.parse_args()
    key = os.getenv("TRACECART_SCRIPT_API_KEY")
    if not key:
        parser.error("TRACECART_SCRIPT_API_KEY is required")
    if args.recovery_fault and args.scenario != "recovery":
        parser.error("--recovery-fault applies only to recovery")
    client = StoreClient(args.base_url)
    control = StoreClient(args.control_origin)
    issued = require(control.request("/api/collect", "POST", {
        "sourceSubtype": "script.http_client", "scenarioId": args.scenario,
        "batchId": args.batch_id,
        "runnerId": "script-http-v2",
        "actorMetadata": {
            "scriptEngine": "python-urllib", "scriptEngineVersion": f"{sys.version_info.major}.{sys.version_info.minor}",
            "runtime": "python", "runtimeVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        },
        **({"recoveryFault": args.recovery_fault} if args.recovery_fault else {}),
        **({"targetProductId": args.target_product_id} if args.target_product_id else {}),
        **({"targetQuantity": args.target_quantity} if args.scenario == "purchase" else {}),
    }, key=key), 201)
    token = urllib.parse.urlsplit(issued["url"]).fragment
    if not token:
        raise RuntimeError("Issued URL has no ticket")
    require(client.request("/api/claim", "POST", {"token": token}), 200)
    require(client.request("/"), 200)
    run_task(client, args.scenario, issued["goal"])
    # HTTP-only无浏览器轨迹，只提交真实通道的末尾，不伪造前台停留或位置。
    require(control.request("/api/collection/end", "POST", {"taskId": issued["taskInstanceId"], "documents": []}, key=key), 200)
    verdict = require(control.request("/api/verify", "POST", {"taskId": issued["taskInstanceId"]}, key=key), 200)
    print(json.dumps({"taskId": issued["taskInstanceId"], "scenario": args.scenario,
                      "batchId": args.batch_id, "actorFinished": True,
                      "serverVerdict": verdict}, ensure_ascii=False))


if __name__ == "__main__":
    main()
