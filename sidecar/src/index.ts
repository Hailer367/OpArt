/**
 * ARTEX <-> OpenCode sidecar.
 *
 * ARTEX is the operator: it owns the prompts, the tools, the planner/worker
 * loop and the task state. This process is only a model provider: it exposes
 * an OpenAI-compatible endpoint backed by @opencode/ai, so ARTEX can reach the
 * models OpenCode knows about (including OpenCode's free tier, which needs no
 * API key: the app itself uses the literal key "public" when none is set).
 *
 * No OpenCode agent loop, system prompt or tool runs here.
 */
import { AI } from "@opencode/ai"
import { opencode } from "@opencode/ai/providers/opencode"
import {
  BadRequest,
  convertMessages,
  convertOptions,
  convertToolChoice,
  convertTools,
  finishReason,
  type OpenAIChatRequest,
} from "./openai"
import { classifyLimit, rotateEgress } from "./rotate"

const PORT = Number(process.env.SIDECAR_PORT ?? 4095)
const HOST = process.env.SIDECAR_HOST ?? "127.0.0.1"
const API_KEY = process.env.OPENCODE_API_KEY ?? "public"
const GATEWAY = (process.env.OPENCODE_BASE_URL ?? "https://opencode.ai/inference/openai/v1").replace(/\/+$/, "")
const ROTATE_RETRIES = Number(process.env.SIDECAR_ROTATE_RETRIES ?? 2)

/**
 * Egress proxy of the current OP route. OP rotates the exit IP behind this
 * proxy; requests that bypass it keep the old, limited IP. Bun's fetch does not
 * read the *_PROXY environment on its own, so it is applied explicitly here.
 */
const EGRESS_PROXY =
  process.env.SIDECAR_EGRESS_PROXY ?? process.env.HTTPS_PROXY ?? process.env.https_proxy ?? process.env.HTTP_PROXY ?? process.env.http_proxy

const requestURL = (input: RequestInfo | URL): string =>
  typeof input === "string" ? input : input instanceof URL ? input.href : input.url
const isLocal = (input: RequestInfo | URL) => /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])([:/]|$)/.test(requestURL(input))
const egressFetch: typeof fetch =
  EGRESS_PROXY === undefined || EGRESS_PROXY === ""
    ? fetch
    : ((input, init) =>
        fetch(input, isLocal(input) ? init : ({ ...init, proxy: EGRESS_PROXY } as RequestInit))) as typeof fetch

/**
 * Empty-answer recovery: a reasoning model can spend a whole turn thinking and
 * return no visible text and no tool call. When that happens the same request is
 * sent once more with a lower reasoning effort and a nudge, and the first
 * attempt's events are discarded so the client sees a single clean answer.
 */
const EMPTY_RETRY = (process.env.SIDECAR_EMPTY_RETRY ?? "1") !== "0"
const EMPTY_NUDGE =
  process.env.SIDECAR_EMPTY_RETRY_NUDGE ??
  "The previous attempt produced no visible text. Reply now with a short plain-text answer. Do not call tools."

const recoveryEffort = (model: unknown): string | undefined => {
  const reasoning = (model as { capabilities?: { reasoning?: { supported?: boolean; effort?: ReadonlyArray<string> } } })?.capabilities?.reasoning
  if (reasoning?.supported !== true) return undefined
  const values = reasoning.effort ?? []
  for (const candidate of ["none", "minimal", "low"]) {
    if (values.includes(candidate)) return candidate
  }
  return values[0]
}

const provider = opencode({ apiKey: API_KEY, baseURL: GATEWAY })

/**
 * When OPENCODE_SERVER_URL is set, model resolution, credentials and the free
 * tier are opencode's: the request is forwarded to the server's
 * OpenAI-compatible endpoint and this process is only a proxy. Without it the
 * sidecar builds the provider itself from @opencode/ai.
 */
const OC_SERVER = process.env.OPENCODE_SERVER_URL?.replace(/\/+$/, "") ?? ""
const OC_AUTH = process.env.OPENCODE_SERVER_AUTH ?? ""
const ocHeaders = (): Record<string, string> => {
  const headers: Record<string, string> = { "content-type": "application/json" }
  if (OC_AUTH !== "") headers.authorization = OC_AUTH.startsWith("Basic ") ? OC_AUTH : `Basic ${btoa(OC_AUTH)}`
  return headers
}
const ai = AI.make({ fetch: egressFetch })

const errorMessage = (error: unknown): string => (error instanceof Error ? error.message : String(error))

const errorStatus = (error: unknown): number | undefined => {
  const value = error as { status?: unknown; reason?: { http?: { status?: unknown } }; cause?: { status?: unknown } }
  for (const candidate of [value?.status, value?.reason?.http?.status, value?.cause?.status]) {
    if (typeof candidate === "number") return candidate
  }
  return undefined
}

/**
 * One model call. A limit answer is retried after an OP egress rotation, and an
 * answer with no visible text and no tool call is retried once with a lower
 * reasoning effort and a nudge. Events of a discarded attempt are never sent.
 */
const run = async (body: OpenAIChatRequest, onEvent: (event: Record<string, any>) => void): Promise<void> => {
  const { system, messages } = convertMessages(body.messages)
  const tools = convertTools(body.tools)
  const toolChoice = convertToolChoice(body.tool_choice)
  const options = convertOptions(body) as Record<string, any>
  const model = provider.model(body.model)
  const effort = recoveryEffort(model)
  let rotations = 0
  let recovery = false
  for (;;) {
    const request = {
      model,
      system: recovery ? [system, EMPTY_NUDGE].filter(Boolean).join("\n\n") : system,
      messages,
      tools,
      ...(toolChoice === undefined ? {} : { toolChoice }),
      ...options,
      ...(recovery && effort !== undefined ? { native: { ...options.native, reasoningEffort: effort } } : {}),
    }
    const buffered: Array<Record<string, any>> = []
    let forwarded = false
    let sawText = false
    let sawTool = false
    let failure: unknown
    const emit = (event: Record<string, any>) => {
      if (forwarded) onEvent(event)
      else buffered.push(event)
    }
    const flush = () => {
      forwarded = true
      for (const event of buffered) onEvent(event)
      buffered.length = 0
    }
    try {
      for await (const event of ai.stream(request)) {
        const record = event as unknown as Record<string, any>
        if (event.type === "text-delta") sawText = true
        if (event.type === "tool-call") sawTool = true
        emit(record)
        if ((sawText || sawTool) && !forwarded) flush()
      }
    } catch (error) {
      failure = error
    }
    if (failure === undefined && !sawText && !sawTool && !recovery && EMPTY_RETRY && effort !== undefined) {
      recovery = true
      continue
    }
    if (failure !== undefined && !sawText && !sawTool && rotations < ROTATE_RETRIES) {
      const status = errorStatus(failure)
      const message = errorMessage(failure)
      const kind = classifyLimit(status, message)
      if (kind !== undefined && kind !== "noop") {
        const rotation = await rotateEgress(kind, message)
        if (rotation.rotated) {
          rotations++
          continue
        }
      }
    }
    if (!forwarded) flush()
    if (failure !== undefined) throw failure
    return
  }
}

const usageOf = (usage: Record<string, any>) => ({
  prompt_tokens: usage.inputTokens ?? 0,
  completion_tokens: usage.outputTokens ?? 0,
  total_tokens: usage.totalTokens ?? (usage.inputTokens ?? 0) + (usage.outputTokens ?? 0),
})

const completionID = () => `chatcmpl-${crypto.randomUUID().replaceAll("-", "").slice(0, 24)}`

const badRequest = (message: string) => Response.json({ error: { message, type: "invalid_request_error" } }, { status: 400 })

const streaming = (body: OpenAIChatRequest): Response => {
  const id = completionID()
  const created = Math.floor(Date.now() / 1000)
  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    async start(controller) {
      let open = true
      const send = (payload: unknown) => {
        if (open) controller.enqueue(encoder.encode(`data: ${JSON.stringify(payload)}\n\n`))
      }
      const chunk = (delta: unknown, finish: string | null = null, extra: object = {}) =>
        send({
          id,
          object: "chat.completion.chunk",
          created,
          model: body.model,
          choices: [{ index: 0, delta, finish_reason: finish }],
          ...extra,
        })
      let finish: string | undefined
      let usage: Record<string, any> | undefined
      let toolIndex = -1
      try {
        chunk({ role: "assistant", content: "" })
        await run(body, (event) => {
          switch (event.type) {
            case "text-delta":
              chunk({ content: event.text })
              break
            case "reasoning-delta":
              chunk({ reasoning_content: event.text })
              break
            case "tool-call":
              toolIndex++
              chunk({
                tool_calls: [
                  {
                    index: toolIndex,
                    id: event.id,
                    type: "function",
                    function: { name: event.name, arguments: JSON.stringify(event.input ?? {}) },
                  },
                ],
              })
              break
            case "finish":
              finish = event.reason
              usage = event.usage
              break
          }
        })
        chunk({}, finishReason(finish), usage === undefined ? {} : { usage: usageOf(usage) })
        if (open) controller.enqueue(encoder.encode("data: [DONE]\n\n"))
      } catch (error) {
        send({ error: { message: errorMessage(error), type: "provider_error", code: String(errorStatus(error) ?? 500) } })
      } finally {
        open = false
        controller.close()
      }
    },
  })
  return new Response(stream, {
    headers: {
      "content-type": "text/event-stream; charset=utf-8",
      "cache-control": "no-cache",
      connection: "keep-alive",
      "x-accel-buffering": "no",
    },
  })
}

const complete = async (body: OpenAIChatRequest): Promise<Response> => {
  let text = ""
  let reasoning = ""
  const calls: Array<Record<string, unknown>> = []
  let finish: string | undefined
  let usage: Record<string, any> | undefined
  await run(body, (event) => {
    switch (event.type) {
      case "text-delta":
        text += event.text
        break
      case "reasoning-delta":
        reasoning += event.text
        break
      case "tool-call":
        calls.push({
          id: event.id,
          type: "function",
          function: { name: event.name, arguments: JSON.stringify(event.input ?? {}) },
        })
        break
      case "finish":
        finish = event.reason
        usage = event.usage
        break
    }
  })
  return Response.json({
    id: completionID(),
    object: "chat.completion",
    created: Math.floor(Date.now() / 1000),
    model: body.model,
    choices: [
      {
        index: 0,
        message: {
          role: "assistant",
          content: calls.length > 0 && text === "" ? null : text,
          ...(reasoning === "" ? {} : { reasoning_content: reasoning }),
          ...(calls.length === 0 ? {} : { tool_calls: calls }),
        },
        finish_reason: finishReason(finish),
      },
    ],
    ...(usage === undefined ? {} : { usage: usageOf(usage) }),
  })
}

/**
 * Forward a chat request to the patched OpenCode server, which owns model
 * resolution, credentials and the free tier. On a limit answer the exit IP is
 * rotated through OP and the request is retried once the route is fresh.
 */
const proxyChat = async (body: OpenAIChatRequest, retries = ROTATE_RETRIES): Promise<Response> => {
  const response = await egressFetch(`${OC_SERVER}/api/experimental/openai/chat/completions`, {
    method: "POST",
    headers: ocHeaders(),
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const text = await response.text()
    const kind = classifyLimit(response.status, text)
    if (retries > 0 && kind !== undefined && kind !== "noop") {
      const rotation = await rotateEgress(kind, text)
      if (rotation.rotated) return proxyChat(body, retries - 1)
    }
    return new Response(text, { status: response.status, headers: { "content-type": "application/json" } })
  }
  if (body.stream !== true) {
    return new Response(await response.text(), { status: 200, headers: { "content-type": "application/json" } })
  }
  return new Response(response.body, {
    status: 200,
    headers: {
      "content-type": "text/event-stream; charset=utf-8",
      "cache-control": "no-cache",
      connection: "keep-alive",
    },
  })
}

/** The live model list of the gateway, so a changing free catalog needs no redeploy. */
const models = async (): Promise<Response> => {
  if (OC_SERVER !== "") {
    try {
      const response = await egressFetch(`${OC_SERVER}/api/model`, {
        headers: ocHeaders(),
        signal: AbortSignal.timeout(20_000),
      })
      const text = await response.text()
      if (!response.ok) {
        return new Response(text, { status: response.status, headers: { "content-type": "application/json" } })
      }
      const payload = JSON.parse(text) as { data?: Array<Record<string, any>> }
      const seen = new Set<string>()
      const data: Array<Record<string, unknown>> = []
      for (const item of payload.data ?? []) {
        const id = String(item.modelID ?? item.id ?? "")
        if (id === "" || seen.has(id)) continue
        seen.add(id)
        data.push({
          id,
          object: "model",
          created: 0,
          owned_by: String(item.providerID ?? "opencode"),
          name: item.name ?? id,
          ...(item.cost === undefined ? {} : { cost: item.cost }),
        })
      }
      return Response.json({ object: "list", data })
    } catch (error) {
      return Response.json({ error: { message: `model list unavailable: ${errorMessage(error)}` } }, { status: 502 })
    }
  }
  try {
    const response = await egressFetch(`${GATEWAY}/models`, {
      headers: { authorization: `Bearer ${API_KEY}`, accept: "application/json" },
      signal: AbortSignal.timeout(20_000),
    })
    const body = await response.text()
    return new Response(body, {
      status: response.status,
      headers: { "content-type": response.headers.get("content-type") ?? "application/json" },
    })
  } catch (error) {
    return Response.json({ error: { message: `model list unavailable: ${errorMessage(error)}` } }, { status: 502 })
  }
}

const server = Bun.serve({
  hostname: HOST,
  port: PORT,
  idleTimeout: 255,
  async fetch(request) {
    const url = new URL(request.url)
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return Response.json({ ok: true, service: "artex-opencode-sidecar", gateway: GATEWAY, provider: "opencode" })
    }
    if (request.method === "GET" && (url.pathname === "/v1/models" || url.pathname === "/models")) {
      return models()
    }
    if (request.method === "POST" && (url.pathname === "/v1/chat/completions" || url.pathname === "/chat/completions")) {
      let body: OpenAIChatRequest
      try {
        body = (await request.json()) as OpenAIChatRequest
      } catch {
        return badRequest("invalid JSON body")
      }
      if (typeof body?.model !== "string" || body.model === "" || !Array.isArray(body?.messages)) {
        return badRequest("model and messages are required")
      }
      try {
        if (OC_SERVER !== "") return await proxyChat(body)
        return body.stream ? streaming(body) : await complete(body)
      } catch (error) {
        if (error instanceof BadRequest) return badRequest(error.message)
        return Response.json(
          { error: { message: errorMessage(error), type: "provider_error", code: String(errorStatus(error) ?? 500) } },
          { status: 502 },
        )
      }
    }
    return Response.json({ error: { message: `not found: ${request.method} ${url.pathname}` } }, { status: 404 })
  },
})

console.error(
  `[sidecar] listening on http://${HOST}:${server.port} (provider: opencode, key: ${API_KEY === "public" ? "public (free tier)" : "from OPENCODE_API_KEY"}, gateway: ${GATEWAY})`,
)
