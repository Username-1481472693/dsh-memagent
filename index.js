/**
 * 大肥鱼记忆插件：把 memagent（Python + SQLite 成长型记忆系统）接入 DSH。
 *
 * 每轮：turn（取记忆/情绪/目标/内省/意图）→ 注入上下文 → 生成回复 → write 回写。
 * 主动：定时轮询 outbox，取出她主动想说的话，用 followup 唤醒对话。
 * 工具：fish —— 受控读写她的记忆系统（事实/目标/牵挂/信念/内省等）。
 *
 * 零宿主依赖设计：本地目录 bundle 无法解析安装内的 @deepseek-ai/* 包，
 * 本插件只依赖运行时的稳定形状（消息结构 / 工具定义 JSON Schema / 事件词表），
 * 这些形状以安装源码（dsh-llm message.ts、dsh-tools schema.ts、dsh-agent
 * runtime-types.ts）为权威，已在注释中标注对应出处。
 *
 * @module @local/dsh-dafeiyu
 */

import path from 'node:path'
import fs from 'node:fs'
import os from 'node:os'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import {
  runCli, resolveCwd, pickPython, extractUserText, extractAssistantText,
  renderContext, llmEnv, shutdownWorker,
} from './runner.js'
import { startLlmBridge } from './bridge.js'
import { archiveFolder } from './archive.js'

/** Loader 诊断用的插件名。 */
export const name = 'dafeiyu'

/** 0.1.2：版本号唯一来源是 package.json（describe 返回值也从这里读，不再手写）。 */
const PKG_VERSION = (() => {
  try {
    const req = createRequire(import.meta.url)
    return String(req('./package.json').version || '0.0.0')
  } catch {
    return '0.0.0'
  }
})()

/** 本插件依赖的宿主服务。 */
export const inject = ['agents', 'tools']

/** 本插件注入消息的 source kind。 */
export const SOURCE_KIND = 'dafeiyu'

/** 配置默认值（不导出 Config schema，避免引入 schemastery 双拷贝；
 *  加载器把补丁里的 config 原样传给 apply，这里做归一化与兜底）。 */
const DEFAULTS = {
  pythonPath: 'python',
  cwd: '',
  dbPath: '',
  turnEnabled: true,
  writeEnabled: true,
  proactiveEnabled: true,
  pulseEveryMs: 30 * 60 * 1000,
  timeoutMs: 30000,
  toolEnabled: true,
  llmBackend: '',
  llmBaseUrl: '',
  llmApiKey: '',
  llmCheapModel: '',
  llmStrongModel: '',
  bridgeEnabled: true,
  bridgeMaxTokens: 8192,
  sleepKeywords: '睡觉,晚安,睡了,去睡',
  archiveSource: '',
  archiveDir: '',
  archiveKeep: 40,
  // 0.1.4：常驻 worker（短命令免每次 spawn Python；出问题可设为 false 回退纯 spawn）
  workerEnabled: true,
}

/** 配置归一化。导出仅为可测试性：单测需要直接验证默认值与向后兼容兜底。 */
export function normalizeConfig(raw) {
  const c = { ...DEFAULTS, ...(raw && typeof raw === 'object' ? raw : {}) }
  if (typeof c.pythonPath !== 'string') c.pythonPath = DEFAULTS.pythonPath
  for (const key of ['cwd', 'dbPath', 'llmBackend', 'llmBaseUrl', 'llmApiKey',
    'llmCheapModel', 'llmStrongModel', 'sleepKeywords', 'archiveSource', 'archiveDir']) {
    if (typeof c[key] !== 'string') c[key] = DEFAULTS[key]
  }
  for (const key of ['turnEnabled', 'writeEnabled', 'proactiveEnabled', 'toolEnabled',
    'bridgeEnabled', 'workerEnabled']) {
    if (typeof c[key] !== 'boolean') c[key] = DEFAULTS[key]
  }
  const num = (v, fallback, min) => (Number.isFinite(Number(v)) && Number(v) >= min ? Number(v) : fallback)
  // pollIntervalMs 是 0.1.0 早期的字段名，已并入 pulseEveryMs。
  // 优先级：pulseEveryMs → pollIntervalMs → 默认值。旧字段只在「新字段缺失或非法」时兜底，
  // 这样老配置不会静默失效，新字段写错时也不会连带把用户原来的设置丢掉。
  // 必须读 raw 而不是 c：c 展开时已被 DEFAULTS.pulseEveryMs 填满，旧字段将永远轮不到。
  const rawPulse = (raw && typeof raw === 'object') ? raw.pulseEveryMs : undefined
  const legacyPulse = (raw && typeof raw === 'object') ? raw.pollIntervalMs : undefined
  c.pulseEveryMs = num(
    num(rawPulse, legacyPulse, 60000),
    DEFAULTS.pulseEveryMs,
    60000,
  )
  c.timeoutMs = num(c.timeoutMs, DEFAULTS.timeoutMs, 5000)
  c.bridgeMaxTokens = num(c.bridgeMaxTokens, DEFAULTS.bridgeMaxTokens, 256)
  // 0.1.2：管理工具口径——备份超过保留数量才删除，最低保留 10 份
  c.archiveKeep = num(c.archiveKeep, DEFAULTS.archiveKeep, 10)
  return c
}

/** 0.1.2 运行时设置文件（插件页 UI 读写、即时生效、与 cordis 配置解耦；
 *  存于数据目录，重启不丢）。 */
const SETTINGS_FILE = 'settings.json'

/** 0.1.2：AI 自行调整白名单（params 表键）。A 组（节奏+检索调优）+ B 组（记忆机制）。 */
export const AI_PARAM_KEYS = new Set([
  // A 组
  'pulse_quiet_start', 'pulse_quiet_end', 'pulse_min_gap_minutes', 'pulse_daily_cap',
  'pulse_recent_turn_gate_minutes', 'pulse_dedup_days', 'intent_daily_cap',
  'inject_char_budget', 'intent_inject_count', 'cluster_radius', 'match_threshold',
  'recall_limit_max', 'recall_turn_slots', 'rrf_k', 'rrf_w_lex', 'rrf_w_value',
  'bm25_k1', 'bm25_b', 'rrf_w_sem', 'recall_value_candidates',
  // B 组
  'temp_intent_days', 'sleep_decay_factor', 'cooldown_minutes', 'drive_abandon_days',
  'goal_dormant_days', 'goal_dormant_drive', 'belief_daily_cap', 'intent_keep_days',
])

/** E 组：fish 行为类通道（现状 AI 就能调 → 开关默认开，保持体感）。 */
export const AI_OP_KEYS = new Set(['pulseEveryMs', 'sleepWords'])

/** 触发器类运行时键（aiAdjust 里额外允许的键，默认关）。 */
export const AI_RUNTIME_KEYS = new Set(['idle', 'schedule'])

/** 0.1.4：语义检索四档位（settings.json → 子进程环境变量 MEMAGENT_EMBED_BACKEND）。 */
export const EMBED_BACKENDS = ['stub', 'dsh', 'openai', 'local']
/** 0.1.4：本地模型档默认模型（CPU 可跑的中文小模型）。 */
export const DEFAULT_LOCAL_MODEL = 'BAAI/bge-small-zh-v1.5'

const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/

/**
 * 0.1.2：模型/子进程时间预算（统一口径，避免「子进程先被杀、内部 LLM 还在等」）。
 *  - Python 单次模型调用上限 MEMAGENT_LLM_TIMEOUT = 120s
 *  - 模型环回桥单次调用上限 135s（比 Python 侧多 15s，让 Python 先拿到结构化超时）
 *  - turn 子进程 150s（> 120s + Python 启动/检索开销）：慢模型下不再半路被杀、注入不丢
 *  - pulse 子进程 150s（内部 strong_call 同样有 120s 上限）
 *  - daily 子进程 600s：run_daily 多步都可能走 LLM（filter 逐条 / extract / reconstruct /
 *    curiosity / reflection / dream / goals），240s 在对话稍多时必然不够。
 */
export const LLM_TIMEOUT_MS = 120000
export const BRIDGE_TIMEOUT_MS = 135000
export const TURN_TIMEOUT_MS = 150000
export const PULSE_TIMEOUT_MS = 150000
export const DAILY_TIMEOUT_MS = 600000
/** 0.1.4：一键配置本地模型（pip 安装 + 首次下载模型）最长等待。 */
export const EMBED_INSTALL_TIMEOUT_MS = 300000

/** 本地时间戳（无时区，YYYY-MM-DDTHH:MM:SS）——与 Python 的 datetime.now().isoformat()
 *  口径一致。**不要用 toISOString()**：那是 UTC，凌晨会被 slice 成「前一天」。 */
export function localStamp(d = new Date()) {
  const pad = (v) => String(v).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/** 本地日期（YYYY-MM-DD）。 */
export function localDate(d = new Date()) {
  return localStamp(d).slice(0, 10)
}

/**
 * 定时任务「到点/错过」判定（纯函数，可单测）。
 *
 * 每个启用任务最近一次应触发的时刻：
 *  - 今天的 h:m 已过 → 今天 h:m；
 *  - 今天的还没到 → 昨天 h:m（那一刻属于最近一轮；错过它也算错过）。
 * catchUp=true：最近一次应触发时刻之后还没整理过 → 触发（含跨天补跑：昨天 23:30
 *   没跑、今天 09:00 才开机，最近一次应触发 = 昨天 23:30，lastDaily 更早 → 补跑）。
 * catchUp=false：只在到点后的容差窗口（CATCHUP_GRACE_MS）内触发；错过不补。
 *
 * @param tasks 归一化后的任务列表 [{time, enabled}]
 * @param now 当前时间（ms）
 * @param lastDaily 上次整理时间（ms；未知传 null）
 * @param catchUp 是否允许补跑
 * @returns {{ task, dueAt } | null} 命中的任务
 */
export const CATCHUP_GRACE_MS = 5 * 60 * 1000
export function pickDueTask(tasks, now, lastDaily, catchUp) {
  const nowDate = new Date(now)
  let best = null
  for (const task of tasks || []) {
    if (!task || task.enabled === false || typeof task.time !== 'string' || !TIME_RE.test(task.time)) continue
    const [h, m] = task.time.split(':').map(Number)
    const due = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate(), h, m, 0, 0)
    const todayDue = due.getTime()
    const missed = todayDue > now // 今天的还没到
    if (missed) due.setDate(due.getDate() - 1) // 最近一次应触发是昨天
    const dueAt = due.getTime()
    // 首次安装（无任何整理记录）：只认「今天的到点」，不把昨天当成错过而立刻补跑
    if (missed && (lastDaily === null || lastDaily === undefined)) continue
    if (!catchUp && now - dueAt > CATCHUP_GRACE_MS) continue // 不补跑：错过就不算
    if (lastDaily !== null && lastDaily !== undefined && lastDaily >= dueAt) continue // 这个点之后已整理过
    if (!best || dueAt > best.dueAt) best = { task, dueAt }
  }
  return best
}

/**
 * 空闲自动整理是否该触发（纯函数，可单测）。
 * maxOncePerDay=true：当天整理过就不再触发；false：每次空闲达标都可整理（仍受 onlyPending 约束）。
 */
export function idleDue(idle, now, lastActivityAt, ranTodayNow) {
  if (!idle || idle.enabled === false) return false
  if (idle.maxOncePerDay && ranTodayNow) return false
  return now - lastActivityAt >= (Number(idle.minutes) || 240) * 60000
}

/** 保存位置列表校验（bridge 与 fish_admin 同一口径，导出仅为可测试性）。 */
export function autoDailyRetryAllowed(failureDay, failureCount, today, maxAttempts = 1) {
  if (!failureDay || failureDay !== today) return true // 换天：重新允许
  return !(Number(failureCount) >= maxAttempts)
}

/** 0.1.2：turn 注入/回写用的子进程超时（独立于通用工具超时，>= Python 内部 LLM 预算）。 */
export function turnTimeoutMs(base) {
  const n = Number(base)
  return Math.max(Number.isFinite(n) ? n : 0, TURN_TIMEOUT_MS)
}

export function validateSaveLocations(input) {
  if (!Array.isArray(input) || input.length === 0) {
    return { ok: false, code: 'bad-locations', message: 'saveLocations 必须是非空数组 [{path,enabled}]，path 非空' }
  }
  const locs = []
  for (const loc of input) {
    if (!loc || typeof loc.path !== 'string' || loc.path.trim() === '') {
      return { ok: false, code: 'bad-locations', message: '每个保存位置必须有非空 path' }
    }
    locs.push({ path: loc.path.trim(), enabled: loc.enabled !== false })
  }
  if (!locs.some((loc) => loc.enabled)) {
    return { ok: false, code: 'no-enabled-location', message: '至少需要一个启用的保存位置' }
  }
  return { ok: true, locs }
}

/** 0.1.4：语义检索设置 → 子进程环境变量（只注入有值的字段；stub 也显式注入，覆盖旧环境）。 */
export function embedEnvOf(embed) {
  const e = (embed && typeof embed === 'object') ? embed : {}
  const env = { MEMAGENT_EMBED_BACKEND: EMBED_BACKENDS.includes(e.backend) ? e.backend : 'stub' }
  if (typeof e.baseUrl === 'string' && e.baseUrl.trim() !== '') env.MEMAGENT_EMBED_BASE_URL = e.baseUrl.trim()
  if (typeof e.apiKey === 'string' && e.apiKey !== '' && e.apiKey !== '****') env.MEMAGENT_EMBED_API_KEY = e.apiKey
  if (typeof e.model === 'string' && e.model.trim() !== '') env.MEMAGENT_EMBED_MODEL = e.model.trim()
  if (typeof e.localModel === 'string' && e.localModel.trim() !== '') env.MEMAGENT_EMBED_LOCAL_MODEL = e.localModel.trim()
  env.MEMAGENT_EMBED_LLM_TRIGGER = e.llmTrigger === 'always' ? 'always' : 'weak'
  const candidates = Number(e.llmCandidates)
  env.MEMAGENT_EMBED_LLM_CANDIDATES = String(Number.isInteger(candidates) && candidates >= 10 && candidates <= 100 ? candidates : 30)
  if (e.llmScoring === true) env.MEMAGENT_EMBED_LLM_SCORE = '1'
  return env
}

/**
 * 0.1.4：语义检索设置的严格校验（设置桥 set-runtime 用；与 normalizeRuntimeSettings 的宽松归一化同口径）。
 * - backend 必须是四档之一；
 * - openai 档必须有 http(s):// 地址与模型名；
 * - 密钥提交 '****'（掩码原样）时沿用当前值，不覆盖；
 * - 模型打分候选条数 10~100。
 */
export function validateEmbedSettings(input, current) {
  const c = (current && typeof current === 'object') ? current : {}
  const e = (input && typeof input === 'object') ? input : {}
  const backendId = EMBED_BACKENDS.includes(e.backend) ? e.backend : 'stub'
  const baseUrl = typeof e.baseUrl === 'string' ? e.baseUrl.trim() : ''
  const model = typeof e.model === 'string' ? e.model.trim() : ''
  const localModel = (typeof e.localModel === 'string' && e.localModel.trim() !== '')
    ? e.localModel.trim()
    : DEFAULT_LOCAL_MODEL
  const apiKey = (typeof e.apiKey === 'string' && e.apiKey !== '' && e.apiKey !== '****')
    ? e.apiKey
    : (typeof c.apiKey === 'string' ? c.apiKey : '')
  if (backendId === 'openai') {
    if (!/^https?:\/\/\S+$/iu.test(baseUrl)) {
      return { ok: false, code: 'bad-embed-url', message: 'OpenAI 兼容端点需要以 http:// 或 https:// 开头的地址（例如 http://127.0.0.1:11434/v1）' }
    }
    if (model === '') {
      return { ok: false, code: 'bad-embed-model', message: 'OpenAI 兼容端点需要填写 embedding 模型名（例如 bge-m3）' }
    }
  }
  const candidates = Number(e.llmCandidates)
  if (!Number.isInteger(candidates) || candidates < 10 || candidates > 100) {
    return { ok: false, code: 'bad-embed-candidates', message: '模型打分的候选条数必须是 10~100 的整数' }
  }
  return {
    ok: true,
    embed: {
      backend: backendId,
      baseUrl,
      apiKey,
      model,
      localModel,
      llmScoring: e.llmScoring === true,
      llmTrigger: e.llmTrigger === 'always' ? 'always' : 'weak',
      llmCandidates: candidates,
    },
  }
}

/** 0.1.4：常见「本机部署的大模型 / 小模型」服务的 OpenAI 兼容端点探测表（只探 127.0.0.1）。 */
export const LOCAL_SERVER_PROBES = [
  { kind: 'ollama', modelsPath: '/api/tags', openaiBase: 'http://127.0.0.1:11434/v1' },
  { kind: 'lm-studio', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:1234/v1' },
  { kind: 'llama.cpp', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:8080/v1' },
  { kind: 'vllm', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:8000/v1' },
  { kind: 'text-generation-webui', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:5000/v1' },
  { kind: 'koboldcpp', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:5001/v1' },
  { kind: 'jan', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:1337/v1' },
  { kind: 'gpt4all', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:4891/v1' },
]
/** 模型名像 embedding 模型的启发式（用于扫描结果里给「用这个」按钮排前/标出）。 */
const EMBED_MODEL_RE = /embed|bge|(?:^|[^a-z0-9])m3(?:$|[^a-z0-9])|nomic|minilm|(?:^|[^a-z0-9])e5(?:$|[^a-z0-9])|gte|jina|snowflake|arctic|bce|text2vec|m3e|conan|stella/iu
export function looksLikeEmbeddingModel(id) {
  return EMBED_MODEL_RE.test(String(id || ''))
}

/** 从 Ollama /api/tags 或 OpenAI 兼容 /v1/models 的响应里抽模型 id。 */
function modelIdsOf(json) {
  const out = []
  const push = (v) => { if (typeof v === 'string' && v.trim() !== '' && !out.includes(v.trim())) out.push(v.trim()) }
  if (json && Array.isArray(json.models)) {
    for (const m of json.models) push(typeof m === 'string' ? m : (m?.model ?? m?.name ?? m?.id))
  }
  if (json && Array.isArray(json.data)) {
    for (const m of json.data) push(typeof m === 'string' ? m : (m?.id ?? m?.name))
  }
  return out
}

/**
 * 0.1.4：扫描本机已部署的模型服务（Ollama / LM Studio / llama.cpp / vLLM / …）。
 * 只读探测、超时很短（默认 800ms/个，全部并行）；extraUrls 里可传用户当前填的地址。
 * 返回 [{kind, url(OpenAI 兼容 base), models:[{id, embeddingLike}]}]。fetchImpl 可注入便于测试。
 */
export async function scanLocalServers({ extraUrls = [], timeoutMs = 800, fetchImpl = fetch, probes = LOCAL_SERVER_PROBES } = {}) {
  const targets = probes.map((p) => ({ ...p }))
  for (const raw of extraUrls) {
    if (typeof raw !== 'string' || raw.trim() === '') continue
    let origin = ''
    try { origin = new URL(raw.trim()).origin } catch { continue }
    if (!origin || origin === 'null') continue
    if (targets.some((t) => t.openaiBase === `${origin}/v1`)) continue
    targets.push({ kind: 'custom', modelsPath: '/v1/models', openaiBase: `${origin}/v1` })
  }
  const probe = async (t) => {
    const root = t.openaiBase.replace(/\/v1$/u, '')
    try {
      const r = await fetchImpl(root + t.modelsPath, { signal: AbortSignal.timeout(timeoutMs) })
      if (!r.ok) return null
      const ids = modelIdsOf(await r.json())
      if (ids.length === 0) return null
      return {
        kind: t.kind, url: t.openaiBase,
        models: ids.map((id) => ({ id, embeddingLike: looksLikeEmbeddingModel(id) })),
      }
    } catch { return null }
  }
  const results = await Promise.all(targets.map(probe))
  return results.filter(Boolean)
}

/** 解析 meta.last_daily / lastAutoDaily.at 这类「本地裸时间」为 ms；非法返回 null。 */
export function parseLocalStamp(value) {
  if (typeof value !== 'string' || value.trim() === '') return null
  // 只接受无时区的本地裸时间；带 Z/偏移的旧值（0.1.2 写过的 UTC）按 UTC 解析兜底
  const ms = Date.parse(value)
  return Number.isFinite(ms) ? ms : null
}

/** 0.1.2：定时任务稳定 id。锁挂在 id 上而不是数组下标——删除/重排任务后
 *  锁仍跟着原来那个任务走，不会错位，也不能靠换下标绕过。 */
const TASK_ID_RE = /^[\w-]{1,24}$/
const newTaskId = () => `t${randomUUID().replace(/-/g, '').slice(0, 8)}`
const validTaskId = (id) => (typeof id === 'string' && TASK_ID_RE.test(id) ? id : '')

/** 定时任务列表归一化：非法时间丢弃；空列表回落到默认 23:30；保留/补发稳定 id。 */
export function normalizeScheduleTasks(tasks) {
  const list = Array.isArray(tasks) ? tasks : []
  const out = []
  const used = new Set()
  for (let i = 0; i < list.length; i++) {
    const t = list[i]
    if (!t || typeof t.time !== 'string' || !TIME_RE.test(t.time)) continue
    let id = validTaskId(t.id)
    if (!id || used.has(id)) {
      // 旧配置没有 id：按「下标 + 时间」生成确定性 id，保证同一份配置每次归一化
      // 得到同一个 id（否则每次调用都是随机 id，锁就永远对不上任务）。
      id = `t-${i}-${t.time.replace(':', '')}`
      let n = 1
      while (used.has(id)) id = `t-${i}-${t.time.replace(':', '')}-${n++}`
    }
    used.add(id)
    out.push({ id, time: t.time, enabled: t.enabled !== false })
  }
  if (out.length === 0) return [{ id: 't-default-2330', time: '23:30', enabled: true }]
  return out
}

/**
 * 0.1.2：把「外部提交的任务列表」与当前任务列表对账，尽量让同一个任务保持同一个 id。
 *  - 提交项带合法 id → 沿用该 id（锁跟着它）；
 *  - 没带 id（旧客户端 / 旧配置）→ 优先继承同下标且时间相同的当前任务 id，
 *    否则继承同时间且未被占用的当前任务 id，再否则发新 id。
 * 这样旧前端提交的 tasks 不会让锁丢失，AI 也无法通过省略 id 把被锁任务伪装成新任务。
 */
export function reconcileScheduleTasks(incoming, current) {
  const cur = (Array.isArray(current) ? current : []).filter((t) => t && validTaskId(t.id))
  const claimed = new Set()
  const list = Array.isArray(incoming) ? incoming : []
  const out = []
  for (let i = 0; i < list.length; i++) {
    const t = list[i]
    if (!t || typeof t.time !== 'string' || !TIME_RE.test(t.time)) continue
    let id = validTaskId(t.id)
    if (id && cur.some((c) => c.id === id)) {
      if (claimed.has(id)) id = ''
    } else {
      id = ''
    }
    if (!id) {
      const sameIdx = cur[i]
      if (sameIdx && !claimed.has(sameIdx.id) && sameIdx.time === t.time) id = sameIdx.id
      else {
        const same = cur.find((c) => !claimed.has(c.id) && c.time === t.time)
        if (same) id = same.id
      }
    }
    if (!id) id = newTaskId()
    claimed.add(id)
    out.push({ id, time: t.time, enabled: t.enabled !== false })
  }
  if (out.length === 0) return [{ id: newTaskId(), time: '23:30', enabled: true }]
  return out
}

/** 0.1.2：清掉指向已不存在任务的 schedule.<id> 锁（保留 schedule 总锁与其他锁）。 */
export function pruneScheduleLocks(locks, tasks) {
  const ids = new Set((tasks || []).map((t) => t && t.id).filter(Boolean))
  const out = {}
  for (const [k, v] of Object.entries(locks || {})) {
    const m = /^schedule\.(.+)$/.exec(k)
    // 任务级锁的键是 schedule.<任务 id>；指向不存在任务的（含旧版数字下标锁）一律清掉。
    if (m && !ids.has(m[1])) continue
    out[k] = v
  }
  return out
}

/** 运行时设置归一化（导出仅为可测试性）。fallbackDir：无保存位置时的默认主位置。 */
export function normalizeRuntimeSettings(raw, fallbackDir, fallbackKeep) {
  const s = (raw && typeof raw === 'object') ? raw : {}
  const numInt = (v, fb, lo, hi) => (Number.isInteger(v) && v >= lo && v <= hi ? v : fb)
  const keep = numInt(s.archiveKeep, numInt(fallbackKeep, 40, 10, 500), 10, 500)
  const rawLocs = Array.isArray(s.saveLocations) ? s.saveLocations : []
  const locs = []
  for (const loc of rawLocs) {
    if (loc && typeof loc.path === 'string' && loc.path.trim() !== '') {
      locs.push({ path: loc.path.trim(), enabled: loc.enabled !== false })
    }
  }
  const saveLocations = locs.length > 0
    ? locs
    : [{ path: String(fallbackDir || ''), enabled: true }]
  // 0.1.2：至少保留一个启用的保存位置——否则 activeSaveDirs() 为空，所有归档挂掉。
  // 全禁用时强制把第一个置为启用（读侧兜底，坏状态自愈）。
  if (!saveLocations.some((loc) => loc.enabled)) saveLocations[0].enabled = true
  const triggers = {
    keyword: { enabled: s.triggers?.keyword?.enabled !== false },
    idle: {
      enabled: s.triggers?.idle?.enabled !== false,
      minutes: numInt(s.triggers?.idle?.minutes, 240, 30, 10080),
      onlyPending: s.triggers?.idle?.onlyPending !== false,
      maxOncePerDay: s.triggers?.idle?.maxOncePerDay !== false,
    },
    scheduled: {
      enabled: s.triggers?.scheduled?.enabled !== false,
      // 0.1.2：任务带稳定 id；旧版按下标的 schedule.<i> 锁会在下面迁移到任务 id
      tasks: normalizeScheduleTasks(s.triggers?.scheduled?.tasks),
      catchUp: s.triggers?.scheduled?.catchUp !== false,
    },
  }
  const notices = {
    chat: s.notices?.chat !== false,
    badge: s.notices?.badge !== false,
    desktop: s.notices?.desktop !== false,
  }
  const aiAdjust = {}
  const rawAdjust = (s.aiAdjust && typeof s.aiAdjust === 'object') ? s.aiAdjust : {}
  for (const key of [...AI_PARAM_KEYS, ...AI_OP_KEYS, ...AI_RUNTIME_KEYS]) {
    if (rawAdjust[key] === true || rawAdjust[key] === false) aiAdjust[key] = rawAdjust[key]
  }
  const locks = {}
  const rawLocks = (s.locks && typeof s.locks === 'object') ? s.locks : {}
  for (const [key, val] of Object.entries(rawLocks)) {
    if (val === true && /^[\w.#-]{1,64}$/.test(key)) locks[key] = true
  }
  // 0.1.2：旧下标锁 → 任务 id 锁（幂等），再清掉指向已不存在任务的 id 锁。
  triggers.scheduled.tasks.forEach((task, i) => {
    const legacy = `schedule.${i}`
    if (locks[legacy]) {
      locks[`schedule.${task.id}`] = true
      delete locks[legacy]
    }
  })
  for (const key of Object.keys(locks)) {
    if (!key.startsWith('schedule.')) continue
    const target = key.slice('schedule.'.length)
    if (/^\d+$/.test(target) || !triggers.scheduled.tasks.some((t) => t.id === target)) delete locks[key]
  }
  // 0.1.4：语义检索设置（档位 / 端点 / 模型 / 模型打分开关）。存 settings.json，每次 spawn 时
  // 由 embedEnvOf 注入环境变量 → 改档位立即生效、无需重载插件。读侧宽松归一化，写侧严格校验。
  const rawEmbed = (s.embed && typeof s.embed === 'object') ? s.embed : {}
  const embed = {
    backend: EMBED_BACKENDS.includes(rawEmbed.backend) ? rawEmbed.backend : 'stub',
    baseUrl: typeof rawEmbed.baseUrl === 'string' ? rawEmbed.baseUrl.trim() : '',
    apiKey: typeof rawEmbed.apiKey === 'string' ? rawEmbed.apiKey : '',
    model: typeof rawEmbed.model === 'string' ? rawEmbed.model.trim() : '',
    localModel: (typeof rawEmbed.localModel === 'string' && rawEmbed.localModel.trim() !== '')
      ? rawEmbed.localModel.trim()
      : DEFAULT_LOCAL_MODEL,
    llmScoring: rawEmbed.llmScoring === true,
    llmTrigger: rawEmbed.llmTrigger === 'always' ? 'always' : 'weak',
    llmCandidates: numInt(rawEmbed.llmCandidates, 30, 10, 100),
  }
  return { saveLocations, archiveKeep: keep, triggers, notices, aiAdjust, locks, embed }
}

/** 睡觉触发词表：用户说出其中任一词，本轮结束后跑一次 daily。 */
function splitWords(text) {
  return String(text ?? '').split(/[,，、;；\s]+/u)
    .map((word) => word.trim())
    .filter((word) => word !== '' && !word.startsWith('#'))
}

/** 去掉注释：整行注释（# 或 // 开头）丢弃，行尾 `# 备注` 也一并截掉。 */
function stripComments(text) {
  return String(text ?? '')
    .replace(/^\uFEFF/u, '')
    .split(/\r?\n/u)
    .map((line) => line.replace(/\s#.*$/u, '').replace(/\s\/\/.*$/u, ''))
    .filter((line) => {
      const trimmed = line.trim()
      return trimmed !== '' && !trimmed.startsWith('#') && !trimmed.startsWith('//')
    })
    .join('\n')
}

/**
 * 触发词的可外部覆盖文件（数据目录下的 sleep-keywords.txt）：
 * 一行一个词，或用逗号/空格分隔；# 开头为注释。
 * 存在且含有效词时优先于 config.sleepKeywords——改词表不必动 profile 的
 * cordis.patch.yml，也不必重启（每次判断都重新读盘）。
 */
const SLEEP_FILE = 'sleep-keywords.txt'

function sleepFileOf(dataRoot) {
  return dataRoot ? path.join(dataRoot, SLEEP_FILE) : ''
}

function readSleepFile(dataRoot) {
  const file = sleepFileOf(dataRoot)
  if (!file) return ''
  try {
    if (!fs.existsSync(file)) return ''
    return stripComments(fs.readFileSync(file, 'utf8'))
  } catch {
    return ''
  }
}

/** 首次运行把默认词表落成可直接编辑的文件（已存在则不动，避免覆盖用户改动）。 */
function ensureSleepFile(dataRoot, config, logger) {
  const file = sleepFileOf(dataRoot)
  if (!file) return
  try {
    if (fs.existsSync(file)) return
    fs.mkdirSync(dataRoot, { recursive: true })
    const body = [
      '# 大肥鱼 · 睡觉触发词',
      '# 说出下面任意一个词，这一轮结束后她会做一次当日整理，并把记忆归档成 zip。',
      '# 一行一个词，也可以写成「睡觉,晚安」这种逗号分隔。# 开头是注释，随便加。',
      '# 此文件优先于插件配置里的 sleepKeywords；删掉本文件即恢复插件默认值。',
      '',
      ...splitWords(config.sleepKeywords),
      '',
    ].join('\n')
    fs.writeFileSync(file, body, 'utf8')
    if (typeof logger === 'function') logger(`[dafeiyu] 已生成触发词文件：${file}`)
  } catch {
    /* 生成失败不影响默认词表生效 */
  }
}

function sleepWords(config, dataRoot) {
  const fromFile = splitWords(readSleepFile(dataRoot))
  if (fromFile.length > 0) return fromFile
  return splitWords(config.sleepKeywords)
}

export function isSleepText(config, text, dataRoot) {
  const normalized = String(text ?? '').trim()
  if (normalized === '') return false
  return sleepWords(config, dataRoot).some((word) => {
    if (normalized === word) return true
    // 0.1.2：只容忍词后的语气/标点尾巴（「睡觉吧」「晚安啦~」「睡觉了！」），
    // 不再把「睡觉2026」「晚安家人们」这类带实义后缀的句子当成触发词。
    if (!normalized.startsWith(word)) return false
    const tail = normalized.slice(word.length)
    if (tail.length > 4) return false
    return /^[\s,，。.!！?？~～…、了吧啦呀啊哦喔噢呢哈嘛噢呐哪哟]*$/u.test(tail)
  })
}

/** 会话自身的模型路由：优先跟随该会话当前选择，缺失时由桥回落到默认选择。 */
function routeEnv(agent) {
  const provider = agent?.options?.provider
  const model = agent?.options?.model
  const effort = agent?.options?.reasoningEffort
  if (typeof provider !== 'string' || provider.trim() === '') return {}
  if (typeof model !== 'string' || model.trim() === '') return {}
  return {
    MEMAGENT_LLM_PROVIDER: provider.trim(),
    MEMAGENT_LLM_MODEL_ROUTE: model.trim(),
    ...(typeof effort === 'string' && effort.trim() !== ''
      ? { MEMAGENT_LLM_EFFORT: effort.trim() }
      : {}),
  }
}

function log(ctx, level, ...args) {
  const logger = ctx && ctx.logger
  if (logger && typeof logger[level] === 'function') {
    logger[level](...args)
  } else {
    const fn = console[level] || console.log
    fn('[dafeiyu]', ...args)
  }
}

/** deepFreeze：对齐 dsh-llm message.ts 的不可变消息约定。 */
function deepFreeze(value) {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const v of Object.values(value)) deepFreeze(v)
    Object.freeze(value)
  }
  return value
}

/** createUserMessage 的本地等价（dsh-llm/src/message.ts:221-228）：
 *  { role:'user', content, source, id: uuid }，克隆后深度冻结。 */
function createUserMessage(input) {
  return deepFreeze({ ...structuredClone(input), role: 'user', id: randomUUID() })
}

/** delegationDepthOf 的本地等价（dsh-subagent/lib/index.js）：
 *  max(session.header.delegationDepth, agent.options.subagentDepth)。 */
function delegationDepthOf(agent) {
  const runtime = agent.options?.subagentDepth
  if (runtime !== undefined && (!Number.isSafeInteger(runtime) || runtime < 0)) {
    throw new TypeError('agent subagentDepth must be a non-negative safe integer')
  }
  return Math.max(agent.session?.header?.delegationDepth ?? 0, runtime ?? 0)
}

/** 组装一次调用所需的运行环境（cwd + 模型端点变量）。 */
function runtime(config, moduleDir) {
  const cwd = resolveCwd(config, moduleDir)
  const env = llmEnv(config)
  return { cwd, env }
}

/** 工具定义所需的已编译 JSON Schema（dsh-tools schema.ts
 *  parameterSchemaSpecToJsonSchema / valueSchemaSpecToJsonSchema 的编译结果形状）。 */
const TOOL_PARAMETERS = {
  type: 'object',
  properties: {
    op: {
      type: 'string',
      enum: ['recall', 'goals', 'goal_tree', 'reflections', 'growth', 'facts',
        'fact_set', 'fact_unset', 'fact_rollback', 'intents', 'care_list',
        'care_add', 'care_resolve', 'beliefs', 'belief_approve', 'belief_reject',
        'params_show', 'params_set', 'pulse', 'daily', 'backup', 'pulse_every',
        'sleep_words', 'schedule', 'recall_feedback', 'hook_feedback'],
      description: 'Operation to run against the memory system.',
    },
    query: { type: 'string', description: 'Recall query text (op=recall).' },
    key: { type: 'string', description: 'Fact key (op=fact_set/fact_unset/fact_rollback) or parameter key (op=params_set).' },
    value: { type: 'string', description: 'Fact value (op=fact_set; question-like values are rejected) or parameter value (op=params_set) or JSON object string (op=schedule action=set).' },
    reason: { type: 'string', description: 'Required for op=params_set: why the assistant adjusts this parameter and what effect it expects. Written to the audit log (source=ai) and rollback-able.' },
    action: {
      type: 'string',
      enum: ['get', 'set'],
      description: 'op=schedule: get reads consolidation trigger config; set writes it (JSON in value).',
    },
    topic: { type: 'string', description: 'Care topic, de-identified (op=care_add).' },
    days: { type: 'integer', description: 'Expiry in days from now (op=care_add).' },
    salience: { type: 'number', description: 'Salience 0~1 (op=care_add).' },
    id: { type: 'integer', description: 'Care thread, belief candidate, or recalled node id (op=recall_feedback).' },
    verdict: {
      type: 'string',
      enum: ['adopted', 'ignored', 'corrected'],
      description: 'op=recall_feedback: adopted 采纳这条记忆（importance 轻微上调）；ignored 忽略（轻微下调）；corrected 纠正（需同时给 detail=纠正后的内容，旧版进版本链）。',
    },
    hook_id: { type: 'integer', description: 'Hook id (op=hook_feedback).' },
    detail: { type: 'string', description: 'op=recall_feedback 且 verdict=corrected 时：纠正后的记忆内容。' },
    status: {
      type: 'string',
      enum: ['pending', 'active', 'injected', 'done', 'dropped', 'resolved', 'dormant', 'approved', 'rejected'],
      description: 'Optional status filter for list operations.',
    },
    limit: { type: 'integer', description: 'Result count limit for reflections (default 10).' },
    minutes: { type: 'integer', description: 'pulse_every: 主动开口的间隔分钟数（5~1440）。' },
    words: {
      type: 'string',
      description: 'sleep_words: 新的睡觉触发词，逗号/空格分隔；留空表示恢复默认词表。'
        + '写入后会保存到记忆数据目录的 sleep-keywords.txt，持久生效。',
    },
    mode: {
      type: 'string',
      enum: ['replace', 'add', 'remove'],
      description: 'sleep_words: replace 覆盖整份词表（默认）；add 追加；remove 删掉指定词。',
    },
  },
  required: ['op'],
}

const TOOL_OUTPUT_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  properties: {
    ok: { type: 'boolean' },
    text: { type: 'string' },
    command: { type: 'string' },
  },
  required: ['ok', 'text', 'command'],
}

/** fish 工具的只读操作（并发安全、卡片类型）。 */
const READ_OPS = new Set(['recall', 'goals', 'goal_tree', 'reflections', 'growth', 'facts',
  'intents', 'care_list', 'beliefs', 'params_show', 'pulse'])

/** op → memagent CLI 参数映射（薄封装，校验/安全闸都在 CLI 侧）。 */
const TOOL_OPS = {
  recall: (a) => ['recall', a.query || ''],
  goals: () => ['goal', 'list'],
  goal_tree: () => ['goal', 'tree'],
  reflections: (a) => ['reflection', 'show', ...(a.limit ? ['--limit', String(a.limit)] : [])],
  growth: () => ['growth', 'show'],
  facts: () => ['fact', 'list'],
  fact_set: (a) => ['fact', 'set', a.key || '', a.value || ''],
  fact_unset: (a) => ['fact', 'unset', a.key || ''],
  fact_rollback: (a) => ['fact', 'rollback', a.key || ''],
  intents: (a) => ['intent', 'list', ...(a.status ? ['--status', a.status] : [])],
  care_list: (a) => ['care', 'list', ...(a.status ? ['--status', a.status] : [])],
  care_add: (a) => ['care', 'add', '--topic', a.topic || '',
    ...(a.days ? ['--days', String(a.days)] : []),
    ...(a.salience !== undefined ? ['--salience', String(a.salience)] : [])],
  care_resolve: (a) => ['care', 'resolve', String(a.id)],
  beliefs: (a) => ['belief', 'list', ...(a.status ? ['--status', a.status] : [])],
  belief_approve: (a) => ['belief', 'approve', String(a.id)],
  belief_reject: (a) => ['belief', 'reject', String(a.id)],
  params_show: () => ['params', 'show'],
  daily: () => ['daily'],
  recall_feedback: (a) => ['feedback', String(a.id), String(a.verdict || ''),
    ...(a.detail ? ['--detail', String(a.detail)] : [])],
  hook_feedback: (a) => ['hook', 'feedback', String(a.hook_id),
    String(a.verdict) === 'ignored' ? '--ignored' : '--adopted'],
}

/** fish_admin 工具：记忆库管理（0.1.2 收敛：只读查看 + 导出 + 保存位置/保留份数）。 */
const ADMIN_TOOL_PARAMETERS = {
  type: 'object',
  properties: {
    op: {
      type: 'string',
      enum: ['export', 'nodes', 'replay', 'storage', 'storage_update'],
      description: 'Administrative operation on the memory store.',
    },
    id: { type: 'integer', description: 'Node id (op=replay).' },
    subtree: {
      type: 'boolean',
      description: 'Include descendant nodes (op=replay).',
    },
    type: {
      type: 'string',
      enum: ['root', 'trunk', 'branch', 'leaf', 'self', 'interest'],
      description: 'Filter node type (op=nodes).',
    },
    status: {
      type: 'string',
      enum: ['active', 'superseded', 'suppressed', 'archived', 'stale'],
      description: 'Filter node status (op=nodes).',
    },
    protect: { type: 'integer', description: 'Filter protect_level (op=nodes).' },
    value: {
      type: 'string',
      description: 'op=storage_update: JSON object {"locations":[{"path","enabled"}],"keep":N}'
        + ' — save locations (primary + copies, absolute paths, cross-drive allowed) and'
        + ' archive keep count (minimum 10). Nothing else can be changed here.',
    },
  },
  required: ['op'],
}

/** fish_admin 的只读操作（并发安全、卡片类型）。 */
const ADMIN_READ_OPS = new Set(['export', 'nodes', 'replay', 'storage'])

/** op → memagent CLI 参数映射；export 的 --out 由 execute 注入受控路径。 */
const ADMIN_TOOL_OPS = {
  export: (_a, outPath) => ['export', '--out', outPath],
  nodes: (a) => ['nodes',
    ...(a.type ? ['--type', a.type] : []),
    ...(a.status ? ['--status', a.status] : []),
    ...(Number.isInteger(a.protect) ? ['--protect', String(a.protect)] : [])],
  replay: (a) => ['replay', 'node', String(a.id), ...(a.subtree ? ['--subtree'] : [])],
}

export async function apply(ctx, rawConfig) {
  const config = normalizeConfig(rawConfig)
  const moduleDir = fileURLToPath(new URL('.', import.meta.url))
  const rt = runtime(config, moduleDir)
  // 打包形态（memagent/ 与插件同级）：记忆数据落用户目录，绝不写进安装包。
  const bundled = rt.cwd !== '' && path.resolve(rt.cwd) === path.resolve(moduleDir)
  const dataRoot = bundled
    ? path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'dafeiyu')
    : (rt.cwd || moduleDir)
  if (bundled && !config.dbPath) {
    try {
      fs.mkdirSync(dataRoot, { recursive: true })
      config.dbPath = path.join(dataRoot, 'mem.db')
    } catch (error) {
      log(ctx, 'warn', `记忆数据目录创建失败，退回包内默认库: ${String(error)}`)
    }
  }
  // 首次运行就把触发词落成文本文件，用户直接编辑即可，不必碰配置或代码
  ensureSleepFile(dataRoot, config, (message) => log(ctx, 'info', message))
  const timeoutMs = config.timeoutMs
  rt.python = await pickPython(config)
  if (!rt.python) {
    log(ctx, 'warn', '未找到可用的 Python 解释器：记忆注入/回写/主动开口将静默降级')
  }

  // ---- 0.1.2 运行时设置（插件页 UI 与 AI 开关/锁/触发器的落盘处）----
  const settingsFile = path.join(dataRoot, SETTINGS_FILE)
  /** 0.1.4：settings.json 写入后的进程内监听（目前只有一件事：重算子进程环境变量）。 */
  const settingsListeners = []
  const readRuntimeSettings = () => {
    try {
      const data = JSON.parse(fs.readFileSync(settingsFile, 'utf8'))
      return data && typeof data === 'object' ? data : {}
    } catch {
      return {}
    }
  }
  const writeRuntimeSettings = (next) => {
    fs.mkdirSync(dataRoot, { recursive: true })
    const tmp = `${settingsFile}.tmp`
    fs.writeFileSync(tmp, JSON.stringify(next, null, 2), 'utf8')
    fs.renameSync(tmp, settingsFile)
    for (const fn of settingsListeners) {
      try { fn() } catch { /* 监听器异常不影响写入本身 */ }
    }
  }
  // 0.1.2：settings.json 的乐观并发版本号。每次写入自增；插件页保存时带上
  // 它加载时的 baseRev，若期间 AI 的 fish schedule / storage_update 改过文件，
  // 版本不一致就拒绝整次运行时保存，避免旧草稿覆盖掉 AI 刚做的修改。
  const settingsRev = () => {
    const r = Number(readRuntimeSettings()._rev)
    return Number.isInteger(r) && r > 0 ? r : 0
  }
  const bumpSettingsRev = (raw) => {
    raw._rev = (Number(raw._rev) > 0 ? Number(raw._rev) : 0) + 1
    return raw
  }
  // 默认主保存位置：旧 archiveDir 配置优先（向后兼容），否则数据目录/backups
  const defaultSaveDir = config.archiveDir || path.join(dataRoot, 'backups')
  const effectiveRuntime = () => normalizeRuntimeSettings(
    readRuntimeSettings(), defaultSaveDir, config.archiveKeep)
  const activeSaveDirs = () => effectiveRuntime().saveLocations
    .filter((loc) => loc.enabled).map((loc) => loc.path)
  const effectiveKeep = () => effectiveRuntime().archiveKeep
  /** 某项的「AI 可自行调整」是否开启：E 组默认开，其余默认关；用户覆盖优先。 */
  const aiOn = (key) => {
    const map = (readRuntimeSettings().aiAdjust) || {}
    if (Object.prototype.hasOwnProperty.call(map, key)) return map[key] === true
    return AI_OP_KEYS.has(key)
  }
  const isLocked = (key) => !!((readRuntimeSettings().locks) || {})[key]
  const localDateStr = () => {
    const d = new Date()
    const pad = (v) => String(v).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
  }


  // ---- 只读状态缓存（触发器与状态概览共用）----
  let baseEnv = {}
  let statusCache = null
  let statusCacheAt = 0
  const getStatus = async () => {
    if (!statusCache || Date.now() - statusCacheAt > 10000) {
      const r = await runCli(config, ['status'], {
        timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
      })
      statusCache = (r.ok && r.data) ? r.data : null
      statusCacheAt = Date.now()
    }
    return statusCache
  }

  /** 每个根会话待写回的助手回复（回合收尾时成对写回）。 */
  const pendingWrite = new Map()
  /** 本轮用户是否说了「睡觉」：即使没有注入成功，也要在收尾触发 daily。 */
  const sleepPending = new Map()
  /** 0.1.3：主动开口闭环——会话发出牵挂开场白后，等下一条真实用户消息来
   *  判定「是否被接住」。值：{ careId, at }；超过 24h 未回应的不再补判
   *  （交给 daily 的 care_sweep / 无视降权处理）。 */
  const pendingCareCheck = new Map()
  const CARE_CHECK_WINDOW_MS = 24 * 3600 * 1000

  // ---- 模型环回桥：让 memagent 跟随 DSH 当前模型选择（未显式配置端点时启用） ----
  let bridge
  if (config.bridgeEnabled && !config.llmBaseUrl) {
    try {
      bridge = await startLlmBridge(ctx, {
        logger: ctx.logger,
        maxTokens: config.bridgeMaxTokens,
        timeoutMs: BRIDGE_TIMEOUT_MS,
      })
      log(ctx, 'info', `模型环回桥已启动：${bridge.baseURL}`)
    } catch (error) {
      log(ctx, 'warn', `模型环回桥启动失败，memagent 将退回离线桩: ${String(error)}`)
    }
  }
  const bridgeEnv = (bridge === undefined ? {} : {
    MEMAGENT_LLM_BACKEND: 'openai',
    MEMAGENT_LLM_BASE_URL: bridge.baseURL,
    MEMAGENT_LLM_API_KEY: bridge.apiKey,
    MEMAGENT_LLM_MODEL: 'dsh-current',
    MEMAGENT_LLM_CHEAP_MODEL: 'dsh-current',
    MEMAGENT_LLM_STRONG_MODEL: 'dsh-current',
    MEMAGENT_LLM_TIMEOUT: '120',
    // 0.1.4：桥探测到宿主 llm 有 embedding 能力时，dsh 档自动走真实向量（目前宿主未提供）
    ...(bridge.hostEmbeddings ? { MEMAGENT_EMBED_HOST_EMBEDDINGS: '1' } : {}),
    // 0.1.4：dsh 档的向量/打分请求都经桥，端点与密钥在这里一并注入
    MEMAGENT_EMBED_DSH_BASE_URL: bridge.baseURL,
    MEMAGENT_EMBED_DSH_API_KEY: bridge.apiKey,
  })
  /** 0.1.4：子进程环境 = 桥 + 显式模型端点 + 语义检索设置；settings.json 写入后重算，立即生效。 */
  const refreshBaseEnv = () => {
    const embedEnv = embedEnvOf(effectiveRuntime().embed)
    // dsh 档：向量端点指向环回桥（宿主将来提供 embedding 时即可用），密钥同理
    if (embedEnv.MEMAGENT_EMBED_BACKEND === 'dsh' && bridge !== undefined) {
      embedEnv.MEMAGENT_EMBED_BASE_URL = bridgeEnv.MEMAGENT_EMBED_DSH_BASE_URL
      embedEnv.MEMAGENT_EMBED_API_KEY = bridgeEnv.MEMAGENT_EMBED_DSH_API_KEY
      embedEnv.MEMAGENT_EMBED_MODEL = 'dsh-current'
    }
    baseEnv = { ...bridgeEnv, ...rt.env, ...embedEnv }
  }
  refreshBaseEnv()
  settingsListeners.push(refreshBaseEnv)
  const envFor = (agent) => ({ ...baseEnv, ...routeEnv(agent) })
  /**
   * 0.1.2：pulse 的「刚聊过不打扰」门控读 turns 表最后一条时间戳，而 write 在
   * turn-stopping 之后异步执行——write 慢时窗口内 pulse 会误判「很久没聊」。
   * 插件在 pre-step / assistant-stream 同步更新 lastActivityAt；pulse 前把它写到
   * 数据目录的 pulse-activity.json 并通过环境变量告诉 Python，门控取
   * max(turns 最后时间, 活动文件时间)。
   */
  const PULSE_ACTIVITY_FILE = path.join(dataRoot, 'pulse-activity.json')
  /** 最近一次真实用户活动（pre-step 收到真实用户消息 / 助手流结束）；0 表示本次进程还没见过。 */
  let lastRealUserAt = 0
  const writePulseActivity = () => {
    try {
      // 进程启动后还没见过真实用户消息时不要写旧值（可能覆盖掉 Python 侧刚读到的新值）；
      // 首次由 backfillState 的 last_turn_at 初始化 lastRealUserAt。
      if (lastRealUserAt <= 0) return
      fs.mkdirSync(dataRoot, { recursive: true })
      fs.writeFileSync(PULSE_ACTIVITY_FILE, JSON.stringify({ at: localStamp(new Date(lastRealUserAt)) }), 'utf8')
    } catch { /* 门控兜底，失败不影响主流程 */ }
  }

  // ---- 记忆归档：daily 成功后，把「记忆数据」压成带时间戳的 zip 放进备份目录 ----
  // 归档源必须是数据目录，不是代码目录：
  //  - 开发形态：mem.db 与 memagent/*.py 同级，归档其所在目录；
  //  - 发布形态：mem.db 在 dataRoot（~/.dsh/dafeiyu），memagent/ 里只有源码，
  //    此时若还归档 memagent/ 会得到一个「只有 .py、没有记忆」的空备份。
  // archive.js 内部按白名单只收 mem.db(+wal/shm) 与 backups/snapshot-*.json。
  const archiveSource = config.archiveSource
    || (bundled ? dataRoot : path.join(rt.cwd || moduleDir, 'memagent'))
  // 明确的库文件：优先 config.dbPath；开发形态下 mem.db 就在归档源里，交给目录探测
  const archiveDb = config.dbPath ? path.resolve(config.dbPath) : ''
  // 0.1.2：多目标归档——主位置 + 副本位置，每个位置独立轮转（archiveKeep ≥10）
  // 0.1.2：dbPath 在数据目录外时，Python 的每日快照落在 dbPath 所在目录的 backups/，
  // 这里把它也作为额外快照目录交给 archive.js（否则即使库能归档，快照也收不进去）。
  const extraSnapshotDirs = []
  if (archiveDb) {
    const dbBackups = path.join(path.dirname(archiveDb), 'backups')
    if (path.resolve(dbBackups) !== path.resolve(path.join(archiveSource, 'backups'))) {
      extraSnapshotDirs.push(dbBackups)
    }
  }
  const archiveNow = async (reason) => {
    try {
      const dirs = activeSaveDirs()
      const result = await archiveFolder(archiveSource, dirs, {
        keep: effectiveKeep(),
        logger: ctx.logger,
        dbFile: archiveDb,
        extraSnapshotDirs,
        python: rt.python || 'python',
      })
      const files = (result.files || []).map((entry) => entry.file)
      log(ctx, 'info', `记忆已归档（${reason}）：${files.join('；')}`)
      return { ok: true, text: files.join('\n'), removed: result.removed, files }
    } catch (error) {
      log(ctx, 'warn', `记忆归档失败（${reason}）: ${String(error)}`)
      return { ok: false, text: String(error) }
    }
  }

  // ---- daily：手动触发词（睡觉）、fish 工具调用或 0.1.2 触发器 ----
  // 0.1.2：所有 daily 入口（定时/空闲/睡觉/fish 工具）都必须走 runDaily：
  //  - 唯一的互斥锁 dailyRunning（不再有绕过锁的第二条 Python daily 路径）
  //  - 统一的「退出码 0 但 data.error」失败判定
  //  - 失败当天停止自动补跑（见 dailyAutoSuppressed），避免每 5 分钟重试 × 非事务整理
  //    = 重复记忆节点 + 重复模型开销。
  let dailyRunning = false
  // 0.1.2：lastDailyAt 与 meta.last_daily 统一用**本地裸时间**（YYYY-MM-DDTHH:MM:SS）。
  // 之前这里写的是 toISOString()（UTC），凌晨时段 slice(0,10) 会变成「前一天」，
  // ranToday() 永远 false → 定时任务每 30 秒重跑一次 daily。绝不要再改回 UTC。
  let lastDailyAt = null // 内存缓存（本地裸时间），重启后由 getStatus 回填
  const lastDailyMs = () => parseLocalStamp(lastDailyAt)
  const ranToday = () => {
    const ms = lastDailyMs()
    return ms !== null && localDate(new Date(ms)) === localDate()
  }
  // 整理完成后待注入的会话轻提示。0.1.2：不再只放进程内存——随 daily 成功
  // 落库到 meta.pending_notice（Python 侧），turn 返回时带出，插件渲染成功后
  // 调 notice clear 消费。插件重启后自动整理的完成提示不会丢。
  let noticePending = null
  // 0.1.2：自动触发（定时/空闲）失败记录。同一天内自动重试次数达到上限后，
  // 当天不再自动补跑（等明天）；手动触发（睡觉/fish）不受限制。
  // 落盘到 settings.json 的 lastAutoDailyFailure，重启后仍生效。
  const DAILY_AUTO_MAX_ATTEMPTS = 1
  let dailyFailureDay = null
  let dailyFailureCount = 0
  let dailyFailureReason = ''
  const dailyAutoSuppressed = () => !autoDailyRetryAllowed(
    dailyFailureDay, dailyFailureCount, localDate(), DAILY_AUTO_MAX_ATTEMPTS)
  const isAutoReason = (reason) => reason.startsWith('空闲') || reason.startsWith('定时')
  const noteAutoDailyFailure = (reason, message) => {
    if (!isAutoReason(reason)) return
    const today = localDate()
    if (dailyFailureDay !== today) { dailyFailureDay = today; dailyFailureCount = 0 }
    dailyFailureCount += 1
    dailyFailureReason = message
    try {
      const raw = bumpSettingsRev(readRuntimeSettings())
      raw.lastAutoDailyFailure = { day: dailyFailureDay, at: localStamp(), count: dailyFailureCount, reason: dailyFailureReason }
      writeRuntimeSettings(raw)
    } catch { /* 落盘失败不影响主流程 */ }
    log(ctx, 'warn', `daily 自动触发失败（${reason}，今日第 ${dailyFailureCount} 次）：今天不再自动重试，等明天（手动「睡觉」或 fish daily 仍可重试）`)
  }
  const clearAutoDailyFailure = () => {
    dailyFailureDay = null
    dailyFailureCount = 0
    dailyFailureReason = ''
    try {
      const raw = bumpSettingsRev(readRuntimeSettings())
      if (raw.lastAutoDailyFailure !== undefined) {
        delete raw.lastAutoDailyFailure
        writeRuntimeSettings(raw)
      }
    } catch { /* 忽略 */ }
  }
  /**
   * 跑一次 daily 并归档。返回 { ok, text, daily?, archive?, archiveOk?, busy? }。
   * ok=false 时 text 为失败原因；busy=true 表示已有整理在跑（本次跳过）。
   */
  const runDaily = async (reason) => {
    if (dailyRunning) {
      log(ctx, 'info', `daily 已有任务在跑，跳过本次（${reason}）`)
      return { ok: false, busy: true, text: '已有整理任务进行中，本次跳过' }
    }
    dailyRunning = true
    try {
      const result = await runCli(config, ['daily'], {
        timeoutMs: DAILY_TIMEOUT_MS, cwd: rt.cwd, env: baseEnv, python: rt.python,
      })
      // 0.1.2：run_daily 在内部异常时返回 {"error": ...} 但 CLI 退出码仍是 0，
      // 所以不能只看 result.ok——否则失败的一天会被当成「已整理」。
      const dailyError = result.ok && result.data && result.data.error ? String(result.data.error) : ''
      // 0.1.2：Python 侧跨进程锁被另一个进程占用 → 这次只是跳过，不算失败、
      // 不记入「今天自动失败」，也不归档。
      if (result.ok && result.data && result.data.busy) {
        log(ctx, 'info', `daily 正在另一个进程中运行（${reason}），本次跳过`)
        return { ok: false, busy: true, text: String(result.data.error || '另一个进程正在整理') }
      }
      if (!result.ok || dailyError) {
        const msg = dailyError || String(result.error ?? 'unknown error')
        log(ctx, 'warn', `daily 失败（${reason}）: ${msg}`)
        noteAutoDailyFailure(reason, msg)
        return { ok: false, text: msg }
      }
      clearAutoDailyFailure()
      log(ctx, 'info', `daily 完成（${reason}），开始归档`)
      const archived = await archiveNow(`daily:${reason}`)
      if (!archived.ok) log(ctx, 'warn', `daily 后归档失败（${reason}）: ${archived.text}`)
      // 0.1.2：以 Python 落库的 meta.last_daily 为准（同一份本地时间口径）；
      // Python 没写成功时退回本地时间戳，保证 ranToday 不会因缺失而反复触发。
      statusCache = null // 先作废缓存，确保读到的是本次 daily 写入的 last_daily
      let stamp = null
      try {
        const st = await getStatus()
        stamp = st && st.last_daily ? st.last_daily : null
      } catch { /* 状态读取失败不阻断 */ }
      lastDailyAt = stamp || localStamp()
      // 自动触发（空闲/定时）的整理记录触发来源，供状态徽标显示
      if (isAutoReason(reason)) {
        try {
          const raw = bumpSettingsRev(readRuntimeSettings())
          raw.lastAutoDaily = { at: lastDailyAt, reason }
          writeRuntimeSettings(raw)
        } catch { /* 忽略 */ }
        // 0.1.2：轻提示落库（meta.pending_notice），插件重启后下一轮仍能带出
        try {
          await runCli(config, ['notice', 'set', '--reason', reason, '--at', String(lastDailyAt)],
            { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
        } catch { /* 提示失败不影响整理 */ }
      }
      statusCache = null // 整理完强制刷新状态缓存
      return {
        ok: true,
        daily: result.data,
        archive: archived.text,
        archiveOk: archived.ok,
        text: JSON.stringify({ daily: result.data, archive: archived.text, archiveOk: archived.ok }),
      }
    } catch (error) {
      const msg = String((error && error.message) || error)
      log(ctx, 'warn', `daily 异常（${reason}）: ${msg}`)
      noteAutoDailyFailure(reason, msg)
      return { ok: false, text: msg }
    } finally {
      dailyRunning = false
    }
  }

  // ---- 0.1.2 整理触发器：空闲 + 定时（多任务）+ 补跑 ----
  let lastActivityAt = Date.now()
  // 0.1.2：冷启动时先回填状态（last_daily / last_turn_at）再判断触发器，
  // 不再依赖「5 秒内 getStatus 必须完成」的竞态。
  let stateLoaded = false
  const backfillState = async () => {
    statusCache = null
    const st = await getStatus()
    if (!st) return false
    if (st.last_daily) lastDailyAt = st.last_daily
    if (st.last_turn_at) {
      const ts = Date.parse(st.last_turn_at)
      if (Number.isFinite(ts)) {
        lastActivityAt = Math.min(lastActivityAt, ts)
        if (ts > lastRealUserAt) lastRealUserAt = ts
      }
    }
    stateLoaded = true
    return true
  }
  const dailyTick = async () => {
    try {
      if (dailyRunning) return
      if (!stateLoaded) {
        const ok = await backfillState()
        if (!ok) {
          log(ctx, 'warn', '整理触发器：状态回填失败（status 读取失败），本轮跳过')
          return
        }
      }
      const rt0 = effectiveRuntime()
      const t = rt0.triggers
      const onCount = [t.keyword.enabled, t.idle.enabled, t.scheduled.enabled]
        .filter(Boolean).length
      if (onCount === 0) return
      // 0.1.2：今天自动触发已失败过 → 不再自动补跑（等明天），避免整夜重试
      if (dailyAutoSuppressed()) return
      const now = Date.now()
      // 定时：任一到点（或错过且允许补跑）且该时刻之后未整理过 → 触发
      if (t.scheduled.enabled) {
        const due = pickDueTask(t.scheduled.tasks, now, lastDailyMs(), t.scheduled.catchUp)
        if (due) {
          await runDaily(`定时 ${due.task.time}`)
          return
        }
      }
      // 空闲：距最后对话 ≥ 阈值；默认要求当天有未整理内容；
      // maxOncePerDay=true（默认）时每天最多一次；关掉后每次空闲达标都可整理。
      if (idleDue(t.idle, now, lastActivityAt, ranToday())) {
        let hasPending = true
        if (t.idle.onlyPending) {
          const st = await getStatus()
          hasPending = st ? st.unconsumed_today > 0 : false
        }
        if (hasPending) await runDaily('空闲')
      }
    } catch (error) {
      log(ctx, 'warn', `整理触发器异常: ${String(error)}`)
    }
  }

  /** 子项锁命中检查：key 本身或其 JSON 子值被锁则返回锁定项名，否则 null。
   *  0.1.2：子值锁只拦「真正要改的被锁子值」——新值与当前值相同的 slot 不算改动，
   *  否则锁着 low 时连 med 都改不了。currentValue 是当前 params 表里的值（字符串）。 */
  const subLockHit = (key, value, currentValue) => {
    if (isLocked(key)) return key
    if (key === 'recall_turn_slots') {
      try {
        const data = JSON.parse(String(value))
        let cur = {}
        try { cur = JSON.parse(String(currentValue || '{}')) } catch { cur = {} }
        if (!cur || typeof cur !== 'object') cur = {}
        for (const slot of ['low', 'med', 'high', 'default']) {
          if (!(slot in data)) continue
          if (!isLocked(`recall_turn_slots.${slot}`)) continue
          if (Number(data[slot]) === Number(cur[slot])) continue // 没变，不算改
          return `recall_turn_slots.${slot}`
        }
      } catch { /* 非法 JSON 交给 CLI 范围校验拒绝 */ }
    }
    return null
  }

  /** fish schedule 操作：受「AI 可自行调整」开关与子项锁约束的触发器读写。 */
  const scheduleOp = async (args) => {
    const action = String(args.action || 'get')
    if (action === 'get') {
      return {
        ok: true, command: 'dafeiyu schedule',
        text: JSON.stringify({
          triggers: effectiveRuntime().triggers,
          aiAdjust: { schedule: aiOn('schedule'), idle: aiOn('idle'), sleepWords: aiOn('sleepWords') },
          locks: readRuntimeSettings().locks ?? {},
        }, null, 2),
      }
    }
    if (action !== 'set') {
      return { ok: false, command: 'dafeiyu schedule', text: `unknown action: ${action}（只支持 get/set）` }
    }
    let value
    try {
      value = typeof args.value === 'string' ? JSON.parse(args.value) : args.value
    } catch {
      return { ok: false, command: 'dafeiyu schedule', text: 'value 需要 JSON 对象（{keyword?,idle?,scheduled?}）' }
    }
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      return { ok: false, command: 'dafeiyu schedule', text: 'value 需要 JSON 对象（{keyword?,idle?,scheduled?}）' }
    }
    const cur = effectiveRuntime().triggers
    const curLocks = effectiveRuntime().locks
    // 0.1.2：提交的 tasks 与当前任务按稳定 id 对账（带 id 的沿用；没带 id 的旧客户端
    // 优先继承同下标/同时间的当前任务 id）。锁挂在 id 上，删任务不会让锁错位。
    const nextTasks = value.scheduled?.tasks !== undefined
      ? reconcileScheduleTasks(value.scheduled.tasks, cur.scheduled.tasks)
      : cur.scheduled.tasks
    const next = {
      keyword: { ...cur.keyword, ...(typeof value.keyword === 'object' ? value.keyword : {}) },
      idle: { ...cur.idle, ...(typeof value.idle === 'object' ? value.idle : {}) },
      scheduled: {
        ...cur.scheduled,
        ...(typeof value.scheduled === 'object' ? value.scheduled : {}),
        tasks: nextTasks,
      },
    }
    // 开关 + 锁门禁（按被修改的分区判断）
    const denies = []
    if (value.keyword !== undefined) {
      if (!aiOn('sleepWords')) denies.push('关键词触发（开关未开）')
      if (isLocked('sleepWords')) denies.push('关键词触发（已锁定）')
    }
    if (value.idle !== undefined) {
      if (!aiOn('idle')) denies.push('空闲整理（开关未开）')
      if (isLocked('idle')) denies.push('空闲整理（已锁定）')
    }
    if (value.scheduled !== undefined) {
      if (!aiOn('schedule')) denies.push('定时整理（开关未开）')
      if (isLocked('schedule')) denies.push('定时整理（已锁定）')
      if (value.scheduled?.tasks !== undefined) {
        // 逐个任务比对：新列表里出现、且不在当前列表里的 id 才允许新增；
        // 当前存在的任务若被锁，它必须原样保留（同 id、同 time、同 enabled），
        // 改时间/改启用/删掉它都算「修改被锁任务」→ 拒绝。
        next.scheduled.tasks.forEach((task, i) => {
          if (!curLocks[`schedule.${task.id}`]) return
          const before = cur.scheduled.tasks.find((t) => t.id === task.id)
          const unchanged = before && before.time === task.time && before.enabled === task.enabled
          if (!unchanged) denies.push(`定时任务 ${i + 1}（${task.time}，已锁定）`)
        })
        // 被锁任务在当前列表里却从新列表里消失了 → 等同于删除被锁任务
        cur.scheduled.tasks.forEach((task) => {
          if (curLocks[`schedule.${task.id}`] && !next.scheduled.tasks.some((t) => t.id === task.id)) {
            denies.push(`定时任务 ${task.time}（已锁定，不可删除）`)
          }
        })
      }
    }
    if (denies.length > 0) {
      return {
        ok: false, command: 'dafeiyu schedule',
        text: `以下内容 AI 不能修改：${denies.join('、')}。可以告诉用户手动改，或请用户在插件页打开开关 / 解锁。`,
      }
    }
    // 至少一个触发器开启
    const onCount = [next.keyword.enabled, next.idle.enabled, next.scheduled.enabled].filter(Boolean).length
    if (onCount === 0) {
      return { ok: false, command: 'dafeiyu schedule', text: '三个整理触发器至少必须开启一个，拒绝保存。' }
    }
    const raw = bumpSettingsRev(readRuntimeSettings())
    raw.triggers = next
    // 0.1.2：清掉指向已删除任务的 schedule.<id> 锁，避免孤儿锁残留
    raw.locks = pruneScheduleLocks({ ...(raw.locks || {}), ...curLocks }, next.scheduled.tasks)
    writeRuntimeSettings(raw)
    return { ok: true, command: 'dafeiyu schedule', text: JSON.stringify({ triggers: effectiveRuntime().triggers }, null, 2) }
  }

  // ---- 每轮：取记忆并注入上下文（只对根会话） ----
  // 0.1.2：同一回合内 steering 进来的后续用户消息也进记忆——
  //  - 每个 step 都把「本轮新出现的真实用户消息」追加进 pendingWrite 的 userText
  //    （回合收尾的 write 不再只有第一步的文本）
  //  - 后续消息同样走 turn 查询并注入
  //  - 自来源消息（主动开口/注入快照）逐条剔除：同一 step 里混有她的消息时，
  //    不再把用户的真话一起跳过（旧代码用 some() 一票否决整步）。
  const turnUserSeen = new Map() // sessionId -> { turn, seen: Set<string> }
  ctx.on('agent/pre-step', async (payload, next) => {
    const decision = await next()
    if (!config.turnEnabled) return decision
    if (decision.kind === 'reject') return decision
    const agent = payload.agent
    try {
      if (delegationDepthOf(agent) > 0) return decision
      const sessionId = agent.session.id
      const turn = payload.turn
      // 只取真实用户消息：她的注入/主动开口（SOURCE_KIND）与助手消息不算
      const realUser = (payload.messages || []).filter((m) => m
        && m.role !== 'assistant' && m?.source?.kind !== SOURCE_KIND)
      let seen = turnUserSeen.get(sessionId)
      if (!seen || seen.turn !== turn) {
        seen = { turn, seen: new Set() }
        turnUserSeen.set(sessionId, seen)
      }
      const fresh = []
      for (const m of realUser) {
        const text = extractUserText([m])
        if (!text) continue
        const key = (m.id !== undefined && m.id !== null) ? `id:${m.id}` : `text:${text}`
        if (seen.seen.has(key)) continue
        seen.seen.add(key)
        fresh.push(text)
      }
      if (fresh.length === 0) return decision
      lastActivityAt = Date.now()
      lastRealUserAt = lastActivityAt
      const freshText = fresh.join('\n')
      // 触发词：第一步与后续消息都判断（本轮任意一句命中都算）
      if (effectiveRuntime().triggers.keyword.enabled
        && isSleepText(config, freshText, dataRoot)) {
        sleepPending.set(sessionId, true)
      }
      // 0.1.3 主动开口闭环：牵挂开场白之后的第一条真实用户消息，判定是否被接住。
      // 接住 → care resolved（落地）；没接住也不做任何事（交给 daily 的扫尾/降权）。
      const careCheck = pendingCareCheck.get(sessionId)
      if (careCheck) {
        pendingCareCheck.delete(sessionId)
        if (Date.now() - careCheck.at <= CARE_CHECK_WINDOW_MS) {
          void runCli(config, ['care', 'check', '--text', freshText,
            '--id', String(careCheck.careId)], {
            timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
          }).catch(() => { /* 闭环兜底：失败退回 daily 的 care_sweep */ })
        }
      }
      // 先登记/追加回写内容：即使 turn 调用失败，用户说过的也要在收尾写回
      const prior = pendingWrite.get(sessionId)
      if (prior && prior.turn === turn) {
        prior.userText = [prior.userText, freshText].filter(Boolean).join('\n')
      } else {
        pendingWrite.set(sessionId, { userText: freshText, turn, reply: '' })
      }
      const result = await runCli(config, ['turn', '--query', freshText], {
        timeoutMs: TURN_TIMEOUT_MS, cwd: rt.cwd, env: envFor(agent), python: rt.python,
      })
      if (!result.ok || !result.data) {
        if (!result.ok) log(ctx, 'warn', `turn 调用失败，本轮跳过注入: ${result.error}`)
        return decision
      }
      let text = renderContext(result.data)
      if (!text) return decision
      // 0.1.2 整理完成轻提示：自动整理后，下一轮自然带一句（可关、24h 内有效）。
      // 先拼进 text 并构造好消息，最后才消费 noticePending——构造消息这一步
      // 若抛错，提示不会被白白清掉。
      // 轻提示来源：本轮 turn 返回的 pending_notice（daily 成功时落库）；
      // 兼容旧路径的进程内 noticePending。渲染成功后才通知 Python 清掉。
      const pendingNotice = result.data.pending_notice || null
      let noticeToConsume = null
      const notice = pendingNotice || noticePending
      if (notice && effectiveRuntime().notices.chat) {
        const { reason, at } = notice
        if (Date.now() - Date.parse(at) < 24 * 3600 * 1000) {
          text += `\n（整理提示：${reason}整理已完成、记忆已归档。如自然，可在回复里带一句「今天的事整理好啦」，不必解释来源。）`
          noticeToConsume = notice
        }
      }
      if (notice) noticePending = null
      const injected = {
        ...decision,
        messages: [...decision.messages, createUserMessage({
          content: [{ type: 'text', text }],
          source: { kind: SOURCE_KIND, form: 'snapshot', sections: [{ name: SOURCE_KIND, text }] },
        })],
      }
      if (noticeToConsume) {
        // 0.1.2：只有渲染并成功构造好注入消息之后才消费（Python 侧 turn 不再
        // 自动清除 pending_notice）。这次 clear 是唯一的消费动作，失败最多让
        // 同一提示在下一轮再带一次，不会丢。
        void runCli(config, ['notice', 'clear'], {
          timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
        }).then((r) => {
          if (!r.ok) log(ctx, 'warn', `整理提示消费失败（下次会再带一次）: ${r.error}`)
        }).catch(() => { /* 清失败最多下次重复带一次 */ })
      }
      return injected
    } catch (error) {
      log(ctx, 'warn', `pre-step 注入异常: ${String(error)}`)
      return decision
    }
  })

  // ---- 回合内：记录最后提交的助手消息（只暂存，回合收尾才成对写回） ----
  ctx.on('agent/assistant-stream', (payload) => {
    // 0.1.2：emit 监听器里任何异常都不能抛回宿主调用点
    try {
      if (!config.writeEnabled) return
      const frame = payload.frame
      if (frame?.type !== 'end') return
      if (frame.outcome?.kind !== 'committed' || frame.outcome.eventType !== 'assistant/message') return
      const agent = payload.agent
      if (delegationDepthOf(agent) > 0) return
      lastActivityAt = Date.now()
      if (pendingWrite.has(agent.session.id)) lastRealUserAt = lastActivityAt
      const entry = pendingWrite.get(agent.session.id)
      if (!entry) return
      const event = agent.session.eventAt(frame.outcome.seq)
      const reply = event ? extractAssistantText(event.data) : ''
      if (!reply) return
      // 中间消息（带工具调用的）会被后续最终回复覆盖：只保留最后提交的一条。
      // 0.1.2：宿主 AssistantStreamFrame 的 end 帧没有 turn 字段（只有 start 帧有），
      // 回合号以 pre-step 登记的 entry.turn 为准，不再引用必为 undefined 的 frame.turn。
      pendingWrite.set(agent.session.id, { ...entry, reply })
    } catch (error) {
      log(ctx, 'warn', `assistant-stream 处理异常: ${String(error)}`)
    }
  })

  // ---- 回合收尾：写回短期缓冲；说了「睡觉」就跑 daily 并归档 ----
  ctx.on('agent/turn-stopping', (payload) => {
    try {
      const agent = payload.agent
      if (delegationDepthOf(agent) > 0) return
      const sessionId = agent.session.id
      const entry = pendingWrite.get(sessionId)
      const sleeping = sleepPending.get(sessionId) === true
      if (sleeping) sleepPending.delete(sessionId)
      turnUserSeen.delete(sessionId)
      if (!config.writeEnabled && !sleeping) { pendingWrite.delete(sessionId); return }
      const entryReady = entry !== undefined && entry.reply !== '' && entry.turn === payload.turn
      if (entryReady) pendingWrite.delete(sessionId)
      const writeDone = entryReady
        ? runCli(config, ['write', '--session', String(sessionId),
          '--user', entry.userText, '--assistant', entry.reply], {
          timeoutMs, cwd: rt.cwd, env: envFor(agent), python: rt.python,
        })
        : Promise.resolve({ ok: true })
      void writeDone.then(async (result) => {
        if (!result.ok) log(ctx, 'warn', `write 回写失败: ${result.error}`)
        // 归档只在 daily 之后做：daily 里已包含 archiveNow，这里不再触发
        if (sleeping) await runDaily('睡觉')
      }).catch((error) => {
        log(ctx, 'warn', `write 回写异常: ${String(error)}`)
      })
    } catch (error) {
      log(ctx, 'warn', `turn-stopping 处理异常: ${String(error)}`)
    }
  })

  // ---- 主动开口：按间隔先跑 pulse 生成开场白，再在空闲根会话里取走 ----
  /**
   * 0.1.2：唤醒失败时把已标记 sent 的开场白放回 pending（否则永久丢失）。
   * 0.1.2：同时让 Python 回滚 pulse 已提交的计数（care.prompt_count / goals.drive_level），
   * 反复失败不会把牵挂提前推到 3 次「resolved」或把目标 drive 反复清零。
   */
  const requeueOutbox = async (id) => {
    if (!Number.isInteger(id)) return
    try {
      const r = await runCli(config, ['outbox', 'retry', String(id)], {
        timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
      })
      if (!r.ok) log(ctx, 'warn', `主动开口回滚失败（outbox #${id}）: ${r.error}`)
      else if (r.data && r.data.rollback && r.data.rollback.error) {
        log(ctx, 'warn', `主动开口计数回滚部分失败（outbox #${id}）: ${r.data.rollback.error}`)
      }
    } catch (error) {
      log(ctx, 'warn', `主动开口回滚异常（outbox #${id}）: ${String(error)}`)
    }
  }
  const pollOutbox = async (agent) => {
    if (!config.proactiveEnabled) return
    if (agent.status !== 'idle') return
    if (delegationDepthOf(agent) > 0) return
    const result = await runCli(config, ['outbox', 'fetch'], {
      timeoutMs, cwd: rt.cwd, env: envFor(agent), python: rt.python,
    })
    if (!result.ok || !result.data || result.data.status !== 'sent') return
    const opener = String(result.data.content || '').trim()
    if (!opener) return // 空内容没有可唤醒的东西：不重排，避免每轮反复取到同一条
    const text = `【大肥鱼主动开口】${opener}\n\n把上面这句当作她主动发来的开场白：用她的语气自然接下去（可以顺着说，也可以先聊别的再接上），不要解释这句话的来源。`
    try {
      await agent.followup(createUserMessage({
        content: [{ type: 'text', text }],
        source: { kind: SOURCE_KIND, form: 'notice', sections: [{ name: SOURCE_KIND, text }] },
      }))
      // 0.1.3：牵挂开场白成功送出 → 登记闭环判定（下一条真实用户消息时检查）
      // session 缺失（理论边缘）时直接跳过登记，绝不让闭环逻辑抛错。
      if (Number.isInteger(result.data.care_id) && agent.session?.id !== undefined) {
        pendingCareCheck.set(agent.session.id, { careId: result.data.care_id, at: Date.now() })
      }
    } catch (error) {
      log(ctx, 'warn', `主动开口唤醒失败: ${String(error)}`)
      await requeueOutbox(result.data.id)
    }
  }

  /** pulse 间隔（分钟级可调；fish 的 pulse_every 会改它，重启后回到配置值）。 */
  let pulseEveryMs = Math.max(60000, config.pulseEveryMs)
  let pulseTimer
  let disposed = false // 0.1.2：卸载后 pulseTick 的 finally 不得再挂新定时器
  // 0.1.2：pulse 互斥——定时 tick 与 fish 工具调用共用同一把锁与同一套超时
  // （PULSE_TIMEOUT_MS）。旧实现里 fish 的 pulse 走通用 30s 超时、也不上锁，
  // 慢模型下会被半路杀掉，或者和 tick 并发生成重复开场白。
  let pulseRunning = false
  const runPulse = async () => {
    if (pulseRunning) return { ok: false, busy: true, error: '已有一次脉搏检查在进行中，本次跳过' }
    pulseRunning = true
    try {
      writePulseActivity()
      return await runCli(config, ['pulse'], {
        timeoutMs: PULSE_TIMEOUT_MS, cwd: rt.cwd, env: {
          ...baseEnv,
          MEMAGENT_PULSE_ACTIVITY_FILE: PULSE_ACTIVITY_FILE,
        }, python: rt.python,
      })
    } finally {
      pulseRunning = false
    }
  }
  const pulseTick = async () => {
    try {
      if (disposed) return
      if (config.proactiveEnabled) {
        // 0.1.2：先同步最近一次真实用户活动时间，避免 write 异步落库慢时误判「很久没聊」
        const pulsed = await runPulse()
        if (disposed) return
        if (!pulsed.ok && !pulsed.busy) log(ctx, 'warn', `pulse 失败: ${pulsed.error}`)
        if (pulsed.busy) return
        for (const agent of ctx.agents?.list?.() ?? []) {
          if (disposed) return
          try {
            await pollOutbox(agent)
          } catch (error) {
            log(ctx, 'warn', `outbox 轮询异常: ${String(error)}`)
          }
        }
      }
    } catch (error) {
      log(ctx, 'warn', `pulse 调度异常: ${String(error)}`)
    } finally {
      if (!disposed) {
        pulseTimer = setTimeout(() => { void pulseTick() }, pulseEveryMs)
        pulseTimer.unref?.()
      }
    }
  }
  const firstPulse = setTimeout(() => { void pulseTick() }, 8000)
  firstPulse.unref?.()

  // ---- 0.1.2 整理触发器定时器：30 秒一查，空闲/定时/补跑 ----
  const firstDailyTick = setTimeout(() => { void dailyTick() }, 5000)
  firstDailyTick.unref?.()
  const dailyTimer = setInterval(() => { void dailyTick() }, 30000)
  dailyTimer.unref?.()
  // 重启回填：上次整理时间（补跑判断）、最后对话时间（空闲计时起点）、
  // 今天是否已经自动失败过（失败后当天不再自动补跑）。
  void backfillState().then((ok) => {
    if (!ok) return
    try {
      const f = readRuntimeSettings().lastAutoDailyFailure
      if (f && f.day === localDate() && Number(f.count) >= 1) {
        dailyFailureDay = f.day
        dailyFailureCount = Number(f.count)
        dailyFailureReason = String(f.reason || '')
      }
    } catch { /* 忽略 */ }
  }).catch(() => { /* getStatus 内部已兜底 */ })

  ctx.on('agent/disposed', (payload) => {
    // 0.1.3 修复：这三个 Map 的键是 session.id（pre-step/turn-stopping 都用它），
    // 旧代码删 agent.id 永远删不中，条目随会话数单调残留。优先按 session.id 删；
    // 拿不到 session 时兜底删 agent.id（与冒烟测试的 fake agent 形状一致）。
    const key = payload.agent?.session?.id ?? payload.agent?.id
    pendingWrite.delete(key)
    sleepPending.delete(key)
    turnUserSeen.delete(key)
    pendingCareCheck.delete(key)
  })

  // 插件卸载/重载时收尾，避免端口与定时器泄漏。
  ctx.effect(() => () => {
    disposed = true
    clearTimeout(firstPulse)
    clearTimeout(pulseTimer)
    clearTimeout(firstDailyTick)
    clearInterval(dailyTimer)
    bridge?.close()
    shutdownWorker()
  })

  // ---- fish 工具：受控读写她的记忆系统 ----
  const localTs = () => {
    const d = new Date()
    const pad = (v) => String(v).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
      + `_${pad(d.getHours())}-${pad(d.getMinutes())}-${pad(d.getSeconds())}`
  }
  const adminTimeout = 60000
  if (config.toolEnabled) {
    ctx.tools.register({
      name: 'fish',
      description: 'Read and operate the assistant\'s own long-term memory system (大肥鱼/memagent). '
        + 'Read operations: recall memories, list goals/goal tree, reflections, growth metrics, identity facts, '
        + 'intents, care threads, beliefs, params, pulse. '
        + 'Write operations (fact_set, fact_unset, fact_rollback, care_add, care_resolve, belief_approve, '
        + 'belief_reject) are logged and reversible; only perform them at the user\'s explicit request. '
        + 'Tuning: params_set adjusts whitelisted engine parameters (must carry reason; refused unless the '
        + 'per-item "AI 可自行调整" switch is on and the item is not locked); schedule get/set reads/writes '
        + 'the consolidation triggers (keyword/idle/scheduled) under the same switch+lock rules. '
        + 'Maintenance: daily (整理当天对话), backup (立刻归档记忆目录), pulse_every (改主动开口间隔分钟数), sleep_words (改触发词). '
        + 'Results are JSON text. The assistant should treat recalled facts as her own memory and not explain their source.',
      parameters: TOOL_PARAMETERS,
      output: {
        schema: TOOL_OUTPUT_SCHEMA,
        render: (_args, value) => [{ type: 'text', text: value.text }],
      },
      presentCall: (args) => ({
        card: 'generic',
        title: `大肥鱼 · ${args.op}`,
        kind: READ_OPS.has(args.op) ? 'read' : 'other',
        rawInput: args.op,
      }),
      isConcurrencySafe: (args) => READ_OPS.has(args.op),
      async execute(args) {
        if (args.op === 'backup') {
          const archived = await archiveNow('manual')
          return {
            ok: archived.ok,
            command: 'dafeiyu backup',
            text: archived.ok ? `已归档：${archived.text}` : `归档失败：${archived.text}`,
          }
        }
        if (args.op === 'sleep_words') {
          // 0.1.2：E 组通道受「AI 可自行调整」开关 + 锁约束
          if (!aiOn('sleepWords')) {
            return {
              ok: false, command: 'dafeiyu sleep_words',
              text: '「触发词」的 AI 可自行调整开关未打开：AI 不能修改。可以告诉用户手动改，或请用户在插件页打开该项开关。',
            }
          }
          if (isLocked('sleepWords')) {
            return {
              ok: false, command: 'dafeiyu sleep_words',
              text: '「触发词」已被用户锁定：即使用户打开了开关，AI 也不能修改。',
            }
          }
          const file = path.join(dataRoot, SLEEP_FILE)
          // 0.1.2：与插件页保存走同一套校验（writeSleepWordsFile）：每词 ≤20 字、
          // 去重后最多 20 个；超出直接拒绝，不落盘。未知 mode 仍按 replace 处理。
          const wantedRaw = splitWords(args.words)
          const wanted = []
          for (const w of wantedRaw) {
            if (w.length > 20) {
              return { ok: false, command: 'dafeiyu sleep_words', text: `触发词「${w.slice(0, 8)}…」太长：每个词最多 20 个字` }
            }
            if (!wanted.includes(w)) wanted.push(w)
          }
          if (wanted.length > 20) {
            return { ok: false, command: 'dafeiyu sleep_words', text: '触发词最多 20 个' }
          }
          const mode = String(args.mode || 'replace').toLowerCase()
          const header = [
            '# 大肥鱼 · 睡觉触发词',
            '# 说出下面任意一个词，这一轮结束后她会做一次当日整理，并把记忆归档成 zip。',
            '# 一行一个词，也可以写成「睡觉,晚安」这种逗号分隔。# 开头是注释，随便加。',
            '# 此文件优先于插件配置里的 sleepKeywords；删掉本文件即恢复插件默认值。',
            '',
          ].join('\n')
          try {
            // 无词且 replace：恢复默认（删文件）
            if (wanted.length === 0 && mode === 'replace') {
              if (fs.existsSync(file)) fs.unlinkSync(file)
              return {
                ok: true,
                command: 'dafeiyu sleep_words',
                text: `已恢复默认触发词：${splitWords(config.sleepKeywords).join('、')}`,
              }
            }
            const current = splitWords(readSleepFile(dataRoot))
            const base = current.length > 0 ? current : splitWords(config.sleepKeywords)
            let next
            if (mode === 'add') next = [...new Set([...base, ...wanted])]
            else if (mode === 'remove') next = base.filter((word) => !wanted.includes(word))
            else next = wanted
            if (next.length === 0) {
              return {
                ok: false,
                command: 'dafeiyu sleep_words',
                text: '触发词不能为空：请至少保留一个词，或用 op=sleep_words 且 words 留空来恢复默认。',
              }
            }
            // add 之后总数也可能超过 20：同样拒绝
            if (next.length > 20) {
              return { ok: false, command: 'dafeiyu sleep_words', text: `触发词最多 20 个（当前操作后会变成 ${next.length} 个）` }
            }
            fs.mkdirSync(dataRoot, { recursive: true })
            fs.writeFileSync(file, `${header}${next.join('\n')}\n`, 'utf8')
            return {
              ok: true,
              command: 'dafeiyu sleep_words',
              text: `睡觉触发词现在是：${next.join('、')}\n`
                + `（已写入 ${file}，立即生效，无需重启；改成别的词随时再调一次即可）`,
            }
          } catch (error) {
            return { ok: false, command: 'dafeiyu sleep_words', text: `写入失败：${String(error)}` }
          }
        }
        if (args.op === 'pulse_every') {
          // 0.1.2：E 组通道受「AI 可自行调整」开关 + 锁约束
          if (!aiOn('pulseEveryMs')) {
            return {
              ok: false, command: 'dafeiyu pulse_every',
              text: '「开口检查频率」的 AI 可自行调整开关未打开：AI 不能修改。可以告诉用户手动改，或请用户在插件页打开该项开关。',
            }
          }
          if (isLocked('pulseEveryMs')) {
            return {
              ok: false, command: 'dafeiyu pulse_every',
              text: '「开口检查频率」已被用户锁定：即使用户打开了开关，AI 也不能修改。',
            }
          }
          const minutes = Number.isFinite(Number(args.minutes))
            ? Math.min(1440, Math.max(5, Math.trunc(Number(args.minutes))))
            : 30
          pulseEveryMs = minutes * 60000
          return {
            ok: true,
            command: 'dafeiyu pulse_every',
            text: `主动开口间隔已设为 ${minutes} 分钟（本次运行内生效，重启后回落到配置值）。`,
          }
        }
        if (args.op === 'params_set') {
          const key = String(args.key ?? '').trim()
          if (!AI_PARAM_KEYS.has(key)) {
            return {
              ok: false, command: 'dafeiyu params_set',
              text: `参数 ${key} 不在 AI 可调白名单（安全开关、路径、模型端点、人格参数不开放）。需要修改请由用户手动调整。`,
            }
          }
          if (!aiOn(key)) {
            return {
              ok: false, command: 'dafeiyu params_set',
              text: `参数 ${key} 的「AI 可自行调整」开关未打开：AI 不能修改。可以告诉用户手动改，或请用户在插件页打开该项开关。`,
            }
          }
          // 0.1.2：读取当前值，子值锁只拦真正发生变化的被锁 slot（没变的不算改）
          let curValue = ''
          if (key === 'recall_turn_slots' && rt.python) {
            const cur = await runCli(config, ['params', 'show'], {
              timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
            })
            const row = Array.isArray(cur.data) ? cur.data.find((p) => p.key === key) : null
            curValue = row ? String(row.value) : ''
          }
          const lockHit = subLockHit(key, args.value, curValue)
          if (lockHit !== null) {
            return {
              ok: false, command: 'dafeiyu params_set',
              text: `「${lockHit}」已被用户锁定：即使用户打开了开关，AI 也不能修改。`,
            }
          }
          const reason = String(args.reason ?? '').trim()
          if (!reason) {
            return {
              ok: false, command: 'dafeiyu params_set',
              text: 'AI 调参必须带 reason：说明为什么调、想达到什么效果。会写入调节日志（source=ai），可回滚。',
            }
          }
          const result = await runCli(config,
            ['params', 'set', key, String(args.value), '--reason', reason, '--source', 'ai'],
            { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
          const command = ['memagent', 'params', 'set', key, String(args.value), '--source', 'ai'].join(' ')
          statusCache = null
          if (result.ok) {
            return {
              ok: true, command,
              text: JSON.stringify({ ...result.data, note: '已留痕（source=ai），插件页可回滚或恢复默认。' }, null, 2),
            }
          }
          return { ok: false, command, text: String(result.error || 'unknown error') }
        }
        if (args.op === 'schedule') {
          return scheduleOp(args)
        }
        // 0.1.2：pulse 走 runPulse（互斥 + 150s 预算），不再用通用 30s 超时裸跑
        if (args.op === 'pulse') {
          const pulsed = await runPulse()
          const command = 'memagent pulse'
          if (pulsed.busy) return { ok: false, command, text: pulsed.error }
          if (pulsed.ok) return { ok: true, command, text: JSON.stringify(pulsed.data, null, 2) }
          return { ok: false, command, text: String(pulsed.error || 'unknown error') }
        }
        // 0.1.2：召回反馈（采纳 / 忽略 / 纠正）——纠正内容不能为空
        if (args.op === 'recall_feedback') {
          if (!Number.isInteger(args.id)) {
            return { ok: false, command: 'memagent feedback', text: 'recall_feedback 需要整数 id 参数' }
          }
          if (!['adopted', 'ignored', 'corrected'].includes(String(args.verdict || ''))) {
            return { ok: false, command: 'memagent feedback', text: 'verdict 必须是 adopted / ignored / corrected' }
          }
          if (args.verdict === 'corrected' && String(args.detail || '').trim() === '') {
            return { ok: false, command: 'memagent feedback', text: 'verdict=corrected 时必须提供 detail（纠正后的内容）' }
          }
        }
        // 0.1.3：钩子反馈闭环接线——此前只有 CLI 入口，钩子权重学习实际是断的
        if (args.op === 'hook_feedback') {
          if (!Number.isInteger(args.hook_id)) {
            return { ok: false, command: 'memagent hook feedback', text: 'hook_feedback 需要整数 hook_id 参数' }
          }
          if (!['adopted', 'ignored'].includes(String(args.verdict || ''))) {
            return { ok: false, command: 'memagent hook feedback', text: 'hook_feedback 的 verdict 必须是 adopted / ignored' }
          }
        }
        const build = TOOL_OPS[args.op]
        if (typeof build !== 'function') {
          return { ok: false, command: 'unknown op', text: `unknown op: ${args.op}` }
        }
        // 0.1.2：fish 的 daily 复用 runDaily——同一条路径拿到互斥锁、data.error 检查、
        // 归档与 lastDailyAt 回填；不再绕过 dailyRunning 直接起第二个 Python daily。
        if (args.op === 'daily') {
          const r = await runDaily('fish')
          const command = 'memagent daily'
          if (!r.ok) {
            return {
              ok: false, command,
              text: r.busy ? `${r.text}（另一个 DSH 实例正在整理同一个库；等它结束后再试）` : r.text,
            }
          }
          return {
            ok: true, command,
            text: JSON.stringify({ daily: r.daily, archive: r.archive, archiveOk: r.archiveOk }, null, 2),
          }
        }
        const cliArgs = build(args)
        const result = await runCli(config, cliArgs, {
          timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
        })
        const command = ['memagent', ...cliArgs].join(' ')
        if (result.ok) return { ok: true, command, text: JSON.stringify(result.data, null, 2) }
        return { ok: false, command, text: String(result.error || 'unknown error') }
      },
    })

    // ---- fish_admin 工具：记忆库管理（0.1.2 收敛：只读查看 + 导出 + 保存位置/保留份数）----
    ctx.tools.register({
      name: 'fish_admin',
      description: 'Administer the assistant\'s own long-term memory store (大肥鱼/memagent), '
        + 'read-only and safe by design: export a snapshot JSON (never destructive), list nodes '
        + 'with type/status/protect filters, replay a node timeline. The ONLY settings this tool '
        + 'may change are the save locations (primary + extra copies, absolute paths) and the '
        + 'archive keep count (minimum 10). Forget/import/replace are intentionally removed: '
        + 'users who need them act on the files themselves (see 插件页「存储与备份」指引). '
        + 'Results are JSON text.',
      parameters: ADMIN_TOOL_PARAMETERS,
      output: {
        schema: TOOL_OUTPUT_SCHEMA,
        render: (_args, value) => [{ type: 'text', text: value.text }],
      },
      presentCall: (args) => ({
        card: 'generic',
        title: `大肥鱼 · 管理 ${args.op}`,
        kind: ADMIN_READ_OPS.has(args.op) ? 'read' : 'other',
        rawInput: args.op,
      }),
      isConcurrencySafe: (args) => ADMIN_READ_OPS.has(args.op),
      async execute(args) {
        try {
          if (args.op === 'export') {
            const primary = activeSaveDirs()[0] || defaultSaveDir
            fs.mkdirSync(primary, { recursive: true })
            const outPath = path.join(primary, `snapshot-export-${localTs()}.json`)
            const cliArgs = ADMIN_TOOL_OPS.export(args, outPath)
            const result = await runCli(config, cliArgs, {
              timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
            })
            const command = ['memagent', ...cliArgs].join(' ')
            if (!result.ok) return { ok: false, command, text: String(result.error || 'unknown error') }
            return {
              ok: true, command,
              text: JSON.stringify({
                file: outPath,
                summary: result.data?.summary ?? {},
                hint: '完整快照 JSON 已落盘；模型上下文里只回传路径与各分区条数。',
              }, null, 2),
            }
          }
          if (args.op === 'storage') {
            return {
              ok: true, command: 'dafeiyu storage',
              text: JSON.stringify({
                saveLocations: effectiveRuntime().saveLocations,
                archiveKeep: effectiveRuntime().archiveKeep,
                note: '只能改：保存位置（主+副本，绝对路径）+ 保留份数（≥10）。导入/遗忘请自行处理文件，见插件页指引。',
              }, null, 2),
            }
          }
          if (args.op === 'storage_update') {
            return storageUpdateOp(args.value)
          }
          if (args.op === 'replay' && !Number.isInteger(args.id)) {
            return {
              ok: false, command: 'dafeiyu replay',
              text: 'replay 需要整数 id 参数',
            }
          }
          const cliArgs = ADMIN_TOOL_OPS[args.op](args)
          const result = await runCli(config, cliArgs, {
            timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python,
          })
          const command = ['memagent', ...cliArgs].join(' ')
          if (result.ok) return { ok: true, command, text: JSON.stringify(result.data, null, 2) }
          return { ok: false, command, text: String(result.error || 'unknown error') }
        } catch (error) {
          return {
            ok: false, command: `dafeiyu ${args.op}`,
            text: String((error && error.message) || error),
          }
        }
      },
    })
  }

  // ---- 0.1.2 管理工具专用：保存位置（主+副本）与保留份数（≥10）的读写 ----
  const storageUpdateOp = async (value) => {
    let parsed
    try {
      parsed = typeof value === 'string' ? JSON.parse(value) : value
    } catch {
      return { ok: false, command: 'dafeiyu storage_update', text: 'value 需要 JSON 对象（{locations?,keep?}）' }
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { ok: false, command: 'dafeiyu storage_update', text: 'value 需要 JSON 对象（{locations?,keep?}）' }
    }
    const raw = readRuntimeSettings()
    if (parsed.locations !== undefined) {
      if (!Array.isArray(parsed.locations) || parsed.locations.length === 0) {
        return { ok: false, command: 'dafeiyu storage_update', text: 'locations 必须是非空数组 [{path,enabled}]' }
      }
      const locs = []
      for (const loc of parsed.locations) {
        if (!loc || typeof loc.path !== 'string' || loc.path.trim() === '') {
          return { ok: false, command: 'dafeiyu storage_update', text: '每个保存位置必须有非空 path' }
        }
        locs.push({ path: loc.path.trim(), enabled: loc.enabled !== false })
      }
      if (!locs.some((loc) => loc.enabled)) {
        return { ok: false, command: 'dafeiyu storage_update', text: '至少需要一个启用的保存位置' }
      }
      raw.saveLocations = locs
    }
    if (parsed.keep !== undefined) {
      if (!Number.isInteger(parsed.keep) || parsed.keep < 10 || parsed.keep > 500) {
        return { ok: false, command: 'dafeiyu storage_update', text: 'keep 必须是 10~500 的整数（最低保留 10 份）' }
      }
      raw.archiveKeep = parsed.keep
    }
    bumpSettingsRev(raw)
    writeRuntimeSettings(raw)
    return {
      ok: true, command: 'dafeiyu storage_update',
      text: JSON.stringify({
        saveLocations: effectiveRuntime().saveLocations,
        archiveKeep: effectiveRuntime().archiveKeep,
      }, null, 2),
    }
  }

  // ---- 0.1.2 设置桥：插件页 UI 经页面同源路径读写配置与状态 ----
  const BRIDGE_PREFIX = '/api/dsh-memagent-settings'
  const bridgeWriteJson = (res, code, body) => {
    try {
      res.writeHead(code, { 'content-type': 'application/json; charset=utf-8' })
      res.end(JSON.stringify(body))
    } catch { /* 响应已断开 */ }
  }
  const bridgeReadBody = (req) => new Promise((resolve) => {
    let data = ''
    req.on('data', (chunk) => {
      data += chunk
      if (data.length > 1000000) { req.destroy(); resolve(undefined) }
    })
    req.on('end', () => {
      try { resolve(data ? JSON.parse(data) : undefined) } catch { resolve(undefined) }
    })
    req.on('error', () => resolve(undefined))
  })
  const bridgeGuard = (req, res) => {
    const addr = req.socket?.remoteAddress
    const loopback = addr === '127.0.0.1' || addr === '::1' || addr === '::ffff:127.0.0.1'
    if (!loopback) {
      bridgeWriteJson(res, 403, { error: 'requests must come from the local host' })
      return false
    }
    if (req.method !== 'POST') {
      bridgeWriteJson(res, 405, { error: `method not allowed: ${req.method ?? ''}` })
      return false
    }
    return true
  }
  /** 插件页所需的完整视图：状态 + 运行时设置 + 参数表 + 调节历史 + 触发器信息。 */
  const bridgeDescribe = async () => {
    const st = await getStatus()
    let params = []
    let history = []
    if (rt.python) {
      const rp = await runCli(config, ['params', 'show'], { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
      if (rp.ok && Array.isArray(rp.data)) params = rp.data
      const rh = await runCli(config, ['params', 'history', '--limit', '30'], { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
      if (rh.ok && Array.isArray(rh.data)) history = rh.data
    }
    // 0.1.2：整理触发器状态也在变（daily 写 meta.last_daily / pending_notice），
    // 状态读取失败时回退到上次缓存，避免整页 describe 失败。
    const safeStatus = st || statusCache || null
      const rt0 = effectiveRuntime()
      const raw = readRuntimeSettings()
      const t = rt0.triggers
      return {
      version: PKG_VERSION,
      triggersOn: [t.keyword.enabled, t.idle.enabled, t.scheduled.enabled].filter(Boolean).length,
      runtime: {
        settingsRev: settingsRev(),
        saveLocations: rt0.saveLocations,
        archiveKeep: rt0.archiveKeep,
        triggers: t,
        notices: rt0.notices,
        aiAdjust: rt0.aiAdjust,
        aiAdjustDefaultOn: [...AI_OP_KEYS],
        aiParamKeys: [...AI_PARAM_KEYS],
        aiRuntimeKeys: [...AI_RUNTIME_KEYS],
        locks: rt0.locks,
        // 0.1.4：语义检索设置（密钥掩码；保存时 '****' 原样跳过，与 llmApiKey 同口径）
        embed: { ...rt0.embed, apiKey: rt0.embed.apiKey ? '****' : '' },
        pulseEveryMs,
        pulseSavedMs: config.pulseEveryMs,
        lastAutoDaily: raw.lastAutoDaily ?? null,
        triggerFile: path.join(dataRoot, SLEEP_FILE),
        // 0.1.2：与 sleepWords() 的实际优先规则一致——文件存在且去注释后含有效词
        // 才算「来自文件」；空文件/全注释文件实际回落到插件配置，不能显示成文件。
        keywordFromFile: splitWords(readSleepFile(dataRoot)).length > 0,
        // 0.1.2：当前真正生效的触发词（文件优先，否则插件配置）——UI 输入框显示这个
        effectiveSleepKeywords: sleepWords(config, dataRoot),
        defaultSleepKeywords: splitWords(config.sleepKeywords),
        // 0.1.2：上次整理时间（本地裸时间）——供触发器/状态判断与 UI 显示
        lastDailyAt,
      },
      // 0.1.4：语义检索只读状态（引擎侧上报：档位/模型/维度/已向量化/依赖）+ 桥的宿主能力探测
      embedStatus: {
        hostEmbeddings: bridge?.hostEmbeddings === true,
        engine: (safeStatus && safeStatus.embed) ? safeStatus.embed : null,
      },
      config: {
        turnEnabled: config.turnEnabled,
        writeEnabled: config.writeEnabled,
        proactiveEnabled: config.proactiveEnabled,
        toolEnabled: config.toolEnabled,
        bridgeEnabled: config.bridgeEnabled,
        workerEnabled: config.workerEnabled !== false,
        bridgeRunning: bridge !== undefined,
        pythonOk: !!rt.python,
        timeoutMs: config.timeoutMs,
        dbPath: config.dbPath || (bundled ? path.join(dataRoot, 'mem.db') : ''),
        sleepKeywords: config.sleepKeywords,
        archiveSource: config.archiveSource,
        llmBackend: config.llmBackend,
        llmBaseUrl: config.llmBaseUrl,
        llmApiKey: config.llmApiKey ? '****' : '',
        llmCheapModel: config.llmCheapModel,
        llmStrongModel: config.llmStrongModel,
        bridgeMaxTokens: config.bridgeMaxTokens,
        pythonPath: config.pythonPath,
        cwd: config.cwd,
      },
      status: safeStatus,
      dataVersions: {
        settingsRev: settingsRev(),
        lastDaily: st?.last_daily || null,
        pendingNoticeAt: st?.pending_notice?.at || null,
      },
      params,
      paramHistory: history,
    }
  }
  /** 插件配置白名单（通过 configEditor 写入 cordis 补丁层，保存后插件重载）。 */
  const CONFIG_EDITABLE = new Set([
    'turnEnabled', 'writeEnabled', 'proactiveEnabled', 'toolEnabled', 'bridgeEnabled',
    'workerEnabled', 'pulseEveryMs', 'timeoutMs', 'bridgeMaxTokens', 'sleepKeywords', 'archiveSource',
    'dbPath', 'pythonPath', 'cwd', 'llmBackend', 'llmBaseUrl', 'llmApiKey',
    'llmCheapModel', 'llmStrongModel',
  ])
  const bridgeSetPluginConfig = async (value) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      return { ok: false, code: 'bad-config', message: 'value 需要 JSON 对象' }
    }
    const patch = {}
    for (const [key, val] of Object.entries(value)) {
      if (!CONFIG_EDITABLE.has(key)) {
        return { ok: false, code: 'config-rejected', message: `字段 ${key} 不可通过插件页修改` }
      }
      if (key === 'llmApiKey' && val === '****') continue // 掩码原样跳过
      patch[key] = val
    }
    const editor = ctx.get('configEditor')
    const entry = ctx.fiber && ctx.fiber.entry
    if (!editor || entry === undefined) {
      return { ok: false, code: 'config-unavailable', message: '当前 profile 不支持保存配置（configEditor 不可用）' }
    }
    try {
      await editor.edit(entry, (current) => ({ ...current, ...patch }))
    } catch (error) {
      return { ok: false, code: 'config-write-failed', message: String((error && error.message) || error) }
    }
    return { ok: true, value: { note: '配置已保存，插件正在重载' } }
  }
  const bridgeSetRuntime = (value, baseRev) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      return { ok: false, code: 'bad-runtime', message: 'value 需要 JSON 对象' }
    }
    const raw = readRuntimeSettings()
    // 0.1.2：乐观并发——baseRev 与当前文件版本不一致说明期间有别的写入
    // （AI 的 schedule set / storage_update，或另一个页面），拒绝本次保存。
    // 只有「用户可改部分」真的和当前文件不同才需要拦截：若草稿本身与现状
    // 一致（没有要改的），直接成功，不因版本号不同而误报冲突。
    const sameAsCurrent = (() => {
      const cur = effectiveRuntime()
      const pick = (x) => JSON.stringify({
        saveLocations: x.saveLocations, archiveKeep: x.archiveKeep, triggers: x.triggers,
        notices: x.notices, aiAdjust: x.aiAdjust, locks: x.locks, embed: x.embed,
      })
      const wanted = { ...cur }
      for (const k of ['saveLocations', 'archiveKeep', 'triggers', 'notices', 'aiAdjust', 'locks', 'embed']) {
        if (value[k] !== undefined) wanted[k] = value[k]
      }
      return pick(wanted) === pick(cur)
    })()
    const baseRevNum = Number(baseRev !== undefined ? baseRev : value.baseRev)
    if (!sameAsCurrent && Number.isFinite(baseRevNum) && baseRevNum !== (Number(raw._rev) > 0 ? Number(raw._rev) : 0)) {
      return {
        ok: false, code: 'stale-runtime',
        message: '设置已被其他操作（例如 AI 调整了触发器或存储位置）更新，请先放弃修改再重新编辑保存',
      }
    }
    if (sameAsCurrent && Number.isFinite(baseRevNum) && baseRevNum !== (Number(raw._rev) > 0 ? Number(raw._rev) : 0)) {
      return { ok: true, value: { note: '内容与当前设置一致，无需改动' } }
    }
    if (value.saveLocations !== undefined) {
      const v = validateSaveLocations(value.saveLocations)
      if (!v.ok) return { ok: false, code: v.code, message: v.message }
      raw.saveLocations = v.locs
    }
    if (value.archiveKeep !== undefined) {
      if (!Number.isInteger(value.archiveKeep) || value.archiveKeep < 10 || value.archiveKeep > 500) {
        return { ok: false, code: 'bad-keep', message: 'archiveKeep 必须是 10~500 的整数（最低保留 10 份）' }
      }
      raw.archiveKeep = value.archiveKeep
    }
    if (value.triggers !== undefined) {
      const curTrig = effectiveRuntime().triggers
      const curLocks = effectiveRuntime().locks
      const submittedTasks = value.triggers.scheduled?.tasks !== undefined
        ? reconcileScheduleTasks(value.triggers.scheduled.tasks, curTrig.scheduled.tasks)
        : curTrig.scheduled.tasks
      // 0.1.2：被锁的定时任务必须原样保留（同 id、同 time、同 enabled）——
      // 用户点保存也不能悄悄改掉/删掉自己锁住的任务；要改先解锁。
      for (const [i, task] of submittedTasks.entries()) {
        if (!curLocks[`schedule.${task.id}`]) continue
        const before = curTrig.scheduled.tasks.find((t) => t.id === task.id)
        if (!before || before.time !== task.time || before.enabled !== task.enabled) {
          return { ok: false, code: 'task-locked', message: `定时任务 ${i + 1}（${before?.time || task.time}）已锁定，请先解锁再修改` }
        }
      }
      for (const task of curTrig.scheduled.tasks) {
        if (curLocks[`schedule.${task.id}`] && !submittedTasks.some((t) => t.id === task.id)) {
          return { ok: false, code: 'task-locked', message: `定时任务 ${task.time} 已锁定，请先解锁再删除` }
        }
      }
      const merged = {
        keyword: { ...curTrig.keyword, ...(value.triggers.keyword || {}) },
        idle: { ...curTrig.idle, ...(value.triggers.idle || {}) },
        scheduled: {
          ...curTrig.scheduled,
          ...(value.triggers.scheduled || {}),
          tasks: submittedTasks,
        },
      }
      if (![merged.keyword.enabled, merged.idle.enabled, merged.scheduled.enabled].some(Boolean)) {
        return { ok: false, code: 'trigger-rule', message: '三个整理触发器至少必须开启一个' }
      }
      raw.triggers = merged
    }
    if (value.sleepKeywords !== undefined) {
      // 0.1.2：触发词也可随主「保存」一起提交——写 sleep-keywords.txt（文件优先、立即生效）。
      const r = writeSleepWordsFile(value.sleepKeywords)
      if (!r.ok) return { ok: false, code: r.code || 'bad-keywords', message: r.message || '触发词不合法' }
    }
    if (value.notices !== undefined) {
      const n = value.notices || {}
      raw.notices = {
        chat: n.chat !== false,
        badge: n.badge !== false,
        desktop: n.desktop !== false,
      }
    }
    if (value.aiAdjust !== undefined) {
      const allowed = new Set([...AI_PARAM_KEYS, ...AI_OP_KEYS, ...AI_RUNTIME_KEYS])
      const next = {}
      for (const [key, val] of Object.entries(value.aiAdjust)) {
        if (allowed.has(key) && typeof val === 'boolean') next[key] = val
      }
      raw.aiAdjust = next
    }
    if (value.locks !== undefined) {
      const next = {}
      for (const [key, val] of Object.entries(value.locks || {})) {
        if (val === true && /^[\w.#-]{1,64}$/.test(key)) next[key] = true
      }
      // 0.1.2：清掉指向已删除任务的 schedule.<id> 锁
      raw.locks = pruneScheduleLocks(next, raw.triggers?.scheduled?.tasks || effectiveRuntime().triggers.scheduled.tasks)
    } else if (value.triggers !== undefined) {
      // 任务列表变了但没提交 locks：同样清掉孤儿锁
      raw.locks = pruneScheduleLocks(raw.locks || {}, raw.triggers.scheduled.tasks)
    }
    if (value.embed !== undefined) {
      // 0.1.4：语义检索设置——写侧严格校验（档位 / openai 地址与模型 / 候选条数），密钥掩码沿用原值
      const v = validateEmbedSettings(value.embed, effectiveRuntime().embed)
      if (!v.ok) return { ok: false, code: v.code, message: v.message }
      raw.embed = v.embed
    }
    bumpSettingsRev(raw)
    writeRuntimeSettings(raw)
    statusCache = null
    return { ok: true, value: { note: '运行时设置已保存，立即生效' } }
  }
  const bridgeSetParam = async (key, value) => {
    if (!rt.python) return { ok: false, code: 'no-python', message: '未找到 Python 解释器' }
    const rp = await runCli(config, ['params', 'show'], { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
    const keys = new Set((Array.isArray(rp.data) ? rp.data : []).map((p) => String(p.key)))
    if (typeof key !== 'string' || !keys.has(key)) {
      return { ok: false, code: 'unknown-param', message: `参数 ${String(key)} 不在已注册参数表中` }
    }
    const result = await runCli(config, ['params', 'set', key, String(value), '--reason', '插件页手动修改', '--source', 'manual'],
      { timeoutMs, cwd: rt.cwd, env: baseEnv, python: rt.python })
    statusCache = null
    if (result.ok) return { ok: true, value: result.data }
    return { ok: false, code: 'param-rejected', message: String(result.error || 'unknown error') }
  }
  const bridgeSyncNow = async () => {
    const dirs = activeSaveDirs()
    if (dirs.length === 0) return { ok: false, code: 'no-location', message: '没有启用的保存位置' }
    const primary = dirs[0]
    fs.mkdirSync(primary, { recursive: true })
    const outPath = path.join(primary, `snapshot-export-${localTs()}.json`)
    let snapshot = outPath
    if (rt.python) {
      const exp = await runCli(config, ['export', '--out', outPath], {
        timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
      })
      if (!exp.ok) return { ok: false, code: 'export-failed', message: String(exp.error || 'unknown error') }
    } else {
      snapshot = ''
    }
    const archived = await archiveNow('sync-now')
    if (!archived.ok) return { ok: false, code: 'archive-failed', message: archived.text }
    return {
      ok: true,
      value: {
        snapshot,
        archives: archived.files ?? [],
        removed: archived.removed ?? [],
        note: '已把当前记忆库与最新快照各写一份到所有启用的保存位置',
      },
    }
  }
  /** 0.1.2：触发词保存——写 sleep-keywords.txt（文件优先，立即生效），返回生效词表。
   *  校验：去重、非空、每词 1~20 字、最多 20 个、不含逗号/空白（由 splitWords 切分）。 */
  /** 0.1.2：触发词落盘（写 sleep-keywords.txt，文件优先、立即生效）。
   *  校验：非空、每词 ≤20 字、最多 20 个、去重；返回 { ok, words } 或错误。 */
  const writeSleepWordsFile = (words) => {
    const list = Array.isArray(words) ? words : splitWords(words)
    const cleaned = []
    for (const raw of list) {
      const word = String(raw ?? '').trim()
      if (word === '') continue
      if (word.length > 20) {
        return { ok: false, code: 'keyword-too-long', message: `触发词「${word.slice(0, 8)}…」太长：每个词最多 20 个字` }
      }
      if (!cleaned.includes(word)) cleaned.push(word)
    }
    if (cleaned.length === 0) {
      return { ok: false, code: 'keyword-empty', message: '触发词不能为空：至少保留一个词' }
    }
    if (cleaned.length > 20) {
      return { ok: false, code: 'keyword-too-many', message: '触发词最多 20 个' }
    }
    const file = path.join(dataRoot, SLEEP_FILE)
    const header = [
      '# 大肥鱼 · 睡觉触发词',
      '# 说出下面任意一个词，这一轮结束后她会做一次当日整理，并把记忆归档成 zip。',
      '# 一行一个词，也可以写成「睡觉,晚安」这种逗号分隔。# 开头是注释，随便加。',
      '# 此文件优先于插件配置里的 sleepKeywords；删掉本文件即恢复插件默认值。',
      '',
      '',
    ].join('\n')
    try {
      fs.mkdirSync(dataRoot, { recursive: true })
      fs.writeFileSync(file, `${header}${cleaned.join('\n')}\n`, 'utf8')
    } catch (error) {
      return { ok: false, code: 'keyword-write-failed', message: `写入失败：${String(error)}` }
    }
    return { ok: true, words: cleaned, file }
  }
  const bridgeSetKeywords = (words) => {
    const r = writeSleepWordsFile(words)
    if (!r.ok) return r
    return { ok: true, value: { words: r.words, file: r.file, note: '已写入 sleep-keywords.txt，立即生效' } }
  }
  /** 0.1.4：语义检索自检（各档做一次最小调用）；CLI 跑通即 ok，结果里 ok=false 由 UI 显示原因。 */
  const bridgeTestEmbed = async () => {
    if (!rt.python) return { ok: false, code: 'no-python', message: '未找到 Python 解释器' }
    const r = await runCli(config, ['embed', 'test'], {
      timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
    })
    if (!r.ok || !r.data || typeof r.data !== 'object') {
      return { ok: false, code: 'embed-test-failed', message: String((r && r.error) || 'unknown error') }
    }
    return { ok: true, value: r.data }
  }
  /** 0.1.4：立即重建向量（有向量档位）：对内容变更/未向量化的 active 节点批量补向量。 */
  const bridgeReembedNow = async () => {
    if (!rt.python) return { ok: false, code: 'no-python', message: '未找到 Python 解释器' }
    const r = await runCli(config, ['reembed'], {
      timeoutMs: DAILY_TIMEOUT_MS, cwd: rt.cwd, env: baseEnv, python: rt.python,
    })
    statusCache = null
    if (!r.ok || !r.data || typeof r.data !== 'object') {
      return { ok: false, code: 'reembed-failed', message: String((r && r.error) || 'unknown error') }
    }
    return { ok: true, value: r.data }
  }
  /**
   * 0.1.4：一键配置「本地模型」档——① 确保 fastembed 可导入（缺则 pip 安装，失败自动换镜像重试）
   * ② 成功则把档位切到 local 并保存（立即生效）③ 跑一次自检（首次会下载模型文件）。
   * 每一步都回传给 UI 展示；pip 网络不通等失败不会抛错，而是返回 value.ok=false + steps。
   */
  const bridgeEmbedInstallLocal = async () => {
    if (!rt.python) return { ok: false, code: 'no-python', message: '未找到 Python 解释器' }
    const r = await runCli(config, ['embed', 'install'], {
      timeoutMs: EMBED_INSTALL_TIMEOUT_MS, cwd: rt.cwd, env: baseEnv, python: rt.python,
    })
    statusCache = null
    if (!r.ok || !r.data || typeof r.data !== 'object') {
      return { ok: false, code: 'embed-install-failed', message: String((r && r.error) || 'unknown error') }
    }
    const data = r.data
    if (!data.ok) return { ok: true, value: { ...data, enabled: false } }
    const cur = effectiveRuntime().embed
    // 用 local 档的临时环境先自检（不改已保存设置）；首次会下载模型——HF 直连不通时
    // embed.py 会自动改试 hf-mirror。自检通过才把档位切到 local；失败则保持原档位。
    const localEnv = { ...baseEnv, ...embedEnvOf({ ...cur, backend: 'local' }) }
    const t = await runCli(config, ['embed', 'test'], {
      timeoutMs: EMBED_INSTALL_TIMEOUT_MS, cwd: rt.cwd, env: localEnv, python: rt.python,
    })
    const test = (t.ok && t.data && typeof t.data === 'object') ? t.data : { ok: false, error: String((t && t.error) || 'unknown error') }
    let enabled = false
    if (test.ok) {
      const raw = readRuntimeSettings()
      const v = validateEmbedSettings({ ...cur, backend: 'local' }, cur)
      if (v.ok) {
        raw.embed = v.embed
        bumpSettingsRev(raw)
        writeRuntimeSettings(raw)
        statusCache = null
        enabled = true
      }
    }
    return { ok: true, value: { ...data, enabled, test } }
  }
  /** 0.1.4：扫描本机已部署的模型服务（Ollama / LM Studio / llama.cpp / vLLM / …），列出可用模型。 */
  const bridgeScanLocalModels = async () => {
    const extra = []
    const cur = effectiveRuntime().embed
    if (cur.backend === 'openai' && cur.baseUrl) extra.push(cur.baseUrl)
    const servers = await scanLocalServers({ extraUrls: extra })
    return { ok: true, value: { servers } }
  }
  const bridgeMutate = async (body) => {
    switch (body?.op) {
      case 'set-runtime': return bridgeSetRuntime(body.value, body.baseRev)
      case 'set-plugin-config': return bridgeSetPluginConfig(body.value)
      case 'set-param': return bridgeSetParam(body.key, body.value)
      case 'sync-now': return bridgeSyncNow()
      case 'set-keywords': return bridgeSetKeywords(body.value?.words)
      case 'test-embed': return bridgeTestEmbed()
      case 'reembed-now': return bridgeReembedNow()
      case 'embed-install-local': return bridgeEmbedInstallLocal()
      case 'scan-local-models': return bridgeScanLocalModels()
      default: return { ok: false, code: 'unknown-op', message: `unknown mutate op: ${String(body?.op)}` }
    }
  }
  if (typeof ctx.inject !== 'function') return
  ctx.inject(['webServer'], (sctx) => {
    sctx.effect(() => {
      const routes = [
        {
          kind: 'exact',
          path: `${BRIDGE_PREFIX}/describe`,
          handler: async (req, res) => {
            if (!bridgeGuard(req, res)) return
            bridgeWriteJson(res, 200, { ok: true, value: await bridgeDescribe() })
          },
        },
        {
          kind: 'exact',
          path: `${BRIDGE_PREFIX}/mutate`,
          handler: async (req, res) => {
            if (!bridgeGuard(req, res)) return
            const body = await bridgeReadBody(req)
            if (body === undefined) {
              bridgeWriteJson(res, 400, { ok: false, code: 'bad-json', message: 'malformed JSON body' })
              return
            }
            bridgeWriteJson(res, 200, await bridgeMutate(body))
          },
        },
      ]
      // 逐条注册：webServer.register 撞名会抛错，前面的路由仍随 fiber 一起撤除
      for (const route of routes) {
        sctx.effect(() => sctx.get('webServer').register(route), `dafeiyu: ${route.path}`)
      }
    }, 'dafeiyu: settings bridge')
  })
}
