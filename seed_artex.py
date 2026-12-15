#!/usr/bin/env python3
"""Seed ARTEX LLM profiles from free_models.json (built by sync_free_models.py).

Creates/updates one ARTEX profile per currently-free opencode model, named
``oc-free/<model-id>``. Profiles for models that stopped being free are not
deleted — they are excluded from the failover pool (``pool_exclude=true``),
which is reversible and never destroys operator data. Profiles not named
``oc-free/*`` are never touched.

Key ARTEX settings applied to every profile:
  session_header_mode=auto   -> makes ARTEX send the mandatory
                                x-opencode-session header (llmpolicy resolves
                                it for opencode.ai/inference paths). Profile
                                defaults are "off", and without the header the
                                gateway answers 400 MissingSessionID.
  context_window_k           -> the model's real context (capped at ARTEX's
                                1000K max), so compaction is sized correctly.
  streaming=true             -> SSE wire protocol.

Usage:
  OPENCODE_API_KEY=... ARTEX_URL=http://127.0.0.1:8787 ARTEX_TOKEN=<jwt> \
      python3 seed_artex.py --apply
Without --apply it prints the plan (create/update/unchanged/pool-exclude)
and the payloads with --show-payloads. API key sent to ARTEX is
$OPENCODE_API_KEY, or the literal "public" (what opencode itself uses when
signed out) when unset.
"""

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request

NAME_PREFIX = "oc-free/"

# Planner-grade models first in the failover chain; everything else ranks by
# context size, then id, so ordering is deterministic across runs.
PREFERRED = {"big-pickle": 100, "muse-ember-1.1-free": 90, "subq-savant-1.4-free": 85}


def priority_order(models):
    return sorted(models, key=lambda e: (-PREFERRED.get(e["id"], 0), -(e.get("context") or 0), e["id"]))


def context_window_k(model):
    ctx = model.get("context") or 0
    if not ctx:
        return 0  # ARTEX default (200K assumption)
    return min(1000, math.ceil(ctx / 1000))


MASKED = "__masked__"  # ARTEX DTO placeholder when a secret (proxy) is stored


def build_payloads(models, api_key, rate_per_second=0.0, rate_per_minute=0.0, proxy=""):
    ordered = priority_order(models)
    top = len(ordered)
    payloads = []
    for i, m in enumerate(ordered):
        payloads.append({
            "name": NAME_PREFIX + m["id"],
            "format": m["artex_format"],
            "base_url": m["art_base_url"],
            "model": m["id"],
            "api_key": api_key,
            "context_window_k": context_window_k(m),
            "streaming": True,
            "session_header_mode": "auto",
            "session_recovery_mode": "off",
            "prompt_cache_key_mode": "off",
            "is_default": False,
            "pool_exclude": False,
            "priority": top - i,
            "rate_per_second": rate_per_second,
            "rate_per_minute": rate_per_minute,
            # Outbound proxy for LLM calls (OP egress rotation, see rotate.py).
            # "" = direct. ARTEX ignores *_PROXY env vars, so this field is
            # the only route control for profile-based calls.
            "proxy": proxy,
        })
    return payloads


def api_call(base, token, method, path, body=None, timeout=30):
    url = base.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise SystemExit(f"error: {method} {path} -> HTTP {e.code}: {detail}") from None


def as_int_id(v):
    """ARTEX DTOs serialize profile id as a string; the save endpoint wants a number."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


def plan(existing, payloads):
    """existing: list of ARTEX profile DTOs. Returns (creates, updates, excludes, unchanged)."""
    by_name = {p.get("name"): p for p in existing}
    creates, updates, unchanged = [], [], []
    wanted = {}
    for p in payloads:
        wanted[p["name"]] = p
        cur = by_name.get(p["name"])
        if cur is None:
            creates.append(p)
            continue
        diff = any(cur.get(k) != p[k] for k in
                   ("format", "base_url", "model", "context_window_k",
                    "session_header_mode", "pool_exclude", "priority", "streaming"))
        # Proxy values are masked in DTOs, so only presence/absence can be
        # diffed here; changing between two set proxies is rotate.py's job
        # (apply_proxy rewrites it explicitly).
        if not diff:
            cur_has_proxy = bool(cur.get("proxy_set") or cur.get("proxy"))
            diff = cur_has_proxy != bool(p.get("proxy"))
        # ids in DTOs are strings; keep the original id for the update call.
        (updates if diff else unchanged).append({**p, "id": as_int_id(cur.get("id"))})
    excludes = []
    for name, cur in by_name.items():
        if name and name.startswith(NAME_PREFIX) and name not in wanted and not cur.get("pool_exclude"):
            # Reconstruct from the listed DTO so no field is accidentally
            # zeroed by the save endpoint; flip only pool_exclude. api_key is
            # omitted on purpose: ARTEX keeps the stored key on the same route.
            ex = {k: cur[k] for k in (
                "name", "format", "base_url", "model", "context_window_k",
                "streaming", "session_header_mode", "session_recovery_mode",
                "prompt_cache_key_mode", "is_default", "priority",
                "rate_per_second", "rate_per_minute", "proxy") if k in cur}
            ex["id"] = as_int_id(cur.get("id"))
            ex["pool_exclude"] = True
            excludes.append(ex)
    return creates, updates, excludes, unchanged


# Fields carried over verbatim when rewriting a profile (DTO -> save body).
RECON_FIELDS = (
    "name", "format", "base_url", "model", "context_window_k", "streaming",
    "session_header_mode", "session_recovery_mode", "prompt_cache_key_mode",
    "is_default", "priority", "pool_exclude", "rate_per_second",
    "rate_per_minute", "thinking_type", "reasoning_effort", "max_tokens",
    "max_tokens_field", "extra_body", "session_header_key", "user_agent",
)


def state_proxy():
    """Proxy ARTEX should use, per rotate.py's last applied route (if any)."""
    state_dir = os.environ.get("ARTEOP_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
        "artex-opencode")
    try:
        with open(os.path.join(state_dir, "state.json")) as f:
            st = json.load(f)
        return st.get("art_proxy_url", st.get("proxy_url", "")) or ""
    except Exception:  # noqa: BLE001 - no state yet = direct
        return ""


def apply_proxy(base, token, proxy_url, api_key):
    """Point every oc-free/* profile at proxy_url (OP rotation hook).

    Reconstructs each profile from its DTO and re-sends api_key: ARTEX
    refuses a blank key when the route (proxy) changes, by design.
    Returns the number of profiles updated.
    """
    doc_list = api_call(base, token, "GET", "/api/llm/profiles")
    existing = doc_list.get("profiles", doc_list if isinstance(doc_list, list) else [])
    n = 0
    for cur in existing:
        name = cur.get("name") or ""
        if not name.startswith(NAME_PREFIX):
            continue
        body = {k: cur[k] for k in RECON_FIELDS if k in cur}
        body["id"] = as_int_id(cur.get("id"))
        body["proxy"] = proxy_url
        body["api_key"] = api_key
        api_call(base, token, "POST", "/api/llm/profiles", body)
        n += 1
    return n


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", default=os.path.join(here, "free_models.json"))
    ap.add_argument("--art-url", default=os.environ.get("ARTEX_URL", "http://127.0.0.1:8787"))
    ap.add_argument("--apply", action="store_true", help="actually write to ARTEX (default: plan only)")
    ap.add_argument("--show-payloads", action="store_true")
    ap.add_argument("--rate-per-second", type=float, default=0.0, help="per-profile throttle (0 = gateway decides)")
    ap.add_argument("--rate-per-minute", type=float, default=0.0)
    ap.add_argument("--proxy", default=None,
                    help="outbound proxy for profiles (default: rotate.py state, else direct)")
    ap.add_argument("--set-proxy", default=None, metavar="URL",
                    help="only rewrite the proxy on existing oc-free/* profiles (requires --apply)")
    args = ap.parse_args(argv)

    api_key_early = os.environ.get("OPENCODE_API_KEY") or "public"
    if args.set_proxy is not None:
        if not args.apply:
            print("error: --set-proxy needs --apply", file=sys.stderr)
            return 2
        token = os.environ.get("ARTEX_TOKEN", "")
        n = apply_proxy(args.art_url, token, args.set_proxy, api_key_early)
        print(f"proxy set on {n} profile(s): {args.set_proxy or 'direct'}")
        return 0

    with open(args.models) as f:
        doc = json.load(f)
    models = doc.get("models") or []
    if not models:
        print("error: no models in input; run sync_free_models.py first", file=sys.stderr)
        return 2
    api_key = api_key_early
    proxy = args.proxy if args.proxy is not None else state_proxy()
    payloads = build_payloads(models, api_key, args.rate_per_second, args.rate_per_minute, proxy=proxy)
    if args.show_payloads:
        print(json.dumps(payloads, indent=1))

    existing = []
    if args.apply:
        token = os.environ.get("ARTEX_TOKEN", "")
        doc_list = api_call(args.art_url, token, "GET", "/api/llm/profiles")
        existing = doc_list.get("profiles", doc_list if isinstance(doc_list, list) else [])

    creates, updates, excludes, unchanged = ([], [], [], [])
    if args.apply:
        creates, updates, excludes, unchanged = plan(existing, payloads)
    else:
        creates = payloads  # plan against empty state when not applying

    print(f"plan: create={len(creates)} update={len(updates)} "
          f"pool-exclude={len(excludes)} unchanged={len(unchanged)}")
    for label, items in (("create", creates), ("update", updates), ("pool-exclude", excludes)):
        for p in items:
            print(f"  {label}: {p['name']} ({p.get('format')}, ctx_k={p.get('context_window_k')})")

    if not args.apply:
        print("dry run only; pass --apply (with ARTEX_URL/ARTEX_TOKEN set) to write")
        return 0

    token = os.environ.get("ARTEX_TOKEN", "")
    for p in creates + updates + excludes:
        api_call(args.art_url, token, "POST", "/api/llm/profiles", p)
    print("applied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
