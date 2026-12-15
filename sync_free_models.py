#!/usr/bin/env python3
"""Track which opencode models are *currently* free and usable by ARTEX.

Why this exists: opencode's free roster churns constantly. The catalog bundled
in the opencode repo lags reality badly (most $0 entries there are deprecated
or no longer offered). Two live sources agree on the truth, and a model counts
as "free & usable" only when ALL of these hold:

  1. It is listed right now by the live gateway
     (GET https://opencode.ai/inference/openai/v1/models).
  2. The gateway prices it at $0 input AND $0 output.
  3. models.dev (https://models.dev/experimental/v2.0/api.json, the upstream
     catalog opencode itself syncs from) also prices it at $0, and its status
     is not "deprecated".
  4. It supports tool calling (ARTEX agents are useless without it).
  5. Its API is one ARTEX speaks: chat-completions -> openai,
     responses -> openai-responses, messages -> anthropic.

Fail-closed rules: missing/unparseable price => not free. Gateway $0 but
catalog paid => excluded (price disagreement). Gateway $0 but absent from
the catalog => excluded and reported (it reappears once the catalog catches
up). If the gateway is unreachable the run aborts and the previous output is
left untouched. If models.dev alone is unreachable, the run continues on
gateway evidence only, flagged "degraded": true in the output.

Output: free_models.json (atomic write; unchanged runs don't rewrite the
file, so git/cron drift detection stays clean). Drift vs the previous file
is printed and stored under "changes_since_last_run".

Stdlib only. Python 3.9+.
"""

import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.request

GW_MODELS_URL = "https://opencode.ai/inference/openai/v1/models"
MODELSDEV_V2_URL = "https://models.dev/experimental/v2.0/api.json"
USER_AGENT = "artex-opencode-sync/1.0"

# opencode recommended_api -> (ARTEX profile format, ARTEX base_url)
# NOTE: for anthropic, ARTEX appends /v1/messages itself, so the base must
# NOT carry the /v1 suffix. For openai formats ARTEX appends
# /chat/completions or /responses to the /v1 base.
API_MAP = {
    "chat-completions": ("openai", "https://opencode.ai/inference/openai/v1"),
    "responses": ("openai-responses", "https://opencode.ai/inference/openai/v1"),
    "messages": ("anthropic", "https://opencode.ai/inference/anthropic"),
}

DEPRECATED = {"deprecated"}


def cost_is_zero(cost):
    """True only when input and output are both explicitly priced at 0.

    Handles the models.dev v2 shape ({text:{input:{price},output:{price}}})
    and the v1 flat shape ({input:0, output:0}). Anything missing or
    unparseable is NOT free (fail closed).
    """
    if not isinstance(cost, dict):
        return False
    text = cost.get("text", cost)
    if not isinstance(text, dict):
        return False
    def price(node):
        if isinstance(node, (int, float)):
            return node
        if isinstance(node, dict):
            p = node.get("price")
            if isinstance(p, (int, float)):
                # v2 may carry higher-priced context overrides; a $0 base
                # with a paid override is conditional pricing, surfaced by
                # the caller via cost_has_paid_override().
                return p
        return None
    inp, out = price(text.get("input")), price(text.get("output"))
    return inp == 0 and out == 0


def cost_has_paid_override(cost):
    if not isinstance(cost, dict):
        return False
    text = cost.get("text", cost)
    if not isinstance(text, dict):
        return False
    for side in ("input", "output"):
        node = text.get(side)
        if isinstance(node, dict):
            for ov in node.get("overrides") or []:
                p = ov.get("price") if isinstance(ov, dict) else None
                if isinstance(p, (int, float)) and p > 0:
                    return True
    return False


def tools_supported(model):
    caps = model.get("capabilities") or {}
    tools = caps.get("tools")
    if isinstance(tools, bool):
        return tools
    if isinstance(tools, dict):
        return bool(tools.get("supported"))
    return False


def model_api(model):
    api = model.get("recommended_api")
    if api:
        return api
    apis = model.get("api") or {}
    if isinstance(apis, dict) and apis:
        return next(iter(apis))
    return None


def reconcile(gw_models, md_models):
    """Pure function: (gateway models, models.dev models or None) ->
    (usable list, excluded dict). Unit-tested in test_sync.py."""
    excluded = {
        "paid": [],
        "not_chat_or_no_tools": [],
        "unsupported_api": [],
        "deprecated_in_catalog": [],
        "price_disagreement": [],
        "free_at_gateway_not_in_catalog": [],
    }
    usable = []
    md_available = md_models is not None
    for m in gw_models:
        mid = m.get("id")
        if not mid:
            continue
        if m.get("type") not in (None, "chat"):
            excluded["not_chat_or_no_tools"].append(mid)
            continue
        if not cost_is_zero(m.get("cost")):
            excluded["paid"].append(mid)
            continue
        # From here on the gateway says: currently offered, $0.
        if not tools_supported(m):
            excluded["not_chat_or_no_tools"].append(mid)
            continue
        api = model_api(m)
        if api not in API_MAP:
            excluded["unsupported_api"].append(mid)
            continue
        status = None
        if md_available:
            mdm = md_models.get(mid)
            if mdm is None:
                excluded["free_at_gateway_not_in_catalog"].append(mid)
                continue
            status = mdm.get("status")
            if status in DEPRECATED:
                excluded["deprecated_in_catalog"].append(mid)
                continue
            if not cost_is_zero(mdm.get("cost")):
                excluded["price_disagreement"].append(mid)
                continue
        fmt, base_url = API_MAP[api]
        limit = m.get("limit") or {}
        usable.append({
            "id": mid,
            "name": m.get("name") or mid,
            "family": m.get("family"),
            "recommended_api": api,
            "artex_format": fmt,
            "art_base_url": base_url,
            "status": status,
            "context": limit.get("context"),
            "input_limit": limit.get("input"),
            "output_limit": limit.get("output"),
            "tools": True,
            "structured_output": bool((m.get("capabilities") or {}).get("structured_output")),
            "reasoning_supported": bool(((m.get("capabilities") or {}).get("reasoning") or {}).get("supported"))
            if isinstance((m.get("capabilities") or {}).get("reasoning"), dict) else False,
            "modalities_input": (m.get("modalities") or {}).get("input"),
            "conditional_pricing": cost_has_paid_override(m.get("cost")),
        })
    # Catalog-side view: $0 non-deprecated models the gateway no longer offers.
    catalog_free_not_offered = []
    if md_available:
        gw_ids = {m.get("id") for m in gw_models}
        for mid, mdm in md_models.items():
            if cost_is_zero(mdm.get("cost")) and mdm.get("status") not in DEPRECATED \
                    and mid not in gw_ids:
                catalog_free_not_offered.append(mid)
    usable.sort(key=lambda e: e["id"])
    for v in excluded.values():
        v.sort()
    catalog_free_not_offered.sort()
    return usable, excluded, catalog_free_not_offered


def fetch_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def probe_model(mid, fmt, base_url, api_key, timeout=30):
    """Optional live ping (costs one tiny request). Returns a status string."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "x-opencode-session": "artex-opencode-sync-probe",
        "User-Agent": USER_AGENT,
    }
    if fmt == "anthropic":
        headers["x-api-key"] = api_key
        url = base_url + "/v1/messages"
        body = {"model": mid, "max_tokens": 1,
                "messages": [{"role": "user", "content": "ok"}]}
    elif fmt == "openai-responses":
        url = base_url + "/responses"
        body = {"model": mid, "input": "ok", "max_output_tokens": 1}
    else:
        url = base_url + "/chat/completions"
        body = {"model": mid, "messages": [{"role": "user", "content": "ok"}],
                "max_tokens": 1, "stream": False}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return "ok"
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8", "replace"))
            etype = (err.get("error") or {}).get("type", "")
        except Exception:
            etype = ""
        if e.code == 429 or "imit" in etype:
            return "quota"
        return f"http_{e.code}_{etype}".strip("_")
    except Exception as e:  # noqa: BLE001 - probe is diagnostic only
        return f"error:{type(e).__name__}"


def load_existing(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def comparable(doc):
    """The part of the output that must stay byte-stable when nothing changed."""
    if not doc:
        return None
    return {
        "models": doc.get("models"),
        "excluded": doc.get("excluded"),
        "catalog_free_not_offered": doc.get("catalog_free_not_offered"),
        "degraded": (doc.get("sources") or {}).get("degraded"),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "free_models.json"))
    ap.add_argument("--gw-file", help="offline fixture: gateway /models JSON instead of fetching")
    ap.add_argument("--modelsdev-file", help="offline fixture: models.dev v2 JSON instead of fetching")
    ap.add_argument("--check", action="store_true", help="exit 1 if the free set drifted; do not write")
    ap.add_argument("--probe", action="store_true", help="ping each usable model once (costs quota)")
    ap.add_argument("--timeout", type=int, default=30)
    args = ap.parse_args(argv)

    api_key = os.environ.get("OPENCODE_API_KEY") or "public"

    # --- source 1: live gateway (authoritative for availability + price) ---
    try:
        if args.gw_file:
            with open(args.gw_file) as f:
                gw_doc = json.load(f)
        else:
            gw_doc = fetch_json(GW_MODELS_URL, {"Authorization": f"Bearer {api_key}"}, args.timeout)
        gw_models = gw_doc["data"]
        if not isinstance(gw_models, list) or not gw_models:
            raise ValueError("gateway returned an empty model list")
    except Exception as e:  # noqa: BLE001
        print(f"error: cannot fetch live gateway model list ({e}); "
              "aborting without touching previous output", file=sys.stderr)
        return 2

    # --- source 2: models.dev catalog (authoritative for status; price cross-check) ---
    degraded = False
    md_models = None
    if args.modelsdev_file:
        with open(args.modelsdev_file) as f:
            md_doc = json.load(f)
        md_models = (md_doc.get("opencode") or {}).get("models")
    else:
        try:
            md_doc = fetch_json(MODELSDEV_V2_URL, timeout=max(args.timeout, 60))
            md_models = (md_doc.get("opencode") or {}).get("models")
            if not isinstance(md_models, dict) or not md_models:
                raise ValueError("models.dev has no opencode provider")
        except Exception as e:  # noqa: BLE001
            degraded = True
            print(f"warning: models.dev unreachable ({e}); continuing on gateway "
                  "evidence only (degraded)", file=sys.stderr)

    usable, excluded, catalog_free_not_offered = reconcile(gw_models, md_models)

    if args.probe:
        for e in usable:
            e["probe"] = probe_model(e["id"], e["artex_format"], e["art_base_url"], api_key, args.timeout)

    prev = load_existing(args.out)
    prev_ids = {m["id"] for m in (prev or {}).get("models", [])}
    now_ids = {e["id"] for e in usable}
    changes = {"added": sorted(now_ids - prev_ids), "removed": sorted(prev_ids - now_ids)}

    doc = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "sources": {
            "gateway_models_url": GW_MODELS_URL,
            "modelsdev_url": MODELSDEV_V2_URL,
            "gateway_model_count": len(gw_models),
            "degraded": degraded,
        },
        "changes_since_last_run": changes if prev else None,
        "models": usable,
        "excluded": excluded,
        "catalog_free_not_offered": catalog_free_not_offered,
    }

    drift = bool(prev) and (changes["added"] or changes["removed"] or comparable(prev) != comparable(doc))
    print(f"free & usable: {len(usable)}  (gateway lists {len(gw_models)} models"
          f"{', degraded: models.dev unreachable' if degraded else ''})")
    for e in usable:
        extra = f" probe={e['probe']}" if args.probe else ""
        print(f"  {e['id']:34} {e['artex_format']:18} ctx={e['context']}{extra}")
    if prev:
        if changes["added"]:
            print(f"ADDED: {', '.join(changes['added'])}")
        if changes["removed"]:
            print(f"REMOVED: {', '.join(changes['removed'])}")
        if not drift:
            print("no drift since last run; output unchanged")
    else:
        print("no previous output to diff against")

    if args.check:
        return 1 if drift else 0
    if prev and not drift:
        return 0
    tmp = args.out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, args.out)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
