/**
 * fish_admin 工具离线测试：用最小 fake ctx 驱动 index.js，
 * 覆盖 6 个 op、import 双闸、路径限定与备份行为。使用隔离 DSH_HOME + 临时库。
 * 运行：node test/admin-tool.test.mjs（在本仓库根目录运行）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { apply } from '../index.js'
import { runCli } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-admin-'))
const dbPath = path.join(here, '_test_admin.db')

function py(args) {
  const r = spawnSync(python, args, { cwd: root, encoding: 'utf8' })
  assert.equal(r.status, 0, `python ${args.join(' ')} 失败: ${r.stderr}`)
  return r.stdout.trim()
}

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  process.env.DSH_HOME = tmpHome
  const backupsDir = path.join(tmpHome, 'dafeiyu', 'backups')
  const cleanups = []
  try {
    const ids = JSON.parse(py([path.join(here, 'seed_admin_fixture.py'), dbPath]))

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
      turnEnabled: false,
      writeEnabled: false,
      proactiveEnabled: false,
      timeoutMs: 30000,
      toolEnabled: true,
    }
    await apply(fakeCtx, config)
    const admin = tools.find((t) => t.name === 'fish_admin')
    assert.ok(admin, '应注册 fish_admin 工具')
    const cfg = { pythonPath: python, cwd: root, dbPath }
    const recallHas = async (text) => {
      const r = await runCli(cfg, ['recall', text], { python, cwd: root })
      assert.ok(r.ok, 'recall 应成功: ' + JSON.stringify(r.error))
      return JSON.stringify(r.data).includes(text)
    }

    // 1) nodes：全量 + 类型过滤
    const nodes = await admin.execute({ op: 'nodes' })
    assert.equal(nodes.ok, true, 'nodes 应成功: ' + nodes.text)
    assert.ok(nodes.text.includes('草莓蛋糕'), 'nodes 应含叶子节点内容')
    const leaves = await admin.execute({ op: 'nodes', type: 'leaf' })
    assert.ok(leaves.ok && leaves.text.includes('草莓蛋糕'), 'type=leaf 过滤应生效')
    assert.ok(!leaves.text.includes('自传体根'), 'type=leaf 不应含根节点')

    // 2) replay：节点时间线
    const replay = await admin.execute({ op: 'replay', id: ids.leaf1 })
    assert.equal(replay.ok, true, 'replay 应成功: ' + replay.text)

    // 3) forget / unforget（软删可逆）
    const forget = await admin.execute({ op: 'forget', id: ids.leaf1 })
    assert.equal(forget.ok, true, 'forget 应成功: ' + forget.text)
    assert.ok(JSON.parse(forget.text).forgotten.includes(ids.leaf1), '应返回被遗忘 id')
    assert.ok(!(await recallHas('草莓蛋糕')), '遗忘后 recall 不应再返回该节点')
    const unforget = await admin.execute({ op: 'unforget', id: ids.leaf1 })
    assert.equal(unforget.ok, true, 'unforget 应成功: ' + unforget.text)
    assert.ok(await recallHas('草莓蛋糕'), '恢复后 recall 应重新返回该节点')

    // 4) 保护等级铁壁：根节点不可遗忘
    const rootForget = await admin.execute({ op: 'forget', id: ids.root })
    assert.equal(rootForget.ok, false, '根节点 forget 应被拒绝')
    assert.ok(rootForget.text.includes('不可定向遗忘'), '拒绝信息应说明保护等级')

    // 5) id 缺失的清晰报错
    const noId = await admin.execute({ op: 'forget' })
    assert.equal(noId.ok, false, '缺 id 应被拒绝')
    assert.ok(noId.text.includes('整数 id'), '应提示需要整数 id')

    // 6) export：落盘 backups、只回路径+条数
    const exp = await admin.execute({ op: 'export' })
    assert.equal(exp.ok, true, 'export 应成功: ' + exp.text)
    const expInfo = JSON.parse(exp.text)
    assert.ok(expInfo.file.includes('snapshot-export-'), '文件名应带 snapshot-export- 前缀')
    assert.ok(fs.existsSync(expInfo.file), '导出文件应存在: ' + expInfo.file)
    assert.equal(expInfo.summary.nodes, 3, '导出应含 3 个节点')

    // 7) import 路径限定：备份目录外 / 不存在
    const outside = await admin.execute({ op: 'import', path: 'C:\\Windows\\win.ini' })
    assert.equal(outside.ok, false, '目录外路径应被拒绝')
    assert.ok(outside.text.includes('备份目录'), '拒绝信息应说明目录限定: ' + outside.text)
    const missing = await admin.execute({ op: 'import', path: 'no-such-snapshot.json' })
    assert.equal(missing.ok, false, '不存在的文件应被拒绝')
    assert.ok(missing.text.includes('不存在'), '拒绝信息应说明文件不存在')

    // 8) import merge：先遗忘再 merge 回滚（导入副本重新可见，且走的是 node_index 重建后的检索）
    await admin.execute({ op: 'forget', id: ids.leaf1 })
    const merged = await admin.execute({ op: 'import', path: expInfo.file, mode: 'merge' })
    assert.equal(merged.ok, true, 'merge 应成功: ' + merged.text)
    assert.equal(JSON.parse(merged.text).nodes, 3, 'merge 应导入 3 个节点')
    assert.ok(await recallHas('草莓蛋糕'), 'merge 导入的节点应立即可被检索（索引已重建）')

    // 9) import replace 双闸：无 confirm 拒绝；有 confirm 先备份再执行
    const noConfirm = await admin.execute({
      op: 'import', path: expInfo.file, mode: 'replace',
    })
    assert.equal(noConfirm.ok, false, 'replace 不带 confirm 应被拒绝')
    assert.ok(noConfirm.text.includes('confirm'), '拒绝信息应提到 confirm')
    const replaced = await admin.execute({
      op: 'import', path: expInfo.file, mode: 'replace', confirm: true,
    })
    assert.equal(replaced.ok, true, 'replace 应成功: ' + replaced.text)
    const repInfo = JSON.parse(replaced.text)
    assert.ok(repInfo.pre_backup.includes('snapshot-pre-import-'), 'replace 前应自动备份')
    assert.ok(fs.existsSync(repInfo.pre_backup), 'replace 前备份文件应存在: ' + repInfo.pre_backup)
    assert.equal(repInfo.stats.nodes, 3, 'replace 后节点数应为快照的 3 个')
    const after = JSON.parse((await admin.execute({ op: 'nodes' })).text)
    assert.equal(after.length, 3, 'replace 后库中节点应恰好 3 个')
    assert.ok(await recallHas('草莓蛋糕'), 'replace 后节点应可被检索')

    console.log('fish_admin 工具测试全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
    try { fs.rmSync(tmpHome, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

main().catch((e) => { console.error('fish_admin 测试失败:', e); process.exit(1) })
