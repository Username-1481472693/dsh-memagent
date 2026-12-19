/**
 * 混合检索测试：BM25 词面排名 / sim=0 价值兜底 / turns 固定名额 / 参数化。
 * 运行：node test/recall.test.mjs（在本仓库根目录运行）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { runCli } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const dbPath = path.join(here, '_test_recall.db')
const fixture = path.join(here, 'recall-fixture.py')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

function py(args) {
  const r = spawnSync(python, args, { cwd: root, encoding: 'utf8' })
  assert.equal(r.status, 0, `python ${args.join(' ')} 失败: ${r.stderr}`)
  return r.stdout.trim()
}

const recallPy = (q, breadth) => JSON.parse(
  py([fixture, 'query', dbPath, q, breadth ?? '-']))

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  const cfg = { pythonPath: python, cwd: root, dbPath }
  try {
    py([fixture, 'seed', dbPath])

    // 1) 词面通道：查询"苹果" → 两个苹果节点都被召回，tf 高的排前面
    const items = recallPy('苹果')
    const appleHi = items.findIndex((i) => i.content.includes('很好吃'))
    const appleLo = items.findIndex((i) => i.content.includes('苹果一次'))
    assert.ok(appleHi !== -1 && appleLo !== -1, '两个苹果节点都应被召回')
    assert.ok(appleHi < appleLo, 'tf=2 的节点应排在 tf=1 之前（BM25 词频生效）')

    // 2) turns 固定名额（默认 2）：5 条当日回合，恰好占 2 席且在头部
    const turns = items.filter((i) => i.source === 'turn')
    assert.equal(turns.length, 2, `turns 默认应恰占 2 席，实际 ${turns.length}`)
    assert.equal(items[0].source, 'turn', '席位应放在头部（刚说过的话保底可见）')
    assert.ok(items.length <= 8, `总条数不应超上限，实际 ${items.length}`)

    // 3) sim=0 价值兜底：无词面重叠的节点也能进结果
    const zero = items.filter((i) => i.source === 'node' && !i.content.includes('苹果'))
    assert.ok(zero.length > 0, 'sim=0 的节点应通过价值通道兜底召回')

    // 4) breadth 名额：low=1 / high=3
    const low = recallPy('苹果', 'low')
    assert.equal(low.filter((i) => i.source === 'turn').length, 1, 'low 应恰 1 席 turns')
    const high = recallPy('苹果', 'high')
    assert.equal(high.filter((i) => i.source === 'turn').length, 3, 'high 应恰 3 席 turns')

    // 5) 参数化：turns 名额调 0 → 无 turns；总上限调 4 → 最多 4 条
    py([fixture, 'setparam', dbPath, 'recall_turn_slots',
        '{"low":0,"med":0,"high":0,"default":0}'])
    const noTurns = recallPy('苹果')
    assert.equal(noTurns.filter((i) => i.source === 'turn').length, 0, '名额 0 应完全关闭 turns')
    py([fixture, 'setparam', dbPath, 'recall_limit_max', '4'])
    const capped = recallPy('苹果')
    assert.ok(capped.length <= 4, `总上限 4，实际 ${capped.length}`)
    // 恢复默认，避免影响其它用例
    py([fixture, 'setparam', dbPath, 'recall_turn_slots',
        '{"low":1,"med":2,"high":3,"default":2}'])
    py([fixture, 'setparam', dbPath, 'recall_limit_max', '8'])

    // 6) CLI 通路回归
    const cli = await runCli(cfg, ['recall', '苹果'], { python, cwd: root })
    assert.ok(cli.ok && Array.isArray(cli.data), 'CLI recall 应返回数组')

    console.log('混合检索测试全部通过 ✓')
  } finally {
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
}

main().catch((e) => { console.error('检索测试失败:', e); process.exit(1) })
