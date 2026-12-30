/**
 * import 层级测试（0.1.4）：顶层相对 import 必须构成 DAG，且分层约束成立
 * （consts/db/llm 零依赖；system/memory/embed/consolidate 不得顶层反向 import）。
 * 运行：node test/import_graph.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const fixture = path.join(here, 'import_graph_fixture.py')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

const r = spawnSync(python, [fixture], { cwd: root, encoding: 'utf8' })
assert.equal(r.status, 0, `import 层级检查失败:\n${r.stdout}\n${r.stderr}`)
const out = JSON.parse(r.stdout.trim())
assert.equal(out.ok, true, `import 层级违规: ${JSON.stringify(out.errors)}`)

// 关键约束再断言一遍（防 fixture 退化）
assert.deepEqual(out.graph.consts, [], 'consts.py 必须零依赖')
assert.deepEqual(out.graph.db, [], 'db.py 必须零包内依赖')
assert.deepEqual(out.graph.llm, [], 'llm.py 必须零包内依赖')
assert.deepEqual(out.graph.system, ['consts', 'db', 'llm'], 'system 顶层只允许 consts/db/llm')
assert.deepEqual(out.graph.memory, ['consts', 'db'], 'memory 顶层只允许 consts/db')
assert.deepEqual(out.graph.affect, ['consts', 'db', 'llm'], 'affect 顶层不再依赖 system')
assert.ok(!out.graph.affect.includes('system'), 'affect 不得顶层 import system')
console.log('import 层级测试全部通过 ✓')
console.log('graph:', JSON.stringify(out.graph))
