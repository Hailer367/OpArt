#!/usr/bin/env python3
"""Offline tests: python3 -m unittest test_sync -v"""

import unittest

from seed_artex import build_payloads, context_window_k, plan
from sync_free_models import cost_is_zero, reconcile


def gw(mid, price_in=0, price_out=0, api="chat-completions", tools=True,
       ctx=200000, typ="chat"):
    return {
        "id": mid, "type": typ, "name": mid,
        "recommended_api": api,
        "capabilities": {"tools": {"supported": tools}},
        "limit": {"context": ctx, "output": 32000},
        "cost": {"text": {"input": {"price": price_in}, "output": {"price": price_out}}},
    }


def md(price_in=0, price_out=0, status=None):
    m = {"cost": {"text": {"input": {"price": price_in}, "output": {"price": price_out}}}}
    if status:
        m["status"] = status
    return m


class TestCostIsZero(unittest.TestCase):
    def test_v2_shape(self):
        self.assertTrue(cost_is_zero({"text": {"input": {"price": 0}, "output": {"price": 0}}}))
        self.assertFalse(cost_is_zero({"text": {"input": {"price": 0.14}, "output": {"price": 0}}}))

    def test_v1_flat_shape(self):
        self.assertTrue(cost_is_zero({"input": 0, "output": 0}))

    def test_missing_is_not_free(self):
        self.assertFalse(cost_is_zero(None))
        self.assertFalse(cost_is_zero({}))
        self.assertFalse(cost_is_zero({"text": {"input": {}}}))


class TestReconcile(unittest.TestCase):
    def test_deprecated_free_excluded(self):
        usable, excluded, _ = reconcile([gw("old-free")], {"old-free": md(status="deprecated")})
        self.assertEqual(usable, [])
        self.assertEqual(excluded["deprecated_in_catalog"], ["old-free"])

    def test_paid_excluded(self):
        usable, excluded, _ = reconcile([gw("paid", price_in=1)], {"paid": md(1, 1)})
        self.assertEqual(usable, [])
        self.assertEqual(excluded["paid"], ["paid"])

    def test_free_but_not_offered_anymore(self):
        # In the catalog at $0, but the live gateway no longer lists it.
        usable, _, not_offered = reconcile([gw("current")],
                                           {"current": md(), "gone-free": md()})
        self.assertEqual([u["id"] for u in usable], ["current"])
        self.assertEqual(not_offered, ["gone-free"])

    def test_price_disagreement_fail_closed(self):
        usable, excluded, _ = reconcile([gw("sneaky")], {"sneaky": md(0.5, 0.5)})
        self.assertEqual(usable, [])
        self.assertEqual(excluded["price_disagreement"], ["sneaky"])

    def test_gateway_free_missing_from_catalog_fail_closed(self):
        usable, excluded, _ = reconcile([gw("brand-new")], {})
        self.assertEqual(usable, [])
        self.assertEqual(excluded["free_at_gateway_not_in_catalog"], ["brand-new"])

    def test_no_tools_and_unsupported_api_excluded(self):
        models = [gw("no-tools", tools=False),
                  gw("decision", api="systemone"),
                  gw("fine")]
        mdmap = {m["id"]: md() for m in models}
        usable, excluded, _ = reconcile(models, mdmap)
        self.assertEqual([u["id"] for u in usable], ["fine"])
        self.assertIn("no-tools", excluded["not_chat_or_no_tools"])
        self.assertIn("decision", excluded["unsupported_api"])

    def test_api_format_mapping(self):
        models = [gw("c", api="chat-completions"), gw("r", api="responses"),
                  gw("m", api="messages")]
        mdmap = {m["id"]: md() for m in models}
        usable, _, _ = reconcile(models, mdmap)
        by_id = {u["id"]: u for u in usable}
        self.assertEqual(by_id["c"]["artex_format"], "openai")
        self.assertEqual(by_id["r"]["artex_format"], "openai-responses")
        self.assertEqual(by_id["m"]["artex_format"], "anthropic")
        self.assertTrue(by_id["m"]["art_base_url"].endswith("/inference/anthropic"))

    def test_degraded_without_catalog(self):
        usable, _, _ = reconcile([gw("x")], None)
        self.assertEqual([u["id"] for u in usable], ["x"])


class TestSeed(unittest.TestCase):
    def test_context_k_capped_at_1000(self):
        self.assertEqual(context_window_k({"context": 200000}), 200)
        self.assertEqual(context_window_k({"context": 4194304}), 1000)
        self.assertEqual(context_window_k({"context": None}), 0)

    def test_payloads_have_session_auto(self):
        models = [{"id": "big-pickle", "artex_format": "openai",
                   "art_base_url": "https://opencode.ai/inference/openai/v1",
                   "context": 200000}]
        [p] = build_payloads(models, "public")
        self.assertEqual(p["name"], "oc-free/big-pickle")
        self.assertEqual(p["session_header_mode"], "auto")
        self.assertEqual(p["api_key"], "public")

    def test_plan_pools_out_removed_and_ignores_foreign(self):
        existing = [
            {"id": "7", "name": "oc-free/gone", "format": "openai", "model": "gone",
             "base_url": "https://opencode.ai/inference/openai/v1", "context_window_k": 200,
             "streaming": True, "session_header_mode": "auto", "pool_exclude": False,
             "priority": 5, "rate_per_second": 0, "rate_per_minute": 0},
            {"id": "9", "name": "my-ollama", "format": "ollama", "model": "llama",
             "pool_exclude": False},
        ]
        creates, updates, excludes, _ = plan(existing, [])
        self.assertEqual(creates, [])
        self.assertEqual([e["id"] for e in excludes], [7])  # numeric id, pool flipped
        self.assertTrue(excludes[0]["pool_exclude"])


if __name__ == "__main__":
    unittest.main()
