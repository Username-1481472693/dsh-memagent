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
import {
  runCli, resolveCwd, pickPython, extractUserText, extractAssistantText,
  renderContext, llmEnv,
} from './runner.js'
import { startLlmBridge } from './bridge.js'
import { archiveFolder } from './archive.js'

/** Loader 诊断用的插件名。 */
export const name = 'dafeiyu'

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
    'bridgeEnabled']) {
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
  c.archiveKeep = num(c.archiveKeep, DEFAULTS.archiveKeep, 1)
  return c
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

function isSleepText(config, text, dataRoot) {
  const normalized = String(text ?? '').trim()
  if (normalized === '') return false
  return sleepWords(config, dataRoot).some((word) => normalized === word
    || normalized.startsWith(`${word}`) && normalized.length <= word.length + 6)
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
        'params_show', 'pulse', 'daily', 'backup', 'pulse_every', 'sleep_words'],
      description: 'Operation to run against the memory system.',
    },
    query: { type: 'string', description: 'Recall query text (op=recall).' },
    key: { type: 'string', description: 'Fact key (op=fact_set/fact_unset/fact_rollback).' },
    value: { type: 'string', description: 'Fact value (op=fact_set). Question-like values are rejected by the memory gate.' },
    topic: { type: 'string', description: 'Care topic, de-identified (op=care_add).' },
    days: { type: 'integer', description: 'Expiry in days from now (op=care_add).' },
    salience: { type: 'number', description: 'Salience 0~1 (op=care_add).' },
    id: { type: 'integer', description: 'Care thread or belief candidate id.' },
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
  pulse: () => ['pulse'],
  daily: () => ['daily'],
}

/** fish_admin 工具：记忆库管理（定向遗忘 / 快照导入导出 / 节点查看 / 时间线）。 */
const ADMIN_TOOL_PARAMETERS = {
  type: 'object',
  properties: {
    op: {
      type: 'string',
      enum: ['forget', 'unforget', 'export', 'import', 'nodes', 'replay'],
      description: 'Administrative operation on the memory store.',
    },
    id: { type: 'integer', description: 'Node id (op=forget/unforget/replay).' },
    subtree: {
      type: 'boolean',
      description: 'Include descendant nodes (op=forget/unforget/replay).',
    },
    path: {
      type: 'string',
      description: 'Snapshot file (op=import): an absolute path inside the backups '
        + 'directory, or a file name inside it.',
    },
    mode: {
      type: 'string',
      enum: ['merge', 'replace'],
      description: 'Import mode (op=import, default merge). replace wipes the store '
        + 'and REQUIRES confirm=true; an automatic pre-import backup is exported first.',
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
    confirm: {
      type: 'boolean',
      description: 'Must be true for op=import with mode=replace.',
    },
  },
  required: ['op'],
}

/** fish_admin 的只读操作（并发安全、卡片类型）。 */
const ADMIN_READ_OPS = new Set(['export', 'nodes', 'replay'])

/** op → memagent CLI 参数映射；export 的 --out 由 execute 注入受控路径。 */
const ADMIN_TOOL_OPS = {
  forget: (a) => ['forget', String(a.id), ...(a.subtree ? ['--subtree'] : [])],
  unforget: (a) => ['unforget', String(a.id), ...(a.subtree ? ['--subtree'] : [])],
  export: (_a, outPath) => ['export', '--out', outPath],
  import: (a, resolvedPath) => ['import', resolvedPath,
    ...(a.mode ? ['--mode', String(a.mode)] : [])],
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

  /** 每个根会话最近一次真实用户输入与最后提交的助手回复（回合收尾时成对写回）。 */
  const lastUserText = new Map()
  const pendingWrite = new Map()
  /** 本轮用户是否说了「睡觉」：即使没有注入成功，也要在收尾触发 daily。 */
  const sleepPending = new Map()

  // ---- 模型环回桥：让 memagent 跟随 DSH 当前模型选择（未显式配置端点时启用） ----
  let bridge
  if (config.bridgeEnabled && !config.llmBaseUrl) {
    try {
      bridge = await startLlmBridge(ctx, {
        logger: ctx.logger,
        maxTokens: config.bridgeMaxTokens,
        timeoutMs: Math.max(timeoutMs * 4, 120000),
      })
      log(ctx, 'info', `模型环回桥已启动：${bridge.baseURL}`)
    } catch (error) {
      log(ctx, 'warn', `模型环回桥启动失败，memagent 将退回离线桩: ${String(error)}`)
    }
  }
  const baseEnv = {
    ...(bridge === undefined ? {} : {
      MEMAGENT_LLM_BACKEND: 'openai',
      MEMAGENT_LLM_BASE_URL: bridge.baseURL,
      MEMAGENT_LLM_API_KEY: bridge.apiKey,
      MEMAGENT_LLM_MODEL: 'dsh-current',
      MEMAGENT_LLM_CHEAP_MODEL: 'dsh-current',
      MEMAGENT_LLM_STRONG_MODEL: 'dsh-current',
      MEMAGENT_LLM_TIMEOUT: '120',
    }),
    ...rt.env,
  }
  const envFor = (agent) => ({ ...baseEnv, ...routeEnv(agent) })

  // ---- 记忆归档：daily 成功后，把「记忆数据」压成带时间戳的 zip 放进备份目录 ----
  // 归档源必须是数据目录，不是代码目录：
  //  - 开发形态：mem.db 与 memagent/*.py 同级，归档其所在目录；
  //  - 发布形态：mem.db 在 dataRoot（~/.dsh/dafeiyu），memagent/ 里只有源码，
  //    此时若还归档 memagent/ 会得到一个「只有 .py、没有记忆」的空备份。
  // archive.js 内部按白名单只收 mem.db(+wal/shm) 与 backups/snapshot-*.json。
  const archiveSource = config.archiveSource
    || (bundled ? dataRoot : path.join(rt.cwd || moduleDir, 'memagent'))
  const archiveDir = config.archiveDir || path.join(dataRoot, 'backups')
  // 明确的库文件：优先 config.dbPath；开发形态下 mem.db 就在归档源里，交给目录探测
  const archiveDb = config.dbPath ? path.resolve(config.dbPath) : ''
  const archiveNow = async (reason) => {
    try {
      const result = await archiveFolder(archiveSource, archiveDir, {
        keep: config.archiveKeep,
        logger: ctx.logger,
        dbFile: archiveDb,
      })
      log(ctx, 'info', `记忆已归档（${reason}）：${result.file}`)
      return { ok: true, text: result.file, removed: result.removed }
    } catch (error) {
      log(ctx, 'warn', `记忆归档失败（${reason}）: ${String(error)}`)
      return { ok: false, text: String(error) }
    }
  }

  // ---- daily：手动触发词（睡觉）或 fish 工具调用 ----
  const runDaily = async (reason) => {
    const result = await runCli(config, ['daily'], {
      timeoutMs: Math.max(timeoutMs, 240000), cwd: rt.cwd, env: baseEnv, python: rt.python,
    })
    if (!result.ok) {
      log(ctx, 'warn', `daily 失败（${reason}）: ${result.error}`)
      return { ok: false, text: String(result.error ?? 'unknown error') }
    }
    log(ctx, 'info', `daily 完成（${reason}），开始归档`)
    const archived = await archiveNow(`daily:${reason}`)
    return { ok: true, text: JSON.stringify({ daily: result.data, archive: archived.text }) }
  }

  // ---- 每轮：取记忆并注入上下文（只对根会话、轮次第一步、真实用户消息） ----
  ctx.on('agent/pre-step', async (payload, next) => {
    const decision = await next()
    if (!config.turnEnabled) return decision
    if (decision.kind === 'reject') return decision
    const agent = payload.agent
    try {
      if (delegationDepthOf(agent) > 0) return decision
      if (payload.step !== 1) return decision
      // 她自己发起的消息（主动开口/注入）不当作「用户说了什么」
      const selfSourced = payload.messages.some((m) => m?.source?.kind === SOURCE_KIND)
      if (selfSourced) {
        lastUserText.delete(agent.session.id)
        pendingWrite.delete(agent.session.id)
        return decision
      }
      const userText = extractUserText(payload.messages)
      if (!userText) return decision
      if (isSleepText(config, userText, dataRoot)) sleepPending.set(agent.session.id, true)
      const result = await runCli(config, ['turn', '--query', userText], {
        timeoutMs, cwd: rt.cwd, env: envFor(agent), python: rt.python,
      })
      if (!result.ok || !result.data) {
        if (!result.ok) log(ctx, 'warn', `turn 调用失败，本轮跳过注入: ${result.error}`)
        return decision
      }
      const text = renderContext(result.data)
      if (!text) return decision
      lastUserText.set(agent.session.id, userText)
      pendingWrite.set(agent.session.id, { userText, turn: payload.turn, reply: '' })
      return {
        ...decision,
        messages: [...decision.messages, createUserMessage({
          content: [{ type: 'text', text }],
          source: { kind: SOURCE_KIND, form: 'snapshot', sections: [{ name: SOURCE_KIND, text }] },
        })],
      }
    } catch (error) {
      log(ctx, 'warn', `pre-step 注入异常: ${String(error)}`)
      return decision
    }
  })

  // ---- 回合内：记录最后提交的助手消息（只暂存，回合收尾才成对写回） ----
  ctx.on('agent/assistant-stream', (payload) => {
    if (!config.writeEnabled) return
    const frame = payload.frame
    if (frame?.type !== 'end') return
    if (frame.outcome?.kind !== 'committed' || frame.outcome.eventType !== 'assistant/message') return
    const agent = payload.agent
    if (delegationDepthOf(agent) > 0) return
    const entry = pendingWrite.get(agent.session.id)
    if (!entry) return
    try {
      const event = agent.session.eventAt(frame.outcome.seq)
      const reply = event ? extractAssistantText(event.data) : ''
      if (!reply) return
      // 中间消息（带工具调用的）会被后续最终回复覆盖：只保留最后提交的一条
      pendingWrite.set(agent.session.id, { ...entry, reply, turn: frame.turn ?? entry.turn })
    } catch (error) {
      log(ctx, 'warn', `write 暂存异常: ${String(error)}`)
    }
  })

  // ---- 回合收尾：写回短期缓冲；说了「睡觉」就跑 daily 并归档 ----
  ctx.on('agent/turn-stopping', (payload) => {
    const agent = payload.agent
    if (delegationDepthOf(agent) > 0) return
    const entry = pendingWrite.get(agent.session.id)
    const sleeping = sleepPending.get(agent.session.id) === true
    if (sleeping) sleepPending.delete(agent.session.id)
    if (!config.writeEnabled && !sleeping) return
    const entryReady = entry !== undefined && entry.reply !== '' && entry.turn === payload.turn
    if (entryReady) pendingWrite.delete(agent.session.id)
    const writeDone = entryReady
      ? runCli(config, ['write', '--session', String(agent.session.id),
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
  })

  // ---- 主动开口：按间隔先跑 pulse 生成开场白，再在空闲根会话里取走 ----
  const pollOutbox = async (agent) => {
    if (!config.proactiveEnabled) return
    if (agent.status !== 'idle') return
    if (delegationDepthOf(agent) > 0) return
    const result = await runCli(config, ['outbox', 'fetch'], {
      timeoutMs, cwd: rt.cwd, env: envFor(agent), python: rt.python,
    })
    if (!result.ok || !result.data || result.data.status !== 'sent') return
    const opener = String(result.data.content || '').trim()
    if (!opener) return
    const text = `【大肥鱼主动开口】${opener}\n\n把上面这句当作她主动发来的开场白：用她的语气自然接下去（可以顺着说，也可以先聊别的再接上），不要解释这句话的来源。`
    try {
      agent.followup(createUserMessage({
        content: [{ type: 'text', text }],
        source: { kind: SOURCE_KIND, form: 'notice', sections: [{ name: SOURCE_KIND, text }] },
      }))
    } catch (error) {
      log(ctx, 'warn', `主动开口唤醒失败: ${String(error)}`)
    }
  }

  /** pulse 间隔（分钟级可调；fish 的 pulse_every 会改它，重启后回到配置值）。 */
  let pulseEveryMs = Math.max(60000, config.pulseEveryMs)
  let pulseTimer
  const pulseTick = async () => {
    try {
      if (config.proactiveEnabled) {
        const pulsed = await runCli(config, ['pulse'], {
          timeoutMs: Math.max(timeoutMs, 120000), cwd: rt.cwd, env: baseEnv, python: rt.python,
        })
        if (!pulsed.ok) log(ctx, 'warn', `pulse 失败: ${pulsed.error}`)
        for (const agent of ctx.agents?.list?.() ?? []) {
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
      pulseTimer = setTimeout(() => { void pulseTick() }, pulseEveryMs)
      pulseTimer.unref?.()
    }
  }
  const firstPulse = setTimeout(() => { void pulseTick() }, 8000)
  firstPulse.unref?.()

  ctx.on('agent/disposed', (payload) => {
    lastUserText.delete(payload.agent.id)
    pendingWrite.delete(payload.agent.id)
    sleepPending.delete(payload.agent.id)
  })

  // 插件卸载/重载时收尾，避免端口与定时器泄漏。
  ctx.effect(() => () => {
    clearTimeout(firstPulse)
    clearTimeout(pulseTimer)
    bridge?.close()
  })

  // ---- fish 工具：受控读写她的记忆系统 ----
  if (config.toolEnabled) {
    ctx.tools.register({
      name: 'fish',
      description: 'Read and operate the assistant\'s own long-term memory system (大肥鱼/memagent). '
        + 'Read operations: recall memories, list goals/goal tree, reflections, growth metrics, identity facts, '
        + 'intents, care threads, beliefs, params, pulse. '
        + 'Write operations (fact_set, fact_unset, fact_rollback, care_add, care_resolve, belief_approve, '
        + 'belief_reject) are logged and reversible; only perform them at the user\'s explicit request. '
        + 'Maintenance: daily (整理当天对话), backup (立刻归档记忆目录), pulse_every (改主动开口间隔分钟数). '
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
          const file = path.join(dataRoot, SLEEP_FILE)
          const wanted = splitWords(args.words)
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
        const build = TOOL_OPS[args.op]
        if (typeof build !== 'function') {
          return { ok: false, command: 'unknown op', text: `unknown op: ${args.op}` }
        }
        const cliArgs = build(args)
        const result = await runCli(config, cliArgs, {
          timeoutMs: args.op === 'daily' ? Math.max(timeoutMs, 240000) : timeoutMs,
          cwd: rt.cwd, env: baseEnv, python: rt.python,
        })
        const command = ['memagent', ...cliArgs].join(' ')
        if (result.ok) {
          if (args.op === 'daily') {
            const archived = await archiveNow('daily:fish')
            return { ok: true, command, text: JSON.stringify({ daily: result.data, archive: archived.text }, null, 2) }
          }
          return { ok: true, command, text: JSON.stringify(result.data, null, 2) }
        }
        return { ok: false, command, text: String(result.error || 'unknown error') }
      },
    })

    // ---- fish_admin 工具：记忆库管理（定向遗忘/快照/节点/时间线） ----
    const backupsDir = path.join(dataRoot, 'backups')
    const localTs = () => {
      const d = new Date()
      const pad = (v) => String(v).padStart(2, '0')
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
        + `_${pad(d.getHours())}-${pad(d.getMinutes())}-${pad(d.getSeconds())}`
    }
    const snapshotPath = (name) => path.join(backupsDir, `${name}-${localTs()}.json`)
    /** 导入路径解析：相对文件名或绝对路径都必须落在 backupsDir 内（防任意路径读写）。 */
    const resolveSnapshotPath = (input) => {
      const raw = String(input ?? '').trim()
      if (raw === '') {
        throw new Error('import 需要 path 参数：快照文件名或 backups 目录内的绝对路径')
      }
      const abs = path.isAbsolute(raw) ? path.resolve(raw) : path.resolve(backupsDir, raw)
      const rel = path.relative(path.resolve(backupsDir), abs)
      if (rel.startsWith('..') || path.isAbsolute(rel)) {
        throw new Error(`path 必须位于备份目录内：${backupsDir}`)
      }
      return abs
    }
    const adminTimeout = 60000
    ctx.tools.register({
      name: 'fish_admin',
      description: 'Administer the assistant\'s own long-term memory store (大肥鱼/memagent): '
        + 'forget/unforget nodes (soft-delete, reversible; protected root/trunk/self nodes are rejected), '
        + 'export a snapshot JSON to the backups directory, import a snapshot (mode=replace wipes '
        + 'the store and requires confirm=true plus an automatic pre-import backup), '
        + 'list nodes with type/status/protect filters, replay a node timeline. '
        + 'Results are JSON text. Import/forget must be done only at the user\'s explicit request.',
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
            fs.mkdirSync(backupsDir, { recursive: true })
            const outPath = snapshotPath('snapshot-export')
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
          if (args.op === 'import') {
            const resolvedPath = resolveSnapshotPath(args.path)
            if (!fs.existsSync(resolvedPath)) {
              return { ok: false, command: 'dafeiyu import', text: `快照文件不存在：${resolvedPath}` }
            }
            const mode = String(args.mode || 'merge')
            if (mode === 'replace') {
              if (args.confirm !== true) {
                return {
                  ok: false, command: 'dafeiyu import',
                  text: 'mode=replace 会清空 17 张记忆表且不可逆：必须显式传 confirm=true 才执行。',
                }
              }
              fs.mkdirSync(backupsDir, { recursive: true })
              const prePath = snapshotPath('snapshot-pre-import')
              const pre = await runCli(config, ADMIN_TOOL_OPS.export(args, prePath), {
                timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
              })
              if (!pre.ok) {
                return {
                  ok: false, command: 'dafeiyu import',
                  text: `replace 前自动备份失败，已中止导入：${String(pre.error || 'unknown error')}`,
                }
              }
              const cliArgs = ADMIN_TOOL_OPS.import(args, resolvedPath)
              const result = await runCli(config, cliArgs, {
                timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
              })
              const command = ['memagent', ...cliArgs].join(' ')
              if (!result.ok) return { ok: false, command, text: String(result.error || 'unknown error') }
              return {
                ok: true, command,
                text: JSON.stringify({ pre_backup: prePath, stats: result.data }, null, 2),
              }
            }
            const cliArgs = ADMIN_TOOL_OPS.import(args, resolvedPath)
            const result = await runCli(config, cliArgs, {
              timeoutMs: adminTimeout, cwd: rt.cwd, env: baseEnv, python: rt.python,
            })
            const command = ['memagent', ...cliArgs].join(' ')
            if (!result.ok) return { ok: false, command, text: String(result.error || 'unknown error') }
            return { ok: true, command, text: JSON.stringify(result.data, null, 2) }
          }
          if (['forget', 'unforget', 'replay'].includes(args.op)
            && !Number.isInteger(args.id)) {
            return {
              ok: false, command: `dafeiyu ${args.op}`,
              text: `${args.op} 需要整数 id 参数`,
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
}
