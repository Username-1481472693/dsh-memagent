/**
 * fish_admin 工具离线测试（0.1.2 收敛版）：用最小 fake ctx 驱动 index.js，
 * 覆盖 nodes / replay / export / storage / storage_update（保留份数下限 10、
 * 保存位置主+副本），并验证已移除的破坏性 op 不存在。
 * 另覆盖 fish 的 params_set 白名单 + 开关 + 锁拒绝、以及 storage_update 校验。
 * 使用隔离 DSH_HOME + 临时库。运行：node test/admin-tool.test.mjs（仓库根目录）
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
const settingsDir = path.join(tmpHome, 'dafeiyu')
const settingsFile = path.join(settingsDir, 'settings.json')

function py(args) {
  const r = spawnSync(python, args, { cwd: root, encoding: 'utf8' })
  assert.equal(r.status, 0, `python ${args.join(' ')} 失败: ${r.stderr}`)
  return r.stdout.trim()
}

function readSettings() {
  try { return JSON.parse(fs.readFileSync(settingsFile, 'utf8')) } catch { return {} }
}
function writeSettings(value) {
  fs.mkdirSync(settingsDir, { recursive: true })
  fs.writeFileSync(settingsFile, JSON.stringify(value, null, 2), 'utf8')
}

async function main() {
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  fs.rmSync(settingsFile, { force: true })
  process.env.DSH_HOME = tmpHome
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
    const fish = tools.find((t) => t.name === 'fish')
    assert.ok(admin, '应注册 fish_admin 工具')
    assert.ok(fish, '应注册 fish 工具')

    // 0) 破坏性 op 已从枚举移除
    const adminOps = admin.parameters.properties.op.enum
    assert.ok(!adminOps.includes('forget'), 'forget 应从枚举移除')
    assert.ok(!adminOps.includes('unforget'), 'unforget 应从枚举移除')
    assert.ok(!adminOps.includes('import'), 'import 应从枚举移除')
    assert.ok(adminOps.includes('storage') && adminOps.includes('storage_update'), '应有 storage/storage_update')
    const removed = await admin.execute({ op: 'import', path: 'x', mode: 'merge', confirm: true })
    assert.equal(removed.ok, false, '已移除的 import op 应被拒绝')

    // 1) nodes：全量 + 类型过滤
    const nodes = await admin.execute({ op: 'nodes' })
    assert.equal(nodes.ok, true, 'nodes 应成功: ' + nodes.text)
    assert.ok(nodes.text.includes('草莓蛋糕'), 'nodes 应含叶子节点内容')
    const leaves = await admin.execute({ op: 'nodes', type: 'leaf' })
    assert.ok(leaves.ok && leaves.text.includes('草莓蛋糕'), 'type=leaf 过滤应生效')

    // 2) replay：节点时间线
    const replay = await admin.execute({ op: 'replay', id: ids.leaf1 })
    assert.equal(replay.ok, true, 'replay 应成功: ' + replay.text)
    const replayNoId = await admin.execute({ op: 'replay' })
    assert.equal(replayNoId.ok, false, 'replay 缺 id 应被拒绝')
    assert.ok(replayNoId.text.includes('整数 id'), '应提示需要整数 id')

    // 3) export：落盘主保存位置、只回路径+条数
    const exp = await admin.execute({ op: 'export' })
    assert.equal(exp.ok, true, 'export 应成功: ' + exp.text)
    const expInfo = JSON.parse(exp.text)
    assert.ok(expInfo.file.includes('snapshot-export-'), '文件名应带 snapshot-export- 前缀')
    assert.ok(fs.existsSync(expInfo.file), '导出文件应存在: ' + expInfo.file)
    assert.equal(expInfo.summary.nodes, 3, '导出应含 3 个节点')

    // 4) storage：读取保存位置与保留份数
    const st0 = await admin.execute({ op: 'storage' })
    assert.equal(st0.ok, true, 'storage 应成功')
    const st0Info = JSON.parse(st0.text)
    assert.equal(st0Info.archiveKeep, 40, '默认保留份数应为 40')
    assert.equal(st0Info.saveLocations.length, 1, '默认应只有主位置')

    // 5) storage_update：保留份数下限 10、位置主+副本
    const keepLow = await admin.execute({ op: 'storage_update', value: JSON.stringify({ keep: 5 }) })
    assert.equal(keepLow.ok, false, 'keep=5 应被拒绝（最低 10）')
    assert.ok(keepLow.text.includes('10'), '拒绝信息应说明下限 10')
    const copyDir = path.join(tmpHome, 'dafeiyu-copy')
    const upd = await admin.execute({
      op: 'storage_update',
      value: JSON.stringify({
        keep: 12,
        locations: [
          { path: path.join(tmpHome, 'dafeiyu', 'backups'), enabled: true },
          { path: copyDir, enabled: true },
        ],
      }),
    })
    assert.equal(upd.ok, true, 'storage_update 应成功: ' + upd.text)
    const updInfo = JSON.parse(upd.text)
    assert.equal(updInfo.archiveKeep, 12, '保留份数应更新为 12')
    assert.equal(updInfo.saveLocations.length, 2, '应有两个保存位置')
    const noEnabled = await admin.execute({
      op: 'storage_update',
      value: JSON.stringify({ locations: [{ path: copyDir, enabled: false }] }),
    })
    assert.equal(noEnabled.ok, false, '全部禁用应被拒绝')

    // 6) fish params_set：白名单 / 开关 / 锁 / reason 四道门
    const notWhitelisted = await fish.execute({ op: 'params_set', key: 'seed', value: '{}', reason: 't' })
    assert.equal(notWhitelisted.ok, false, 'seed（人格）不在白名单，应拒绝')
    assert.ok(notWhitelisted.text.includes('白名单'), '应说明不在白名单')
    const switchOff = await fish.execute({ op: 'params_set', key: 'rrf_k', value: '80', reason: 't' })
    assert.equal(switchOff.ok, false, 'AI 开关默认关，应拒绝')
    assert.ok(switchOff.text.includes('开关'), '应说明开关未打开')
    const noReason = await fish.execute({ op: 'params_set', key: 'rrf_k', value: '80' })
    assert.equal(noReason.ok, false, '缺 reason 应拒绝')
    // 打开 rrf_k 的 AI 开关 → 成功且 source=ai 留痕
    writeSettings({ aiAdjust: { rrf_k: true } })
    const okSet = await fish.execute({ op: 'params_set', key: 'rrf_k', value: '80', reason: '测试调大' })
    assert.equal(okSet.ok, true, '开关打开后应成功: ' + okSet.text)
    assert.equal(JSON.parse(okSet.text).source, 'ai', '应写入 source=ai')
    const hist = JSON.parse(py(['-m', 'memagent', '--db', dbPath, 'params', 'history', 'rrf_k', '--limit', '5']))
    assert.equal(hist[0].source, 'ai', 'param_history 应留痕 source=ai')
    assert.equal(hist[0].reason, '测试调大', 'reason 应写入留痕')
    // 锁定 rrf_k → 开关开着也拒绝
    writeSettings({ aiAdjust: { rrf_k: true }, locks: { rrf_k: true } })
    const locked = await fish.execute({ op: 'params_set', key: 'rrf_k', value: '70', reason: 't' })
    assert.equal(locked.ok, false, '锁定后应拒绝')
    assert.ok(locked.text.includes('锁定'), '应说明被锁定')
    // 子值锁：recall_turn_slots.low 锁定 → 改 low 被拒
    writeSettings({ aiAdjust: { recall_turn_slots: true }, locks: { 'recall_turn_slots.low': true } })
    const slotLocked = await fish.execute({
      op: 'params_set', key: 'recall_turn_slots',
      value: JSON.stringify({ low: 5, default: 2 }), reason: 't',
    })
    assert.equal(slotLocked.ok, false, '子值锁定应拒绝')
    assert.ok(slotLocked.text.includes('recall_turn_slots.low'), '应指明被锁的子值')

    // 7) fish schedule get / set：开关 + 至少一个开启
    const schGet = await fish.execute({ op: 'schedule', action: 'get' })
    assert.equal(schGet.ok, true, 'schedule get 应成功')
    assert.equal(JSON.parse(schGet.text).triggers.idle.minutes, 240, '空闲阈值默认 240')
    const schSetDenied = await fish.execute({
      op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { enabled: false } }),
    })
    assert.equal(schSetDenied.ok, false, '定时整理的 AI 开关默认关，应拒绝')
    writeSettings({ aiAdjust: { schedule: true } })
    const allOff = await fish.execute({
      op: 'schedule', action: 'set',
      value: JSON.stringify({ keyword: { enabled: false }, idle: { enabled: false }, scheduled: { enabled: false } }),
    })
    assert.equal(allOff.ok, false, '三个触发器全关应拒绝')
    const taskLocked = await (async () => {
      writeSettings({ aiAdjust: { schedule: true }, locks: { 'schedule.0': true } })
      return fish.execute({
        op: 'schedule', action: 'set',
        value: JSON.stringify({ scheduled: { tasks: [{ time: '09:00', enabled: true }] } }),
      })
    })()
    assert.equal(taskLocked.ok, false, '定时任务被锁应拒绝')
    writeSettings({ aiAdjust: { schedule: true } }) // 解锁（整份覆盖，清掉 locks）
    const schOk = await fish.execute({
      op: 'schedule', action: 'set',
      value: JSON.stringify({ scheduled: { tasks: [{ time: '23:30', enabled: true }, { time: '00:15', enabled: true }] } }),
    })
    assert.equal(schOk.ok, true, '解锁后修改应成功: ' + schOk.text)
    assert.equal(JSON.parse(schOk.text).triggers.scheduled.tasks.length, 2, '应有两个定时任务')

    // 8) 运行时设置归一化直接验证（导入的具名导出）
    const { normalizeRuntimeSettings, normalizeScheduleTasks } = await import('../index.js')
    const n1 = normalizeRuntimeSettings({}, path.join(tmpHome, 'dafeiyu', 'backups'), 40)
    assert.equal(n1.archiveKeep, 40, '默认保留份数 40')
    assert.equal(n1.triggers.idle.minutes, 240, '默认空闲阈值 240')
    assert.equal(n1.triggers.scheduled.tasks[0].time, '23:30', '默认定时 23:30')
    assert.equal(n1.notices.chat && n1.notices.badge && n1.notices.desktop, true, '小提示默认全开')
    const n2 = normalizeRuntimeSettings({ archiveKeep: 5 }, 'x', 40)
    assert.equal(n2.archiveKeep, 40, 'keep=5 回落默认（下限 10）')
    assert.equal(normalizeScheduleTasks([{ time: '99:99' }, { time: '09:30', enabled: false }])[0].time, '09:30', '非法时间丢弃')
    assert.equal(normalizeScheduleTasks([])[0].time, '23:30', '空列表回落默认')

    console.log('fish_admin 工具测试全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
    try { fs.rmSync(tmpHome, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

main().catch((e) => { console.error('fish_admin 测试失败:', e); process.exit(1) })
