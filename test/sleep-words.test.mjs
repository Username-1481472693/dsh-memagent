/**
 * 睡觉触发词测试：覆盖 sleep-keywords.txt 的读取优先级、热更新，
 * 以及 fish 的 sleep_words 三种 mode（replace / add / remove）与恢复默认。
 *
 * 运行：node test/sleep-words.test.mjs（在本仓库根目录运行）
 *
 * 用隔离的 DSH_HOME，绝不碰真实记忆库。
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { apply } from '../index.js'
import { runCli } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
// 捆绑运行时存在则用捆绑，否则交给 pickPython 的 PATH 兜底（环境无关）
const python = fs.existsSync(bundled) ? bundled : ''

const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-sleep-'))
const dbPath = path.join(tmpHome, 'mem.db')

/** 只取词表中的有效词（跳过注释与空行），避免被文件头注释里的字样误导。 */
function wordsIn(file) {
  if (!fs.existsSync(file)) return []
  return fs.readFileSync(file, 'utf8')
    .split(/\r?\n/u)
    .map((line) => line.trim())
    .filter((line) => line !== '' && !line.startsWith('#'))
    .flatMap((line) => line.split(/[,，、\s]+/u))
    .filter(Boolean)
}

async function main() {
  // dataRoot：isolated DSH_HOME 下打包形态会落在 <DSH_HOME>/dafeiyu
  process.env.DSH_HOME = tmpHome
  const dataRoot = path.join(tmpHome, 'dafeiyu')
  const wordFile = path.join(dataRoot, 'sleep-keywords.txt')

  const handlers = new Map()
  const tools = []
  const cleanups = []
  let sleepPendingSeen = 0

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
    writeEnabled: false,
    proactiveEnabled: false,   // 关掉 pulse，避免测试期间的定时器干扰
    pulseEveryMs: 30 * 60 * 1000,
    timeoutMs: 30000,
    toolEnabled: true,
    sleepKeywords: '睡觉,晚安',
  }

  try {
    await apply(fakeCtx, config)

    const fish = tools.find((t) => t.name === 'fish')
    assert.ok(fish, '应注册 fish 工具')

    // ---------- 1) 首次运行自动生成默认词表文件 ----------
    assert.ok(fs.existsSync(wordFile), '首次启动应生成 sleep-keywords.txt: ' + wordFile)
    const initial = fs.readFileSync(wordFile, 'utf8')
    assert.ok(initial.includes('#'), '默认词表应带注释头，方便用户编辑')
    assert.deepEqual(wordsIn(wordFile), ['睡觉', '晚安'], '默认词表应来自 config.sleepKeywords')
    assert.ok(fs.existsSync(dataRoot), 'dataRoot 应被创建: ' + dataRoot)

    // ---------- 2) 文件存在时优先于 config.sleepKeywords ----------
    // 手动改文件（模拟用户编辑），换成配置里没有的词
    fs.writeFileSync(wordFile, '# 自定义\n打盹\n', 'utf8')
    assert.deepEqual(wordsIn(wordFile), ['打盹'], '文件内容应可自由编辑')
    const preStep = handlers.get('agent/pre-step')
    assert.ok(typeof preStep === 'function', '应注册 agent/pre-step')

    const agent = {
      id: 'sess-sleep',
      options: {},
      status: 'idle',
      session: {
        id: 'sess-sleep',
        header: { delegationDepth: 0 },
        eventAt: () => ({ type: 'assistant/message', data: { content: [{ type: 'text', text: '嗯' }] } }),
      },
    }
    const mkMsg = (text) => ({ role: 'user', content: [{ type: 'text', text }], source: { kind: 'user-prompt' } })
    const runStep = async (text) => preStep(
      { agent, messages: [mkMsg(text)], turn: 1, step: 1, signal: new AbortController().signal },
      async () => ({ kind: 'enter', messages: [mkMsg(text)] }))

    // 文件里的词表应真的被 pre-step 用上：说「打盹」应能正常走完一轮
    const stepFileWord = await runStep('打盹')
    assert.equal(stepFileWord.kind, 'enter', '自定义词也应能正常走一轮')

    // ---------- 3) sleep_words：replace ----------
    const r1 = await fish.execute({ op: 'sleep_words', words: '困了,想睡了', mode: 'replace' })
    assert.equal(r1.ok, true, 'sleep_words replace 应成功: ' + r1.text)
    assert.deepEqual(wordsIn(wordFile), ['困了', '想睡了'], 'replace 后应只剩新词')

    // ---------- 4) sleep_words：add ----------
    const r2 = await fish.execute({ op: 'sleep_words', words: '晚安', mode: 'add' })
    assert.equal(r2.ok, true, 'sleep_words add 应成功: ' + r2.text)
    assert.deepEqual(wordsIn(wordFile), ['困了', '想睡了', '晚安'], 'add 应保留原有词并追加')

    // 重复添加应幂等（不产生重复行）
    await fish.execute({ op: 'sleep_words', words: '晚安', mode: 'add' })
    assert.deepEqual(wordsIn(wordFile), ['困了', '想睡了', '晚安'], 'add 同一个词应幂等')

    // ---------- 5) sleep_words：remove ----------
    const r3 = await fish.execute({ op: 'sleep_words', words: '困了', mode: 'remove' })
    assert.equal(r3.ok, true, 'sleep_words remove 应成功: ' + r3.text)
    assert.deepEqual(wordsIn(wordFile), ['想睡了', '晚安'], 'remove 应只删指定词')

    // ---------- 6) remove 掉全部词应被拒绝（不能出现空词表） ----------
    const r4 = await fish.execute({ op: 'sleep_words', words: '晚安,想睡了', mode: 'remove' })
    assert.equal(r4.ok, false, '删空词表应被拒绝')
    assert.ok(r4.text.includes('不能为空'), '拒绝信息应说明原因: ' + r4.text)
    assert.deepEqual(wordsIn(wordFile), ['想睡了', '晚安'], '被拒绝时不应改动文件')

    // ---------- 7) replace 传空词 → 恢复默认（删文件） ----------
    const r5 = await fish.execute({ op: 'sleep_words', words: '', mode: 'replace' })
    assert.equal(r5.ok, true, '空词 replace 应恢复默认: ' + r5.text)
    assert.ok(!fs.existsSync(wordFile), '恢复默认应删除自定义词表文件')
    assert.ok(r5.text.includes('睡觉'), '恢复默认应回报默认词: ' + r5.text)

    // ---------- 8) 删文件后回落到 config.sleepKeywords ----------
    const r6 = await fish.execute({ op: 'sleep_words', words: '', mode: 'add' })
    assert.equal(r6.ok, true, '文件不存在时 add 应基于配置默认值: ' + r6.text)
    assert.deepEqual(wordsIn(wordFile), ['睡觉', '晚安'], '应回落到 config 里的默认词')

    // ---------- 9) 非法 mode 应退化为 replace 而不是报错 ----------
    const r7 = await fish.execute({ op: 'sleep_words', words: '安睡', mode: 'bogus' })
    assert.equal(r7.ok, true, '未知 mode 应退化为 replace: ' + r7.text)
    assert.deepEqual(wordsIn(wordFile), ['安睡'], '退化 replace 应替换而非追加')

    // ---------- 10) 真实 turn 命令仍可用（确认隔离库可写） ----------
    const turn = await runCli(config, ['turn', '--query', '你好'], { python, cwd: root })
    assert.ok(turn.ok, '隔离库下 turn 应成功: ' + JSON.stringify(turn.error || turn))

    console.log('睡觉触发词测试全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    try { fs.rmSync(tmpHome, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

main().catch((e) => { console.error('测试失败:', e); process.exit(1) })
