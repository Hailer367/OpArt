# ARTEX on opencode's free models — with live roster tracking

ARTEX (autonomous pentesting platform) using opencode's hosted gateway models
as its LLM backend, restricted to models that are **free right now**, with an
automated tracker because opencode adds/removes free models constantly.

No forked mega-merge needed: opencode's gateway is OpenAI/Anthropic-wire-
compatible, and ARTEX already resolves opencode's mandatory
`x-opencode-session` header for these endpoints (`llmpolicy/policy.go` in
ARTEX). This directory adds the part that was missing: knowing which models
are actually free today, and keeping ARTEX's profiles in sync as that
changes.

## The tracking rule (the reliable part)

The catalog bundled in the opencode repo is **not** a source of truth — when
this was built (Dec 2026), it listed 58 models at $0, of which 49 were no
longer free (48 marked `deprecated` upstream, the rest no longer offered).
A model is counted free-and-usable only if **all** hold:

1. Listed **now** by the live gateway
   (`GET https://opencode.ai/inference/openai/v1/models`, 129 models today).
2. Gateway prices it **$0 input and $0 output**.
3. models.dev (the upstream catalog opencode syncs from,
   `https://models.dev/experimental/v2.0/api.json`) also prices it $0 and
   does **not** mark it `deprecated`.
4. It supports **tool calling** (ARTEX's planner/workers are tool-driven).
5. Its API is one ARTEX speaks (`chat-completions`→OpenAI,
   `responses`→OpenAI Responses, `messages`→Anthropic).

Fail-closed: missing price, gateway/catalog price disagreement, or a
gateway-free model not yet in the catalog ⇒ excluded (and reported in
`free_models.json` under `excluded`). Gateway unreachable ⇒ abort, previous
output untouched. models.dev unreachable alone ⇒ degraded mode (gateway
evidence only), flagged in the output.

Snapshot at build time (regenerate; do not trust this list later): **10
models** — `big-pickle`, `deepseek-v4.1-flash-free`, `flint-v1.1-free`,
`hy4-flash-free`, `iceman-free`, `mimo-v2.6-flash-free`,
`nemotron-3.5-lightning-free`, `nemotron-3.5-super-vl-free` (OpenAI format),
`muse-ember-1.1-free`, `subq-savant-1.4-free` (Responses format).
`jev-1.13-free` is $0 but is a decision API without tools — excluded.

## Use

Just `./start` (OP-style, one config file at `~/.config/opart/config`):

```bash
./start                        # sync roster → egress up → seed ARTEX → apply route
./start --with-artex --art-dir /path/to/ARTEX
                               # ↑ also starts the ARTEX compose stack if unreachable
                               #   (creates its .env if missing, initializes the admin,
                               #   password saved to ~/.local/state/artex-opencode/creds)
./start status                 # route, exit IP, roster size, ARTEX/profile reachability
./start rotate                 # verified hunt for a fresh exit IP, applied to ARTEX
./start watch                  # tail ARTEX's log; rotate on limit lines
./start sync [--apply]         # roster only (+ seed with --apply)
./start test                   # offline tests
```

`./start` with no flags against an already-running ARTEX does the whole
setup: refresh the free roster (drift printed, idempotent), bring the
egress route up (`EGRESS=auto|warp|tor|proxy|exec|none`, OP order), log in
with `ARTEX_PASSWORD` from config (or the saved `creds` from a fresh-stack
bootstrap), and seed + apply. Set `OPENCODE_API_KEY=...` only if you want
an account key instead of the default literal `public` key.

Manual equivalent (what `./start` runs):

```bash
./sync-and-seed.sh                                            # roster only
ARTEX_URL=http://127.0.0.1:8787 ARTEX_TOKEN=<jwt> ./sync-and-seed.sh --apply
```

Generated secrets are **printed to the terminal** (stdout only, never the log
file) when first created: the stack `.env` passwords
(`POSTGRES_PASSWORD`, `ARTEX_RUNNER_TOKEN`) and, on first admin init, the
ARTEX username/password plus the one-time setup token that was used. The
admin password is also saved to `~/.local/state/artex-opencode/creds`
(chmod 600) and re-printed in the `./start` summary as
`UI login: <url> user=ARTEX password=…` so you can sign in to the web UI
without digging. Change the admin password in ARTEX afterwards if you like;
update `ARTEX_PASSWORD=` in `~/.config/opart/config` to match.

With `--cloudflare` (or `CLOUDFLARE=1` in config; `watch` enables it by
default, opt out with `--no-cloudflare` or explicit `CLOUDFLARE=0`),
`./start` also exposes
the UI through a Cloudflare Tunnel: a quick tunnel by default
(`https://<random>.trycloudflare.com`, printed at startup, shown by
`./start status`, reused across `./start` runs while the process lives), or
a named tunnel when `CF_TUNNEL_NAME=` is set (URL comes from your DNS
route). `cloudflared` is auto-downloaded to the state dir if missing
(`AUTO_INSTALL=1`). Quick-tunnel URLs are guessable-by-no-one but public to
anyone who has the link — the ARTEX login password still protects the UI;
treat the URL like a password anyway. If quick-tunnel DNS never resolves
from your server's egress (observed in testing: tunnels register but
`*.trycloudflare.com` names stay NXDOMAIN on both 1.1.1.1 and Google
resolvers), use a token tunnel instead: create a tunnel in Zero Trust
(Networks → Tunnels), add a public-hostname route to
`http://localhost:8787`, then set `CF_TUNNEL_TOKEN=<connector token>` and
`CF_HOSTNAME=<hostname>` in `~/.config/opart/config` and run
`./start watch` — token tunnels take precedence over quick/named ones.

Seeding creates/updates one profile per free model named `oc-free/<model>`,
with correct format/base URL, real context window (capped at ARTEX's 1000K),
streaming on, and `session_header_mode=auto` (without it the gateway returns
`400 MissingSessionID`). Models that stop being free get
`pool_exclude=true` — never deleted, never touching non-`oc-free/*` profiles.

Then in ARTEX, once: mark `oc-free/big-pickle` as the default profile
(System → LLM), set concurrent workers ≥ 2 (System → Settings), enable
traffic capture + Agent Auto Traffic Binding (else findings can't close
goals by proof), and per task select the `oc-free/*` chain with **Enable
multi-LLM worker rotation** on.

### Avoiding the free-tier limit (OP port, `rotate.py`)

The public-key free pool answers `FreeUsageLimitError` long before an
ARTEX task is done. OP's answer — rotating the exit IP and proving the new
route with a probe before trusting it — is what `rotate.py` implements.
(Note from local testing: at times the pool reads exhausted from *every*
egress at once — direct, several WARP exits, Tor exits, all models — i.e.
the shared public bucket itself is spent, and no rotation helps until its
window resets (`Retry-After` was ~70 min when measured). Rotation is still
the mechanism that recovers fastest when per-route windows apply.)
`rotate.py` is [OP](https://github.com/Hailer367/OP)'s engine
(`OP_VERSION 0.4.3`) ported from the opencode TUI to ARTEX: same egress
methods (**WARP** re-registration, **TOR** circuit restart bridged by the
bundled `socks_http_bridge.py` — ARTEX profile proxies must be http/https
(its save API rejects socks5), and Debian's privoxy is AppArmor-confined
to `/etc/privoxy`, so OP's privoxy bridge doesn't work there —
**proxy list**, your own `EGRESS_CMD`, or none), same verification chain
(trace answers → different exit IP → TLS to `opencode.ai` → probe survives),
same 3-class limit patterns (noop > rotate > ask, ask throttled 600s), same
loop guard (5 rotations / 30 min). Differences, by necessity: there is no
TUI to kill/resume — ARTEX keeps running and rotation rewrites the `proxy`
field on the `oc-free/*` profiles (ARTEX ignores `*_PROXY` env vars) — and
the probe is one tiny chat completion through the candidate route instead
of a throwaway `opencode run` session, so no opencode binary is needed.

```bash
python3 rotate.py status                 # route, exit IP, gateway (+ --probe for a live limit check)
python3 rotate.py up --apply             # bring the route up, write it into ARTEX profiles
python3 rotate.py rotate --apply         # verified hunt for a fresh exit IP (manual)
python3 rotate.py watch --art-log artex.log --apply   # tail ARTEX's log; rotate on limit lines
python3 rotate.py test                   # offline self-test (fake trace/gateway hunt)
```

Config mirrors OP: `~/.config/artex-opencode/config` (KEY=VALUE, env wins)
and `patterns.conf` beside it; state in `~/.local/state/artex-opencode/`.
`EGRESS=warp` on a host without root/passwordless sudo for `warp-svc` will
fall back according to `EGRESS` (`auto`: warp → tor → proxy list → direct).
If ARTEX runs in Docker, the proxy it sees is usually not `127.0.0.1`:
pass `--art-proxy-url http://host.docker.internal:40000` (host route) or
run ARTEX on the host network. ARTEX also rejects private proxy hosts
unless the exact `host:port` is allowlisted in its environment
(`ARTEX_LLM_PRIVATE_ENDPOINTS=host.docker.internal:40000`) — saves fail
with `proxy URL host is not allowed` otherwise (verified live).
Seeding after a rotation keeps the applied
proxy (read from state), so `sync-and-seed.sh --apply` won't undo it.

### Optional: fail fast on free-quota exhaustion

Stock ARTEX treats opencode's `FreeUsageLimitError` 429 as a transient rate
limit and retries the same endpoint. `patches/artex-opencode-freequota-failover.patch`
classifies it as quota exhaustion (immediate profile failover/rotation);
applies cleanly to ARTEX `main`, tests included:

```bash
cd ARTEX && git apply ../artex-opencode/patches/artex-opencode-freequota-failover.patch
```

### Keep it current (cron)

```cron
17 * * * * cd /path/to/artex-opencode && ARTEX_URL=http://127.0.0.1:8787 ARTEX_TOKEN=... ./sync-and-seed.sh --apply >>sync.log 2>&1
```

`--check` exits 1 on any roster drift without writing — suitable for alerting
cron/CI instead of auto-applying.

## Files

| file | what |
|---|---|
| `sync_free_models.py` | fetch both sources, apply the 5-part rule, write `free_models.json` with drift report (`--probe` optionally pings each model once) |
| `seed_artex.py` | idempotent ARTEX profile create/update/pool-exclude via `/api/llm/profiles` |
| `sync-and-seed.sh` | both steps; `--check` / `--apply` |
| `rotate.py` | OP egress rotation (warp/tor/proxy/exec), hunt+probe, ARTEX-log watch |
| `socks_http_bridge.py` | http-proxy → SOCKS5 (tor) bridge for the TOR method |
| `free_models.json` | last synced roster (+ exclusions with reasons) |
| `patches/` | ARTEX free-quota failover patch |
| `test_sync.py`, `test_rotate.py` | offline tests: `python3 -m unittest test_rotate test_sync -v` |

## Caveats

- Free quota is pooled per egress IP, not per model (two different models
  returned the same `FreeUsageLimitError` from one shared egress). That is
  what OP rotation is for: changing the exit IP is the reset. The seeder
  uses the literal `public` key by default (as intended); set
  `OPENCODE_API_KEY` only if you want an account key instead.
- One faithful-port quirk inherited from OP: its default noop patterns
  contain `context length`/`context window`, not the literal
  `context limit` its comment mentions, so that exact phrase classifies as
  rotate. Kept verbatim for parity; override in `patterns.conf` if wanted.
- Some $0 models carry paid context-tier overrides (`conditional_pricing`
  in `free_models.json`) — base price $0, large-context requests may bill.
- New gateway models appear in `excluded.free_at_gateway_not_in_catalog`
  until models.dev catches up (fail-closed by design).
- Models churn fast in both directions; never hard-code a model list —
  always run the sync. `--probe` verifies actual answerability at the cost
  of one tiny request per model.

MIT (same as OP). ARTEX and opencode keep their own licenses/terms.
