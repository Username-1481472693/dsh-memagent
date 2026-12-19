/**
 * runner.js 离线单测：不依赖宿主，用 DSH 捆绑 Node 直接运行。
 * 运行：node test/runner.test.mjs（在本仓库根目录运行）。
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'
import {
  resolvePython, verifyPython, pickPython, runCli, resolveCwd,
  extractUserText, extractAssistantText, renderContext, llmEnv,
} from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const dbPath = path.join(here, '_test_runner.db')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const config = { pythonPath: '', cwd: root, dbPath }

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  try {
    // 1) Python 解析与验证（捆绑运行时存在才验捆绑，否则验证 PATH 上的 python 兜底）
    const candidates = resolvePython({ pythonPath: '' })
    assert.ok(candidates.includes(bundled), '捆绑运行时应在候选列表: ' + candidates.join(' | '))
    if (fs.existsSync(bundled)) {
      assert.ok(verifyPython(bundled), '捆绑运行时应验证通过')
    } else {
      assert.ok(verifyPython('python'), '无捆绑运行时时 PATH 上的 python 应验证通过')
    }
    const picked = await pickPython(config)
    assert.ok(picked, 'pickPython 应找到可用解释器: ' + picked)

    // 2) cwd 解析：未显式配置时应自动认出包内 memagent
    const auto = resolveCwd({}, root)
    assert.ok(auto !== '', '应自动解析出 memagent 所在目录')
    assert.ok(fs.existsSync(path.join(auto, 'memagent', '__main__.py')), 'cwd 应指向含 memagent 的目录: ' + auto)
    const cwd = resolveCwd(config, root)
    assert.equal(cwd, root, '显式配置应优先: ' + cwd)

    // 3) turn 调用
    const t = await runCli(config, ['turn', '--query', '你好，大肥鱼'], { python: picked, cwd })
    assert.ok(t.ok, 'turn 应成功: ' + JSON.stringify(t.error || t))
    assert.ok(Array.isArray(t.data.memories), 'turn 返回应含 memories')

    // 4) 事实写入/读取回环（含安全闸）
    const s1 = await runCli(config, ['fact', 'set', '喜欢的水果', '草莓'], { python: picked, cwd })
    assert.ok(s1.ok, 'fact set 应成功: ' + s1.error)
    const g = await runCli(config, ['fact', 'set', 'x', '他喜欢什么颜色'], { python: picked, cwd })
    assert.ok(!g.ok, '疑问句事实应被安全闸拒绝')
    const fl = await runCli(config, ['fact', 'list'], { python: picked, cwd })
    assert.ok(fl.ok && JSON.stringify(fl.data).includes('草莓'), 'fact list 应包含刚写入的值')

    // 5) 渲染
    const ctx = renderContext({
      memories: [{ content: '他下周去上海出差' }],
      injections: [], output_params: { tone: '平静', verbosity: '中', directness: '低', detail_level: '中', qualifier: '' },
      seed_bias: { name: '大肥鱼', values: ['真诚', '好奇'], voice: {} },
      active_goals: [{ content: '想知道他为什么叹气' }],
      pending_intents: [{ content: '我最近一直在想他叹气的原因' }],
      latest_reflection: { content: '今天有点在意他说的话' },
    })
    assert.ok(ctx.includes('大肥鱼的记忆'), '渲染应含记忆头')
    assert.ok(ctx.includes('你是大肥鱼'), '渲染应含人格')
    assert.ok(ctx.includes('我最近一直在想'), '渲染应含意图引导')

    // 6) 文本提取
    const user = extractUserText([
      { content: [{ type: 'text', text: '第一句' }, { type: 'image', source: {} }] },
      { content: [{ type: 'text', text: '第二句' }] },
    ])
    assert.equal(user, '第一句\n第二句', 'extractUserText 只取文本块')
    const a1 = extractAssistantText({ message: { content: [{ type: 'text', text: '回复甲' }] } })
    const a2 = extractAssistantText({ content: [{ type: 'text', text: '回复乙' }] })
    assert.equal(a1, '回复甲', 'extractAssistantText 兼容 data.message 形态')
    assert.equal(a2, '回复乙', 'extractAssistantText 兼容 data 直接形态')

    // 7) 端点环境变量
    const env = llmEnv({ llmBackend: 'openai', llmBaseUrl: 'https://x/v1', llmApiKey: 'sk-t' })
    assert.equal(env.MEMAGENT_LLM_BACKEND, 'openai')
    assert.equal(Object.keys(llmEnv({})).length, 0, '未配置时不应注入环境变量')

    console.log('runner 单测全部通过 ✓')
  } finally {
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
}

main().catch((e) => { console.error('测试失败:', e); process.exit(1) })
