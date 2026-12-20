/**
 * 插件接线离线冒烟：用最小 fake ctx 驱动 index.js 的 apply，
 * 验证 pre-step 注入 / 自来源跳过 / write 回写 / 工具注册 / 定时器生命周期。
 * 运行：node test/plugin.smoke.mjs（真实调用 memagent CLI，使用临时库）。
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'
import { apply } from '../index.js'
import { runCli } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const dbPath = path.join(here, '_test_plugin.db')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
// 捆绑运行时存在则用捆绑，否则交给 pickPython 的 PATH 兜底（环境无关）
const python = fs.existsSync(bundled) ? bundled : ''

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  const cleanups = []
  try {
    const handlers = new Map()
    const tools = []
    const fakeCtx = {
      logger: null,
      on(name, fn) { handlers.set(name, fn) },
      tools: { register(def) { tools.push(def) } },
      get: () => undefined,
      effect(fn) { cleanups.push(fn()) },
    }
    const config = {
      pythonPath: python,
      cwd: root,
      dbPath,
      turnEnabled: true,
      writeEnabled: true,
      proactiveEnabled: true,
      pollIntervalMs: 60000,
      pulseEveryMs: 30 * 60 * 1000,
      timeoutMs: 30000,
      toolEnabled: true,
    }

    await apply(fakeCtx, config)

    // 1) 事件接线齐全（主动开口已改为进程级 pulse 定时器，不再有 agent/created）
    for (const ev of ['agent/pre-step', 'agent/assistant-stream', 'agent/turn-stopping', 'agent/disposed']) {
      assert.ok(typeof handlers.get(ev) === 'function', `应注册 ${ev}`)
    }
    // 2) fish + fish_admin 两个工具注册
    assert.equal(tools.length, 2, '应注册两个工具')
    const fish = tools.find((t) => t.name === 'fish')
    const fishAdmin = tools.find((t) => t.name === 'fish_admin')
    assert.ok(fish, '应注册 fish 工具')
    assert.ok(fishAdmin, '应注册 fish_admin 工具')
    assert.deepEqual(fish.parameters.required, ['op'])
    assert.equal(typeof fish.execute, 'function')
    assert.deepEqual(fishAdmin.parameters.required, ['op'])
    assert.deepEqual(fishAdmin.parameters.properties.op.enum,
      ['export', 'nodes', 'replay', 'storage', 'storage_update'])
    assert.ok(fish.parameters.properties.op.enum.includes('params_set'), 'fish 应有 params_set op')
    assert.ok(fish.parameters.properties.op.enum.includes('schedule'), 'fish 应有 schedule op')
    assert.equal(typeof fishAdmin.execute, 'function')

    // 3) pre-step 注入
    const agent = {
      id: 'sess-test',
      options: {},
      status: 'idle',
      session: {
        id: 'sess-test',
        header: { delegationDepth: 0 },
        eventAt: () => ({ type: 'assistant/message', data: { content: [{ type: 'text', text: '回复测试' }] } }),
      },
    }
    const userMsg = { role: 'user', content: [{ type: 'text', text: '你好，大肥鱼' }], source: { kind: 'user-prompt' } }
    const decision = await handlers.get('agent/pre-step')(
      { agent, messages: [userMsg], turn: 1, step: 1, signal: new AbortController().signal },
      async () => ({ kind: 'enter', messages: [userMsg] }))
    assert.equal(decision.kind, 'enter')
    assert.equal(decision.messages.length, 2, '应注入一条上下文消息')
    assert.ok(decision.messages[1].content[0].text.includes('大肥鱼的记忆'), '注入内容应含记忆头')

    // 4) write 回写（assistant-stream 暂存 → turn-stopping 成对写回，且只写一次）
    handlers.get('agent/assistant-stream')({ agent, frame: {
      type: 'end',
      turn: 1,
      outcome: { kind: 'committed', eventType: 'assistant/message', seq: 0 },
    } })
    await sleep(800)
    const before = await runCli(config, ['recall', '你好'], { python, cwd: root })
    assert.ok(!JSON.stringify(before.data).includes('你好，大肥鱼'), '回合收尾前不应写回')
    handlers.get('agent/turn-stopping')({ agent, turn: 1 })
    handlers.get('agent/turn-stopping')({ agent, turn: 1 })  // 重复触发应无害
    await sleep(2500)
    const recall = await runCli(config, ['recall', '你好'], { python, cwd: root })
    assert.ok(recall.ok, 'recall 应成功')
    const hitCount = (JSON.stringify(recall.data).match(/你好，大肥鱼/g) || []).length
    assert.equal(hitCount, 1, 'write 应恰好写回一次')

    // 5) 她自己发起的消息不注入
    const selfMsg = { role: 'user', content: [{ type: 'text', text: '【大肥鱼主动开口】…' }], source: { kind: 'dafeiyu' } }
    const decision2 = await handlers.get('agent/pre-step')(
      { agent, messages: [selfMsg], turn: 2, step: 1, signal: new AbortController().signal },
      async () => ({ kind: 'enter', messages: [selfMsg] }))
    assert.equal(decision2.messages.length, 1, '自来源消息不应注入')

    // 6) 生命周期收尾
    handlers.get('agent/disposed')({ agent })
    assert.ok(true, 'agent/disposed 无异常')

    // 7) 工具 execute 直通
    const toolResult = await fish.execute({ op: 'facts' })
    assert.equal(toolResult.ok, true, 'fish facts 应成功')
    assert.equal(toolResult.command, 'memagent fact list')

    console.log('plugin 接线冒烟全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
}

main().catch((e) => { console.error('冒烟失败:', e); process.exit(1) })
