/**
 * 本机模型环回桥（loopback bridge）。
 *
 * memagent 只会说 OpenAI 兼容的 /chat/completions，而 DSH 的模型是进程内适配器，
 * 没有对外的 HTTP 端点。这个桥在 127.0.0.1 上开一个临时端口，把 memagent 的
 * 请求翻译成一次 `ctx.llm.stream()` 调用：
 *
 *   - 路由默认取 `agentDefaultModel.currentSelection()`，也就是你在界面里选的
 *     默认模型；如果插件在子进程环境里带了 x-dafeiyu-provider/model/effort
 *     头（来自当前会话的 agent.options），则以会话自己的选择为准。
 *   - 每次请求都重新读取选择，所以你在对话中途换模型，下一次记忆调用就跟着换。
 *   - 只监听回环地址，并且要求 Bearer 密钥；密钥每次进程启动随机生成，只通过
 *     子进程环境变量传给 memagent，不落盘。
 *
 * 失败一律返回 OpenAI 形状的错误 JSON，memagent 侧会归一化成 LLMError 并降级，
 * 不会让插件或宿主崩溃。
 *
 * @module @local/dsh-dafeiyu/bridge
 */

import http from 'node:http'
import { randomUUID } from 'node:crypto'

const MAX_BODY_BYTES = 1024 * 1024
const COMPLETION_PATHS = new Set(['/v1/chat/completions', '/chat/completions'])
// 0.1.4：embedding 透传（宿主 llm 服务目前没有 embedding 方法 → 501，Python 侧退回词面/模型打分）
const EMBEDDING_PATHS = new Set(['/v1/embeddings', '/embeddings'])

/** 读取并限制请求体大小。 */
function readBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0
    const chunks = []
    req.on('data', (chunk) => {
      size += chunk.length
      if (size > MAX_BODY_BYTES) {
        reject(new Error('request body too large'))
        req.destroy()
        return
      }
      chunks.push(chunk)
    })
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })
}

/** 把 OpenAI 的 messages 折叠成 memagent 实际使用的一段文本。 */
function foldMessages(messages) {
  const list = Array.isArray(messages) ? messages : []
  if (list.length === 1 && list[0]?.role === 'user') return String(list[0].content ?? '')
  return list.map((message) => {
    const role = typeof message?.role === 'string' ? message.role : 'user'
    const content = typeof message?.content === 'string'
      ? message.content
      : Array.isArray(message?.content)
        ? message.content.map((block) => block?.type === 'text' ? block.text : '').join('')
        : ''
    return `${role}: ${content}`
  }).join('\n\n')
}

/** 读取插件注入的会话路由（缺省时由调用方回落到默认选择）。 */
function routeFromHeaders(req) {
  const provider = req.headers['x-dafeiyu-provider']
  const model = req.headers['x-dafeiyu-model']
  const effort = req.headers['x-dafeiyu-effort']
  if (typeof provider !== 'string' || provider.trim() === '') return undefined
  if (typeof model !== 'string' || model.trim() === '') return undefined
  return {
    provider: provider.trim(),
    model: model.trim(),
    ...(typeof effort === 'string' && effort.trim() !== '' ? { reasoningEffort: effort.trim() } : {}),
  }
}

/**
 * 0.1.4：探测宿主 llm 服务是否有 embedding 能力（运行时形状探测，不依赖任何 @deepseek-ai 包）。
 * 今天 DSH 的 llm 服务只有 stream()，所以通常返回 null；宿主将来提供 embed()/embeddings.create()
 * 时自动点亮。返回 async (texts, {model}) => number[][]，或 null。
 */
function resolveEmbedFn(ctx) {
  const llm = ctx.get('llm')
  if (!llm || typeof llm !== 'object') return null
  const normalize = (result) => {
    const list = Array.isArray(result) ? result
      : Array.isArray(result?.data) ? result.data
        : Array.isArray(result?.embeddings) ? result.embeddings
          : Array.isArray(result?.vectors) ? result.vectors : null
    if (!list) throw new Error('unexpected embedding response shape')
    return list.map((item) => {
      const vec = Array.isArray(item) ? item : item?.embedding ?? item?.vector
      if (!Array.isArray(vec)) throw new Error('unexpected embedding item shape')
      return vec.map(Number)
    })
  }
  if (typeof llm.embed === 'function') {
    return async (texts, { model }) => normalize(await llm.embed({ input: texts, model }))
  }
  if (llm.embeddings && typeof llm.embeddings.create === 'function') {
    return async (texts, { model }) => normalize(await llm.embeddings.create({ input: texts, model }))
  }
  return null
}

/** 一次请求的完整输出（非流式；memagent 不读流）。 */
async function complete(ctx, { prompt, route, maxTokens, temperature, timeoutMs }) {
  const llm = ctx.get('llm')
  if (llm === undefined || typeof llm.stream !== 'function') {
    throw new Error('DSH llm service is unavailable')
  }
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(new Error(`bridge timeout after ${timeoutMs}ms`)), timeoutMs)
  let text = ''
  try {
    const stream = llm.stream({
      provider: route.provider,
      model: route.model,
      ...(route.reasoningEffort === undefined ? {} : { reasoningEffort: route.reasoningEffort }),
      messages: [{ role: 'user', content: [{ type: 'text', text: prompt }] }],
      ...(Number.isFinite(maxTokens) ? { maxTokens } : {}),
      ...(Number.isFinite(temperature) ? { temperature } : {}),
      signal: controller.signal,
    })
    for await (const chunk of stream) {
      if (chunk?.type === 'text-delta' && typeof chunk.text === 'string') text += chunk.text
      if (chunk?.type === 'finish' && chunk.reason?.kind !== undefined && chunk.reason.kind !== 'stop' && chunk.reason.kind !== 'length') {
        const failure = chunk.reason.failure
        throw new Error(`model call ended with ${chunk.reason.kind}${failure?.message ? `: ${failure.message}` : ''}`)
      }
    }
  } finally {
    clearTimeout(timer)
  }
  return text
}

/**
 * 启动环回桥。
 * @param ctx 插件上下文（用于读取 llm / agentDefaultModel 服务）
 * @param options.logger 宿主 logger
 * @param options.maxTokens 单次回答上限，默认 8192
 * @param options.timeoutMs 单次调用超时，默认 180000
 * @returns {{ baseURL: string, apiKey: string, hostEmbeddings: boolean, close: () => void }}
 */
export async function startLlmBridge(ctx, { logger, maxTokens = 8192, timeoutMs = 180000 } = {}) {
  const apiKey = randomUUID()
  const embedFn = resolveEmbedFn(ctx)
  const server = http.createServer(async (req, res) => {
    const respond = (status, payload) => {
      const body = JSON.stringify(payload)
      res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(body) })
      res.end(body)
    }
    let pathname = ''
    try {
      pathname = new URL(req.url ?? '/', 'http://127.0.0.1').pathname
    } catch {
      /* 非法 URL 下面统一 404 */
    }
    if (req.method !== 'POST' || !COMPLETION_PATHS.has(pathname)) {
      respond(404, { error: { message: 'not found', type: 'invalid_request_error' } })
      return
    }
    const auth = req.headers.authorization
    if (auth !== `Bearer ${apiKey}`) {
      respond(401, { error: { message: 'invalid api key', type: 'invalid_request_error' } })
      return
    }
    if (EMBEDDING_PATHS.has(pathname)) {
      // 0.1.4：OpenAI 形状的 /embeddings 透传。宿主没有 embedding 能力 → 501，
      // Python 侧（embed.py）归一化为 None 并退回词面；有能力则返回 {data:[{embedding}]}。
      if (embedFn === null) {
        respond(501, { error: { message: 'host llm service has no embedding capability', type: 'unsupported' } })
        return
      }
      try {
        const body = JSON.parse(await readBody(req))
        const input = Array.isArray(body.input) ? body.input.map((x) => String(x ?? '')) : [String(body.input ?? '')]
        const vectors = await embedFn(input, { model: body.model })
        respond(200, {
          object: 'list',
          model: String(body.model ?? ''),
          data: vectors.map((embedding, index) => ({ object: 'embedding', index, embedding })),
        })
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        if (typeof logger?.warn === 'function') logger.warn(`[dafeiyu/bridge] embeddings: ${message}`)
        respond(502, { error: { message, type: 'upstream_error' } })
      }
      return
    }
    try {
      const raw = await readBody(req)
      const body = JSON.parse(raw)
      const prompt = foldMessages(body.messages)
      if (prompt.trim() === '') throw new Error('empty prompt')
      let route = routeFromHeaders(req)
      if (route === undefined) {
        const selection = ctx.get('agentDefaultModel')?.currentSelection?.()
        if (selection === undefined || selection.provider === undefined || selection.model === undefined) {
          throw new Error('no current model selection is available')
        }
        route = selection
      }
      const text = await complete(ctx, {
        prompt,
        route,
        maxTokens: Number.isFinite(body.max_tokens) ? Math.min(Number(body.max_tokens), maxTokens) : maxTokens,
        temperature: body.temperature,
        timeoutMs,
      })
      respond(200, {
        id: `dafeiyu-${randomUUID()}`,
        object: 'chat.completion',
        created: Math.floor(Date.now() / 1000),
        model: route.model,
        choices: [{ index: 0, message: { role: 'assistant', content: text }, finish_reason: 'stop' }],
        usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      if (typeof logger?.warn === 'function') logger.warn(`[dafeiyu/bridge] ${message}`)
      respond(502, { error: { message, type: 'upstream_error' } })
    }
  })
  server.headersTimeout = timeoutMs + 5000
  server.requestTimeout = timeoutMs + 5000
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  const address = server.address()
  const port = typeof address === 'object' && address !== null ? address.port : 0
  return {
    baseURL: `http://127.0.0.1:${port}/v1`,
    apiKey,
    hostEmbeddings: embedFn !== null,
    close: () => {
      try { server.close() } catch { /* already closed */ }
    },
  }
}
