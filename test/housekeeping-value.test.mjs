/**
 * 0.1.4 优化测试：housekeeping 保洁 + value_base 预筛/懒回填 + 抑制边枚举去平方。
 * 运行：node test/housekeeping-value.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const fixture = path.join(here, 'hk_value_fixture.py')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

const r = spawnSync(python, [fixture], { cwd: root, encoding: 'utf8' })
assert.equal(r.status, 0, `夹具失败: ${r.stderr}`)
const out = JSON.parse(r.stdout.trim())

// ---- A. housekeeping ----
assert.equal(out.hk.htl_deleted, 2800, 'hook 1 的 3000 条旧日志应删到只剩最近 200')
assert.equal(out.after.htl_hook1, 200, 'hook 1 保留 per_hook=200 条')
assert.equal(out.after.htl_hook2, 5, 'hook 2 不足 200 条旧日志，全部保留（每钩子保底）')
assert.equal(out.after.htl_hook3, 300, '新日志（未超保留天数）全部保留')
assert.equal(out.hk.affect_deleted, 2000, 'affect_state 2500 → 500')
assert.equal(out.after.affect, 500)
assert.equal(out.hk.turns_deleted, 3, '只删已消费且超过 30 天的旧对话')
assert.equal(out.after.turns, 3, '保留 2 条未消费旧对话 + 1 条今日对话')
assert.equal(out.after.unconsumed, 2, '未消费对话永不删')
assert.equal(out.hk.vacuumed, true, '删除量 ≥1000 应触发 incremental_vacuum')
assert.equal(out.auto_vacuum, 2, '新库应为 auto_vacuum=INCREMENTAL')
assert.equal(out.daily_has_housekeeping, true, 'run_daily summary 应含 housekeeping 且无 error：' + String(out.daily_step))
console.log('✓ housekeeping：触发日志/情绪历史/已消费对话清理 + 增量回收 + daily 接线')

// ---- B. value_base ----
assert.equal(out.vb_pending_after, '0', 'recall 应触发 value_base 懒回填并清标记')
assert.equal(out.vb_all_positive, out.active_total, '回填后所有 active 节点应有正的 value_base')
assert.ok(out.target_rank > 200, `低价值节点应排在 value_base 200 名之后，实际 ${out.target_rank}`)
assert.deepEqual(out.recalled_ids, out.expected_top8,
  '无词面命中时 recall 的顺序 = value_base 降序 top-8（预筛不改变结果）')
assert.equal(out.lexical_hit_beyond_top200, true,
  '词面命中但 value_base 排名 200 之后的节点仍必须被召回（词面通道不受预筛影响）')
console.log('✓ value_base：懒回填 / 候选取 top-K / 结果与全量排序一致 / 词面命中不被截断')

// ---- C. 抑制边 ----
assert.equal(out.suppress.created, 1225, '50 个完全相同节点应建 C(50,2)=1225 条抑制边')
assert.equal(out.suppress.created2, 0, '再次调用不应重复建边（幂等）')
assert.equal(out.suppress.total, 1225)
console.log('✓ 抑制边：共享 token 枚举建边 1225 条且幂等')
console.log('housekeeping-value.test.mjs 全部通过')
