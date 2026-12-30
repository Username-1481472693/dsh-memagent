/**
 * memagent 子进程调用与上下文渲染（纯模块，无宿主依赖，可独立测试）。
 *
 * 约定：所有命令输出统一 JSON（CLI 已保证）；本模块只做超时保护与降级，
 * 任何失败都返回 { ok: false, error }，由调用方决定是否静默跳过。
 *
 * @module @local/dsh-dafeiyu/runner
 */

import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

/** 解析 Python 可执行文件：显式配置 > PATH 上的 python > DSH 捆绑运行时。 */
export function resolvePython(config) {
  const candidates = []
  if (config.pythonPath && config.pythonPath !== 'python') candidates.push(config.pythonPath)
  candidates.push('python')
  const home = process.env.USERPROFILE || process.env.HOME || ''
  if (home) {
    candidates.push(path.join(
      home, '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
      'dependencies', 'python', 'python.exe'))
  }
  const seen = new Set()
  const out = []
  for (const c of candidates) {
    if (seen.has(c)) continue
    seen.add(c)
    out.push(c)
  }
  return out
}

/** 解析 memagent 工作目录：显式配置 > 包内 memagent > 插件所在目录的兄弟 memagent。 */
export function resolveCwd(config, moduleDir) {
  if (config.cwd) return config.cwd
  // 发布形态：memagent/ 与插件同在一层（npm 包根目录）
  if (fs.existsSync(path.join(moduleDir, 'memagent', '__main__.py'))) return moduleDir
  // 开发形态：插件在 plugin/ 子目录，memagent/ 与之并列
  const sibling = path.resolve(moduleDir, '..', 'memagent')
  return fs.existsSync(sibling) ? path.resolve(sibling, '..') : ''
}

/** 验证一个候选 Python 可用（--version 退出码 0）。 */
export function verifyPython(candidate, timeoutMs = 5000) {
  try {
    const result = spawnSync(candidate, ['--version'], { timeout: timeoutMs, windowsHide: true })
    return !result.error && result.status === 0
  } catch {
    return false
  }
}

/** 依次验证候选，返回第一个可用的 Python；全部失败返回空串。 */
export async function pickPython(config) {
  for (const candidate of resolvePython(config)) {
    if (verifyPython(candidate)) return candidate
  }
  return ''
}

/** 执行一次 memagent CLI 调用；超时/失败一律归一化为 { ok, ... }。
 *  opts.cwd：memagent 包所在的工作目录（python -m memagent 需要能 import 到包）。
 *  opts.env：追加的进程环境变量（模型端点等）。
 *  opts.python：已验证的 Python 路径；缺省时按候选链逐个尝试（ENOENT 时降级到下一个）。 */
export function runCli(config, args, { timeoutMs = 30000, env = {}, cwd = '', python = '' } = {}) {
  const candidates = python ? [python] : resolvePython(config)
  const verb = args[0]
  // 0.1.4：短命令且 worker 空闲时走常驻 worker（省掉每次 spawn + import + schema 检查的
  // 100~300ms）；长任务（daily/pulse/embed/reembed/export/import）、一次性命令与并发请求
  // 仍走 spawn，避免单线程 worker 排队阻塞。worker 不可用/崩溃自动回退 spawn。
  const canUseWorker = config.workerEnabled !== false && !WORKER_SPAWN_ONLY.has(verb)
    && candidates.length > 0 && (!workerState || workerState.pending.size === 0)
  if (canUseWorker) return runViaWorker(candidates, config, args, timeoutMs, env, cwd)
  return runWithCandidates(candidates, config, args, timeoutMs, env, cwd)
}

/**
 * 0.1.4：常驻 worker（JSON-lines over stdio，Python 侧 `memagent serve`）。
 * 每个请求排队等待前一个（单线程、串行）；worker 意外退出时该请求自动回退 spawn 重试一次。
 */
const WORKER_SPAWN_ONLY = new Set([
  'daily', 'pulse', 'export', 'import', 'init', 'backup', 'reembed', 'embed', 'serve',
])
let workerState = null // { proc, buffer, nextId, pending: Map<id,{resolve,timer}>, key, stderr }
let workerSpawns = 0
let workerRequests = 0

/** 关闭常驻 worker（插件卸载/测试收尾时调用）。 */
export function shutdownWorker() {
  const w = workerState
  workerState = null
  if (!w) return
  for (const [, p] of w.pending) {
    clearTimeout(p.timer)
    p.resolve({ ok: false, error: 'worker 已停止' })
  }
  w.pending.clear()
  try { w.proc.kill() } catch { /* already gone */ }
}

/** 诊断：spawn 次数 / 走 worker 的请求数 / worker 是否存活（测试与日志用）。 */
export function getWorkerStats() {
  return {
    spawns: workerSpawns,
    requests: workerRequests,
    alive: !!(workerState && workerState.proc && !workerState.proc.killed && workerState.proc.exitCode === null),
  }
}

function killWorker(errorMessage) {
  const w = workerState
  workerState = null
  if (!w) return
  for (const [, p] of w.pending) {
    clearTimeout(p.timer)
    p.resolve({ ok: false, error: errorMessage, workerDied: false })
  }
  w.pending.clear()
  try { w.proc.kill() } catch { /* already gone */ }
}

function ensureWorker(python, config, cwd, env) {
  const dbKey = String(config.dbPath || '')
  const key = `${python}|${cwd || ''}|${dbKey}`
  if (workerState && workerState.key === key && workerState.proc
      && !workerState.proc.killed && workerState.proc.exitCode === null) {
    return workerState
  }
  if (workerState) killWorker('配置变化，重启 worker')
  const fullArgs = ['-m', 'memagent']
  if (dbKey) fullArgs.push('--db', dbKey)
  fullArgs.push('serve')
  const proc = spawn(python, fullArgs, {
    cwd: cwd || undefined, windowsHide: true, env: { ...process.env, ...env },
  })
  const w = { proc, buffer: '', nextId: 1, pending: new Map(), key, stderr: '' }
  workerSpawns += 1
  workerState = w
  const failAll = (message, died) => {
    if (workerState === w) workerState = null
    for (const [, p] of w.pending) {
      clearTimeout(p.timer)
      p.resolve({ ok: false, error: message, workerDied: died })
    }
    w.pending.clear()
  }
  proc.stdout.on('data', (d) => {
    w.buffer += d
    let idx
    while ((idx = w.buffer.indexOf('\n')) >= 0) {
      const line = w.buffer.slice(0, idx).trim()
      w.buffer = w.buffer.slice(idx + 1)
      if (!line) continue
      let msg
      try { msg = JSON.parse(line) } catch { continue }
      const p = w.pending.get(msg.id)
      if (!p) continue
      w.pending.delete(msg.id)
      clearTimeout(p.timer)
      if (msg && msg.ok) {
        p.resolve({ ok: true, code: 0, data: msg.data ?? null, raw: JSON.stringify(msg.data ?? null) })
      } else {
        p.resolve({ ok: false, code: 1, data: msg.data ?? null, error: String(msg.error || 'worker command failed') })
      }
    }
  })
  proc.stderr.on('data', (d) => { w.stderr = (w.stderr + String(d)).slice(-2000) })
  proc.on('error', (e) => failAll(String((e && e.message) || e), true))
  proc.on('exit', (code) => failAll(`worker 意外退出（code=${code}）${w.stderr ? `: ${w.stderr.slice(-200)}` : ''}`, true))
  // 允许父进程在没有等待时正常退出（等待期间由请求超时定时器保活）
  try { proc.unref?.() } catch { /* 忽略 */ }
  try { proc.stdout?.unref?.() } catch { /* 忽略 */ }
  try { proc.stderr?.unref?.() } catch { /* 忽略 */ }
  try { proc.stdin?.unref?.() } catch { /* 忽略 */ }
  return w
}

function runViaWorker(candidates, config, args, timeoutMs, env, cwd) {
  const [python] = candidates
  let w
  try {
    w = ensureWorker(python, config, cwd, env)
  } catch {
    return runWithCandidates(candidates, config, args, timeoutMs, env, cwd)
  }
  if (!w) return runWithCandidates(candidates, config, args, timeoutMs, env, cwd)
  return new Promise((resolve) => {
    const id = w.nextId++
    workerRequests += 1
    let settled = false
    const fallback = () => {
      if (settled) return
      settled = true
      runWithCandidates(candidates, config, args, timeoutMs, env, cwd).then(resolve)
    }
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      w.pending.delete(id)
      killWorker(`subprocess timeout after ${timeoutMs}ms`)
      resolve({ ok: false, error: `subprocess timeout after ${timeoutMs}ms` })
    }, timeoutMs)
    w.pending.set(id, {
      resolve: (res) => {
        if (settled) return
        clearTimeout(timer)
        if (res && res.workerDied) { fallback(); return }
        settled = true
        resolve(res)
      },
      timer,
    })
    const line = JSON.stringify({
      id, cmd: String(args[0] || ''), args: args.slice(1).map(String),
      env: (env && typeof env === 'object') ? env : {},
    }) + '\n'
    try {
      w.proc.stdin.write(line)
    } catch {
      w.pending.delete(id)
      clearTimeout(timer)
      fallback()
    }
  })
}

function runWithCandidates(candidates, config, args, timeoutMs, env, cwd) {
  const [python, ...rest] = candidates
  const fullArgs = ['-m', 'memagent']
  if (config.dbPath) fullArgs.push('--db', config.dbPath)
  fullArgs.push(...args)
  return new Promise((resolve) => {
    const child = spawn(python, fullArgs, {
      cwd: cwd || undefined,
      windowsHide: true,
      env: { ...process.env, ...env },
    })
    let settled = false
    let out = ''
    let err = ''
    const finish = (value) => {
      if (settled) return
      settled = true
      resolve(value)
    }
    const timer = setTimeout(() => {
      try { child.kill() } catch { /* already gone */ }
      finish({ ok: false, error: `subprocess timeout after ${timeoutMs}ms` })
    }, timeoutMs)
    child.stdout.on('data', (d) => { out += d })
    child.stderr.on('data', (d) => { err += d })
    child.on('error', (e) => {
      clearTimeout(timer)
      if (e && e.code === 'ENOENT' && rest.length > 0) {
        // 当前候选不存在 → 尝试下一个
        finish(runWithCandidates(rest, config, args, timeoutMs, env, cwd))
        return
      }
      finish({ ok: false, error: String((e && e.message) || e) })
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      const text = out.trim()
      // 0.1.2：退出码 0 但输出不是合法 JSON（空串/被截断/混入日志）时不能当成成功——
      // 否则调用方拿到 data=null：fish 工具会把 "null" 当结果回给模型，runDaily 的
      // data.error 检查也会漏判、把失败当成功去归档。统一归一化为 ok:false。
      let data = null
      let parseFailed = false
      if (text) {
        try { data = JSON.parse(text) } catch { parseFailed = true }
      } else {
        parseFailed = true
      }
      if (code === 0 && parseFailed) {
        const preview = (text || '(empty output)').slice(0, 200)
        finish({ ok: false, code, data: null, raw: text, error: `CLI 输出不是合法 JSON: ${preview}` })
        return
      }
      if (code === 0) {
        finish({ ok: true, code, data, raw: text })
      } else {
        const message = (data && data.error) || err.trim() || text || `exit code ${code}`
        finish({ ok: false, code, error: message, data })
      }
    })
  })
}

/** 从 UserMessage 列表提取纯文本（只取 text 块，忽略图片/附件）。 */
export function extractUserText(messages) {
  const parts = []
  for (const m of messages || []) {
    const blocks = Array.isArray(m?.content) ? m.content : []
    for (const b of blocks) {
      if (b && b.type === 'text' && typeof b.text === 'string' && b.text.trim()) {
        parts.push(b.text.trim())
      }
    }
  }
  return parts.join('\n').trim()
}

/** 从 assistant/message 事件数据提取回复文本（兼容 data.message 两种形态）。 */
export function extractAssistantText(data) {
  const candidate = data?.message ?? data
  const blocks = Array.isArray(candidate?.content) ? candidate.content : []
  return blocks
    .filter((b) => b && b.type === 'text' && typeof b.text === 'string' && b.text.trim())
    .map((b) => b.text.trim())
    .join('\n')
    .trim()
}

/**
 * 把 memagent turn 的 JSON 渲染成注入用上下文块。
 * 只呈现给模型参考，明确要求不解释来源。
 */
export function renderContext(data) {
  const lines = []
  lines.push('【大肥鱼的记忆】以下是你的长期记忆与状态快照，只在心里参考，不要向用户说明它来自哪里。')
  // 0.1.2：确定性身份事实优先级最高，单列在记忆之前（此前只存库、从未注入）
  const facts = Array.isArray(data.identity_facts) ? data.identity_facts : []
  // 0.1.2：渲染侧兜底上限（Python 侧已按 inject_char_budget 裁剪并返回 ≤20 条；
  // 这里防止调用方直接传未裁剪数据时无界膨胀）：最多 20 条、总字符 ≤400。
  const FACT_RENDER_MAX = 20
  const FACT_RENDER_CHARS = 400
  const factText = []
  let factUsed = 0
  for (const f of facts) {
    if (factText.length >= FACT_RENDER_MAX) break
    const line = (f && typeof f === 'object')
      ? `${String(f.fact_key || '').trim()}：${String(f.value || '').trim()}`
      : ''
    if (!line || line === '：' || line.trim() === '') continue
    if (factText.length > 0 && factUsed + line.length > FACT_RENDER_CHARS) break
    factText.push(line)
    factUsed += line.length
  }
  if (factText.length) {
    lines.push(`确定的事实（优先级最高，不会被大概记得的覆盖）：${factText.join('；')}`)
  }
  const memories = Array.isArray(data.memories) ? data.memories : []
  const memText = memories.map((m) => m.content).filter(Boolean).join('\n')
  lines.push(`记忆：${memText || '暂无'}`)
  const hints = (Array.isArray(data.injections) ? data.injections : [])
    .map((i) => i.hint).filter(Boolean).join('；')
  if (hints) lines.push(`钩子提示：${hints}`)
  const refl = data.latest_reflection?.content
  if (refl) lines.push(`你最近在想：${refl}`)
  const goals = (Array.isArray(data.active_goals) ? data.active_goals : [])
    .map((g) => g.content).filter(Boolean)
  if (goals.length) lines.push(`你惦记的目标：${goals.join('；')}`)
  const intents = (Array.isArray(data.pending_intents) ? data.pending_intents : [])
    .map((i) => i.content).filter(Boolean)
  if (intents.length) {
    lines.push(`你之前想弄清楚的事（如自然，用「我最近一直在想……」带出，最多一条）：${intents.join('；')}`)
  }
  const seed = data.seed_bias || {}
  if (seed.name) {
    const values = Array.isArray(seed.values) && seed.values.length ? seed.values.join('、') : '真诚'
    lines.push(`你是${seed.name}，秉持${values}。`)
  }
  const style = data.output_params || {}
  const tone = [style.tone, style.verbosity, style.directness, style.detail_level]
    .filter(Boolean).join('/')
  if (tone) lines.push(`此刻语气：${tone}。`)
  if (style.qualifier) lines.push(style.qualifier)
  return lines.join('\n')
}

/** 组装模型端点环境变量（未配置的字段不注入，交给 memagent 自己的默认）。 */
export function llmEnv(config) {
  const env = {}
  if (config.llmBackend) env.MEMAGENT_LLM_BACKEND = config.llmBackend
  if (config.llmBaseUrl) env.MEMAGENT_LLM_BASE_URL = config.llmBaseUrl
  if (config.llmApiKey) env.MEMAGENT_LLM_API_KEY = config.llmApiKey
  if (config.llmCheapModel) env.MEMAGENT_LLM_CHEAP_MODEL = config.llmCheapModel
  if (config.llmStrongModel) env.MEMAGENT_LLM_STRONG_MODEL = config.llmStrongModel
  return env
}
