#!/usr/bin/env python3
"""Offline tests for rotate.py + seed proxy handling:
python3 -m unittest test_rotate test_sync -v"""

import json
import os
import tempfile
import time
import unittest

import rotate
from seed_artex import build_payloads, plan


def make_ctx(**over):
    cfg = dict(rotate.DEFAULTS)
    cfg.update(over)
    return rotate.Ctx(cfg, tempfile.mkdtemp(prefix="artex-op-test."), False, "http://127.0.0.1:8787")


class TestClassify(unittest.TestCase):
    def test_noop_wins_over_rotate(self):
        # Both a noop phrase and a rotate phrase present: noop checked first.
        # (OP's default noop list has "context length", not "context limit".)
        ctx = make_ctx()
        self.assertEqual(rotate.classify(ctx, "context length exceeded; limit reached"), "noop")

    def test_rotate_and_ask_and_none(self):
        ctx = make_ctx()
        self.assertEqual(rotate.classify(ctx, "Free usage limit reached"), "rotate")
        self.assertEqual(rotate.classify(ctx, "provider.free-limit"), "rotate")
        self.assertEqual(rotate.classify(ctx, "HTTP 429 rate limit exceeded"), "ask")
        self.assertEqual(rotate.classify(ctx, "compaction complete"), "noop")
        self.assertIsNone(rotate.classify(ctx, "request completed ok"))

    def test_custom_patterns(self):
        ctx = make_ctx(PAT_ROTATE="banana", PAT_ASK="", PAT_NOOP="")
        self.assertEqual(rotate.classify(ctx, "banana split"), "rotate")
        self.assertIsNone(rotate.classify(ctx, "free usage limit"))


class TestParseHelpers(unittest.TestCase):
    def test_parse_trace(self):
        self.assertEqual(rotate.parse_trace("ip=1.2.3.4\nloc=NL\nwarp=on\n"),
                         ("1.2.3.4", "NL", "on"))
        self.assertEqual(rotate.parse_trace("nothing here"), ("", "", ""))

    def test_proxy_candidates(self):
        got = rotate.proxy_candidates("a 9.9.9.9:8080 b 9.9.9.9:8080 c 8.8.8.8:3128 d junk")
        self.assertEqual(sorted(set(got)), ["8.8.8.8:3128", "9.9.9.9:8080"])


class TestGate(unittest.TestCase):
    def test_gate_max_and_window_pruning(self):
        ctx = make_ctx(ROTATE_GATE_MAX="2", ROTATE_GATE_WINDOW="60")
        now = int(time.time())
        with open(ctx.rot_hist, "w") as f:
            f.write(f"{now - 3600}\n{now}\n")  # one expired, one live
        self.assertTrue(rotate.gate_consume(ctx))   # live count 1 -> allowed, now 2
        self.assertFalse(rotate.gate_consume(ctx))  # at max -> refused
        self.assertEqual(rotate.gate_count(ctx), 2)


class TestProbeClassify(unittest.TestCase):
    def test_classes(self):
        ctx = make_ctx()
        self.assertEqual(rotate.classify_probe(
            ctx, '{"error":{"type":"FreeUsageLimitError","message":"Free usage limit reached"}}', "429"), 1)
        self.assertEqual(rotate.classify_probe(
            ctx, '{"error":{"type":"FreeLimitGoActiveError"}}', "429"), 1)
        self.assertEqual(rotate.classify_probe(ctx, '{"choices":[]}', "200"), 0)
        self.assertEqual(rotate.classify_probe(ctx, 'model is unavailable', "400"), 2)
        self.assertEqual(rotate.classify_probe(ctx, 'context length exceeded', "400"), 2)


class TestProbeModels(unittest.TestCase):
    def test_fallback_and_order(self):
        ctx = make_ctx(FREE_MODELS_FILE="/nonexistent.json")
        self.assertEqual(rotate.probe_models(ctx), ["big-pickle"])
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"models": [
                {"id": "zzz-free", "artex_format": "openai"},
                {"id": "muse-ember-1.1-free", "artex_format": "openai-responses"},
                {"id": "big-pickle", "artex_format": "openai"},
            ]}, f)
            path = f.name
        ctx = make_ctx(FREE_MODELS_FILE=path)
        self.assertEqual(rotate.probe_models(ctx), ["big-pickle", "zzz-free"])


def payload(model="big-pickle", proxy=""):
    return build_payloads(
        [{"id": model, "artex_format": "openai",
          "art_base_url": "https://opencode.ai/inference/openai/v1", "context": 200000}],
        "public", proxy=proxy)[0]


def existing_dto(proxy_set=False, proxy=""):
    return {"id": "3", "name": "oc-free/big-pickle", "format": "openai",
            "base_url": "https://opencode.ai/inference/openai/v1", "model": "big-pickle",
            "context_window_k": 200, "streaming": True, "session_header_mode": "auto",
            "session_recovery_mode": "off", "prompt_cache_key_mode": "off",
            "is_default": False, "pool_exclude": False, "priority": 1,
            "rate_per_second": 0, "rate_per_minute": 0,
            "proxy": proxy, "proxy_set": proxy_set}


class TestSeedProxyPlan(unittest.TestCase):
    def test_payload_carries_proxy(self):
        self.assertEqual(payload(proxy="http://127.0.0.1:40000")["proxy"], "http://127.0.0.1:40000")
        self.assertEqual(payload()["proxy"], "")

    def test_both_set_is_not_a_diff(self):
        # DTO proxy is masked; a different set proxy is rotate.py's job.
        ex = [existing_dto(proxy_set=True, proxy="__masked__")]
        creates, updates, excludes, unchanged = plan(ex, [payload(proxy="http://127.0.0.1:40000")])
        self.assertEqual(updates, [])
        self.assertEqual(len(unchanged), 1)

    def test_presence_change_is_a_diff(self):
        ex = [existing_dto()]
        _c, updates, _e, _u = plan(ex, [payload(proxy="http://127.0.0.1:40000")])
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["id"], 3)
        ex2 = [existing_dto(proxy_set=True, proxy="__masked__")]
        _c, updates2, _e, _u = plan(ex2, [payload()])
        self.assertEqual(len(updates2), 1)


if __name__ == "__main__":
    unittest.main()
