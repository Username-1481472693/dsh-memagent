/**
 * import 安全闸测试（0.1.4）：
 *  replace 无 --yes（非交互）→ 拒绝且库不变；--dry-run → 零写入；--yes → 先生成
 *  snapshot-pre-import-*.json 再替换；备份失败 → fail-closed 中止不清表；merge 不受影响。
 * 运行：node test/import-guard.test.mjs（在仓库根目录）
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
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dafeiyu-import-guard-'))

function pyRun(lines) {
  const r = spawnSync(python, ['-c', lines], { cwd: root, encoding: 'utf8' })
  assert.equal(r.status, 0, `python 失败: ${r.stderr}`)
  return r.stdout.trim()
}

async function nodeCount(dbp) {
  const cfg = { pythonPath: python, cwd: root, dbPath: dbp }
  const st = await runCli(cfg, ['status'], { python, cwd: root })
  assert.equal(st.ok, true, 'status 应成功: ' + JSON.stringify(st.error))
  return st.data.counts.nodes
}

async function main() {
  const srcDb = path.join(tmpRoot, 'src.db')
  const snap = path.join(tmpRoot, 'snap.json')
  pyRun([
    'import sys, json; sys.path.insert(0, r"' + root + '")',
    'from memagent import db, memory, system',
    'db.init_db(r"' + srcDb + '")',
    'memory.set_root(db_path=r"' + srcDb + '")',
    'memory.add_node("leaf", "安全闸测试节点", protect_level=3, importance=0.7, db_path=r"' + srcDb + '")',
    'system.export_snapshot(out=r"' + snap + '", db_path=r"' + srcDb + '")',
  ].join('\n'))
  assert.ok(fs.existsSync(snap), '夹具快照应写出')
  const srcCount = await nodeCount(srcDb)
  assert.ok(srcCount >= 2, '源库应有根 + 叶子')

  const dstDb = path.join(tmpRoot, 'dst.db')
  const cfg = { pythonPath: python, cwd: root, dbPath: dstDb }
  pyRun([
    'import sys; sys.path.insert(0, r"' + root + '")',
    'from memagent import db; db.init_db(r"' + dstDb + '")',
  ].join('\n'))
  assert.equal(await nodeCount(dstDb), 0, '目标库初始应为空')

  // 1) replace 不带 --yes（stdin 非 TTY）→ 拒绝，库不变
  const denied = await runCli(cfg, ['import', snap, '--mode', 'replace'], { python, cwd: root })
  assert.equal(denied.ok, false, '非交互 replace 无 --yes 必须被拒')
  assert.match(String(denied.error || JSON.stringify(denied.data)), /--yes|YES/, '错误信息应提示 --yes')
  assert.equal(await nodeCount(dstDb), 0, '被拒后目标库应保持为空')
  assert.ok(!fs.existsSync(path.join(tmpRoot, 'backups')), '被拒时不应产生备份')

  // 2) --dry-run：只读，回报将导入/将清空
  const dry = await runCli(cfg, ['import', snap, '--mode', 'replace', '--dry-run'], { python, cwd: root })
  assert.equal(dry.ok, true, 'dry-run 应成功: ' + JSON.stringify(dry.error))
  assert.equal(dry.data.dry_run, true)
  assert.ok(Array.isArray(dry.data.would_clear) && dry.data.would_clear.includes('nodes'), 'dry-run 应列出将清空的表')
  assert.ok(dry.data.would_import.nodes >= 2, 'dry-run 应回报将导入的节点数')
  assert.equal(await nodeCount(dstDb), 0, 'dry-run 不得写入')

  // 3) replace + --yes：先自动备份当前库，再替换
  const ok = await runCli(cfg, ['import', snap, '--mode', 'replace', '--yes'], { python, cwd: root })
  assert.equal(ok.ok, true, 'replace --yes 应成功: ' + JSON.stringify(ok.error))
  const backup = ok.data.pre_import_backup
  assert.ok(backup && fs.existsSync(backup), '应生成 pre-import 备份: ' + String(backup))
  assert.ok(fs.statSync(backup).size > 0, '备份文件不应为空')
  assert.match(path.basename(backup), /^snapshot-pre-import-.*\.json$/u, '备份文件名应带时间戳')
  assert.equal(await nodeCount(dstDb), srcCount, '替换后节点数应等于快照')

  // 4) 备份失败 → fail-closed：用一个名为 backups 的文件挡住备份目录
  const tmp2 = path.join(tmpRoot, 'blocked')
  fs.mkdirSync(tmp2, { recursive: true })
  fs.writeFileSync(path.join(tmp2, 'backups'), 'x')
  const blkDb = path.join(tmp2, 'dst.db')
  pyRun([
    'import sys; sys.path.insert(0, r"' + root + '")',
    'from memagent import db; db.init_db(r"' + blkDb + '")',
  ].join('\n'))
  const blkCfg = { pythonPath: python, cwd: root, dbPath: blkDb }
  const blk = await runCli(blkCfg, ['import', snap, '--mode', 'replace', '--yes'], { python, cwd: root })
  assert.equal(blk.ok, false, '备份失败时 replace 必须中止')
  assert.match(String(blk.error || JSON.stringify(blk.data)), /pre-import 备份失败/, '错误信息应说明备份失败')

  // 5) merge 不需要闸
  const mrgDb = path.join(tmpRoot, 'merge.db')
  pyRun([
    'import sys; sys.path.insert(0, r"' + root + '")',
    'from memagent import db; db.init_db(r"' + mrgDb + '")',
  ].join('\n'))
  const mrg = await runCli({ pythonPath: python, cwd: root, dbPath: mrgDb }, ['import', snap, '--mode', 'merge'], { python, cwd: root })
  assert.equal(mrg.ok, true, 'merge 应无需 --yes: ' + JSON.stringify(mrg.error))
  assert.equal(mrg.data.pre_import_backup, null, 'merge 不应生成 pre-import 备份')
  assert.equal(await nodeCount(mrgDb), srcCount, 'merge 后节点数应等于快照')

  fs.rmSync(tmpRoot, { recursive: true, force: true })
  console.log('import 安全闸测试全部通过 ✓')
}

main().catch((e) => { console.error('import 安全闸测试失败:', e); try { fs.rmSync(tmpRoot, { recursive: true, force: true }) } catch {} process.exit(1) })
