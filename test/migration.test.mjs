/**
 * schema 迁移测试：v9 形状库 → init 迁移到当前版本（tf 占位 + pending 标记；0.1.4 起
 * 还带 v11 的向量元数据列 / value_base / htl 时间索引 / auto_vacuum）→ recall 触发词频
 * 回填（真实 tf + 清标记），全程数据不丢。
 * 运行：node test/migration.test.mjs（在本仓库根目录运行）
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
const dbPath = path.join(here, '_test_migration.db')
const fixture = path.join(here, 'migration-fixture.py')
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

const meta = () => JSON.parse(py([fixture, 'meta', dbPath]))
/** 内联 SQL 探针：PRAGMA / 小查询 → JSON 行数组。 */
const sql = (statement) => JSON.parse(py(['-c',
  'import sqlite3,json,sys;c=sqlite3.connect(sys.argv[1]);print(json.dumps(c.execute(sys.argv[2]).fetchall()))',
  dbPath, statement]))
const SCHEMA_NOW = '11'

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  const cfg = { pythonPath: python, cwd: root, dbPath }
  try {
    // 1) 造 v9 形状库（node_index 无 tf 列，meta 标 9）
    py([fixture, 'degrade', dbPath])
    assert.equal(meta().schema_version, '9', '夹具应处于 v9')

    // 2) init → 迁移：tf 列占位 + 待回填标记
    //    （0.1.2 起 connect 会在写锁事务里自动迁移，不再等显式 init）
    const init = await runCli(cfg, ['init'], { python, cwd: root })
    assert.ok(init.ok, 'init 应成功: ' + JSON.stringify(init.error))
    let m = meta()
    assert.equal(m.schema_version, SCHEMA_NOW, `迁移后 schema_version 应为 ${SCHEMA_NOW}`)
    assert.equal(m.index_tf_pending, '1', '迁移后应标记词频待回填')
    // 0.1.4（v11）：加列迁移与索引、auto_vacuum 全部到位，且数据不丢
    const nodeCols = sql('PRAGMA table_info(nodes)').map((r) => r[1])
    for (const name of ['embedding_model', 'embedding_dim', 'value_base']) {
      assert.ok(nodeCols.includes(name), `nodes 应有新列 ${name}`)
    }
    assert.ok(sql('PRAGMA index_list(hook_trigger_log)').some((r) => r[1] === 'idx_htl_created'),
      'hook_trigger_log 应有 created_at 索引')
    assert.equal(sql('PRAGMA auto_vacuum')[0][0], 2, 'v11 迁移后 auto_vacuum 应为 INCREMENTAL(2)')
    assert.ok(sql('SELECT COUNT(*) FROM nodes')[0][0] > 0, '迁移不应丢节点')

    // 3) recall 触发回填并清标记，节点内容不丢
    const r1 = await runCli(cfg, ['recall', '实验'], { python, cwd: root })
    assert.ok(r1.ok, '回填后的 recall 应成功: ' + JSON.stringify(r1.error))
    assert.ok(JSON.stringify(r1.data).includes('关于记忆的实验节点'),
      '迁移后节点内容应仍可被检索')
    m = meta()
    assert.equal(m.index_tf_pending, '0', '回填后应清标记')

    // 3.5) 未显式 init、直接 recall 的 v9 库也会自动迁移并完成词频回填
    py([fixture, 'degrade', dbPath])
    const r2 = await runCli(cfg, ['recall', '实验'], { python, cwd: root })
    assert.ok(r2.ok, 'v9 库直接 recall 应自动迁移并成功: ' + JSON.stringify(r2.error))
    m = meta()
    assert.equal(m.schema_version, SCHEMA_NOW, `直接 recall 后 schema_version 应为 ${SCHEMA_NOW}`)
    assert.equal(m.index_tf_pending, '0', '自动迁移后应在同一次 recall 内完成回填')

    // 5) 索引行都带真实 tf（≥1）
    const dump = JSON.parse(py([fixture, 'indexdump', dbPath]))
    assert.ok(dump.length > 0, '索引不应为空')
    for (const row of dump) {
      assert.ok(typeof row.tf === 'number' && row.tf >= 1,
        '每行应有真实 tf: ' + JSON.stringify(row))
    }
    // 词频细节："记忆"出现在两条节点里，各 1 次 → 相关行的 tf=1
    const ji = dump.filter((r) => r.token === '记忆')
    assert.ok(ji.length >= 1 && ji.every((r) => r.tf === 1), 'tf 应为真实词频')

    console.log('schema 迁移测试全部通过 ✓')
  } finally {
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
}

main().catch((e) => { console.error('迁移测试失败:', e); process.exit(1) })
