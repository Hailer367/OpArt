# OpArt

OpArt wires ARTEX, OpenCode and OP into one stack: **ARTEX is the operator**
(prompts, tools, planner/worker loop, task state, UI, Telegram bridge),
**OpenCode contributes only its model-provider layer**, and **OP rotates the
host exit IP** when the free tier says you are out.

Repository: https://github.com/Hailer367/OpArt

```
Telegram ──> ARTEX (Go, operator)
                │  OpenAI-compatible LLM profile
                ▼
          sidecar (Bun, @opencode/ai) ──> opencode.ai gateway (free models, key "public")
                │
                └─ on a limit: OP rotate ──> new exit IP ──> retry
```

## Layout

```
OpArt/
├── start               one-command launcher with the interactive menu
├── package.json        bun workspace: sidecar + the local OpenCode packages
├── sidecar/            the bridge (OpenAI-compatible endpoint over @opencode/ai)
│   └── src/
│       ├── index.ts    HTTP server, SSE translation, retry/rotation
│       ├── openai.ts   OpenAI wire format <-> @opencode/ai request types
│       ├── rotate.ts   limit classification + OP rotation
│       └── probe.ts    debug: stream one model call, print every event
├── scripts/
│   ├── bootstrap.sh    clone the three repositories into repos/ (once)
│   ├── start-sidecar.sh
│   └── rotate.sh
├── patches/
│   └── artex-opart.patch   ARTEX changes (/model buttons), applied after cloning
└── repos/              local checkouts, fetched by bootstrap.sh (not committed)
    ├── ARTEX/          the operator (includes the /model Telegram command)
    ├── opencode/       the provider library (@opencode/ai) - used directly
    └── OP/             exit-IP rotation
```

The bun workspace links `@opencode/ai` to `repos/opencode/packages/ai`, so the
sidecar runs the local checkout's code instead of a registry copy. `repos/` is
fetched once per device by `scripts/bootstrap.sh` (or automatically by
`./start`), and `bun.lock` makes the dependency install reproducible.

## Run

```bash
./start
```

That opens the menu: it asks for the Telegram bot token and chat id, then
starts PostgreSQL (local cluster under `.pgdata`), the sidecar, ARTEX, registers
the sidecar as ARTEX's active LLM profile and pushes the Telegram settings into
ARTEX. The admin password is generated once and kept in `./config`.

Non-interactive commands:

```bash
./start up          # start everything (prompts only for missing settings)
./start down        # stop ARTEX, the sidecar and PostgreSQL
./start status      # what runs on which port
./start logs [artex|sidecar|postgres]
./start telegram    # change bot token / chat id
./start model       # show or set the model (e.g. ./start model glm-5-free)
./start rotate      # rotate the exit IP through OP
```

By default the launcher starts the ARTEX panel with
`-dev-insecure-no-isolation` when it is not root (the panel cannot drop
privileges). Tool execution inside the Docker runner stays isolated. Set
`ARTEX_UNISOLATED=0` in `./config` when running ARTEX as root.

If you prefer to start only the sidecar:

```bash
export PATH="$HOME/.bun/bin:$PATH"
bun install                      # once per fresh checkout
./scripts/start-sidecar.sh       # host, http://127.0.0.1:4095
```

Then in ARTEX (System -> LLM) add a profile:

| field  | value                          |
|--------|--------------------------------|
| format | `openai`                       |
| base URL | `http://127.0.0.1:4095/v1`    |
| API key | `public` (any value works)     |
| model  | any id from `GET /v1/models` (e.g. `glm-5-free`) |

The model list is proxied live from the gateway, so the changing free catalog
never needs a redeploy: refresh it in the UI or change the profile's model from
Telegram.

## Telegram

`/model` lists the free models of the current endpoint as **inline buttons**;
tap one and it becomes the model of the chat's active profile (the profile is
updated and cached providers are rebuilt). `/model <id> [model]` is the text
form: switch the selected task's active profile, or change a profile's model.
`/new <goal>` creates a task from the chat, selects it and pauses it, so plain
messages reach its main agent until `/resume`. `/task <id>` selects an
existing task.

## Share this machine (agent access for debugging)

`./start share <relay-url> <secret>` keeps a temporary shell open: it polls the
relay, runs the commands the agent sends, and posts their output back until the
agent sends `exit` or you press Ctrl+C. Nothing listens on your machine; the
connection is outbound only. The relay URL and secret come from the agent, and
the secret is required on every request because the tunnel URL is public.

The relay itself (`share/relay.ts`, started with `scripts/relay.sh` plus a
cloudflared quick tunnel) is the agent-side piece and is not needed on your
machine.

## Model source

`MODEL_SOURCE` in `./config` (menu option 9) picks where models come from:

- `sidecar` (default): the sidecar builds the provider itself with
  `@opencode/ai`.
- `opencode`: the patched OpenCode server (from `repos/opencode`) owns model
  resolution, credentials and the free tier; the sidecar forwards to its
  `/api/experimental/openai` endpoint and keeps doing OP rotation and the
  OpenAI translation for clients.

The OpenCode patch (`patches/opencode-opart.patch`) adds that raw endpoint:
`POST /api/experimental/openai/chat/completions` with OpenAI request/response
(streaming included), backed by the server's `ModelResolver` and `AI.Service`
and nothing else - no session loop, prompts or tools of OpenCode run.

## OP rotation

The sidecar rotates on a limit answer by running `repos/OP/start rotate`
(override with `OP_ROTATE_CMD`). OP swaps the exit IP, checks the route can
reach the gateway and proves it with a throwaway session before accepting it.
Transient rate limits rotate at most once per `OP_ASK_COOLDOWN` (600s), like OP.

Important: requests must go through the rotated route. OP uses a local proxy
(WARP: `http://127.0.0.1:40000`), and Bun's fetch does not read `*_PROXY` by
itself, so set `SIDECAR_EGRESS_PROXY` (see `.env.example`). OP needs root or
passwordless sudo for WARP; without it, its tor/proxy/exec methods apply.

## Notes

- The free tier is keyless: OpenCode's own code uses the literal key `public`
  when no key is set, and `GET https://opencode.ai/inference/openai/v1/models`
  answers 200 with it.
- Free models are rate-limited per exit IP and change often; long ARTEX runs
  will rotate a lot. Pick models that advertise tool support.
- Reasoning models can spend a whole turn thinking and return no visible
  text. The sidecar detects that (no text, no tool call), retries once with a
  lower reasoning effort and a nudge, and discards the empty attempt
  (`SIDECAR_EMPTY_RETRY=0` disables it).
- In the sandbox this stack was built in, every WARP exit IP was already
  burned, so a successful free completion could not be shown here. The model
  list, the 429 handling and the OP rotation were all verified.
- Licenses: ARTEX is AGPL-3.0, OpenCode is MIT, OP is MIT.
