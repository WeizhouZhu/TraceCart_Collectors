import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from script_http_client import run as http
from script_playwright.run import browse_another_product, open_product_card


class BrowsingTimingTests(unittest.TestCase):
    def test_product_click_retries_only_if_navigation_has_not_started(self):
        for navigated in (False, True):
            with self.subTest(navigated=navigated):
                page = Mock(url="https://shop.test/search")
                heading = page.get_by_role.return_value

                def first_wait(**kwargs):
                    if kwargs:
                        if navigated:
                            page.url = "https://shop.test/product/target"
                        raise PlaywrightTimeoutError("product heading not visible yet")

                heading.wait_for.side_effect = first_wait
                pointer, card = Mock(), Mock()
                card.evaluate.return_value = -350
                open_product_card(page, pointer, card, "目标商品")
                self.assertEqual(pointer.click.call_count, 1 if navigated else 2)
                self.assertEqual(pointer.wheel.call_count, pointer.click.call_count)
                self.assertEqual(heading.wait_for.call_count, 2)

    def test_script_refuses_detours_after_product_selection(self):
        for path in ("/cart", "/checkout", "/orders", "/order/token", "/payment/confirm/id"):
            with self.subTest(path=path):
                page = Mock(url=f"https://shop.test{path}")
                pointer = Mock()
                self.assertIsNone(browse_another_product(page, pointer, "目标商品", Mock()))
                self.assertEqual(page.mock_calls, [])
                self.assertEqual(pointer.mock_calls, [])

    def test_http_detour_after_product_detail_precedes_add_to_cart(self):
        products = [
            {"id": "target", "slug": "target", "variants": [{"id": "v", "stock": 1}]},
            {"id": "other", "slug": "other"},
        ]
        client = Mock()
        client.request.side_effect = [
            http.Response(200, {"products": products}),
            http.Response(200, {}), http.Response(200, {}),
            http.Response(201, {"items": [{"id": "cart-line"}]}), http.Response(200, {}),
            http.Response(201, {"id": "order"}),
        ]
        rng = Mock()
        rng.random.return_value = 0.19
        rng.choice.side_effect = ["after_target", products[1]]
        with (patch.object(http, "SystemRandom", return_value=rng),
              patch.object(http, "make_checkout_profile", return_value={"detail": "虚构街道10号"}),
              patch.object(http, "pay", return_value=http.Response(200, {"status": "succeeded"}))):
            http.run_task(client, "purchase", {"targetProductId": "target"})
        self.assertEqual([call.args[0] for call in client.request.call_args_list], [
            "/api/store/catalog", "/api/store/products/target", "/api/store/products/other",
            "/api/store/cart/items", "/api/store/checkout/quote", "/api/orders",
        ])

    def test_http_stock_recovery_keeps_the_assigned_address(self):
        client = Mock()
        products = [
            {"id": "target", "categoryId": "same", "variants": [{"stock": 1}]},
            {"id": "substitute", "categoryId": "same", "variants": [{"stock": 1}]},
        ]
        client.request.side_effect = [http.Response(200, {"products": products}), http.Response(200, {})]
        address = {"detail": "虚构街道10号"}
        with (patch.object(http, "make_checkout_profile", return_value=address) as profile,
              patch.object(http, "buy", side_effect=[(http.Response(409, {}), "line"),
                                                    (http.Response(201, {"id": "order"}), "replacement")]) as buy,
              patch.object(http, "pay", return_value=http.Response(200, {"status": "succeeded"}))):
            http.run_task(client, "recovery_stock", {"targetProductId": "target"})
        profile.assert_called_once_with()
        self.assertEqual([call.kwargs["address"] for call in buy.call_args_list], [address, address])
