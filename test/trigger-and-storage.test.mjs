/**
 * 0.1.3 回归测试：触发器时间口径 / 定时补跑 / 空闲开关 / 外部 dbPath 归档 /
 * 保存位置校验 / outbox 失败回滚 / 死状态清理。
 *
 * 运行：node test/trigger-and-storage.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import {
  localStamp, localDate, parseLocalStamp, pickDueTask, idleDue,
  validateSaveLocations, normalizeRuntimeSettings, apply,
} from '../index.js'
import { archiveFolder } from '../archive.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

const T = (y, mo, d, h, mi, s = 0) => new Date(y, mo - 1, d, h, mi, s, 0).getTime()

function testLocalStamp() {
  // 本地裸时间：与 Python datetime.now().isoformat() 同口径，绝不带 Z/偏移
  const d = new Date(2026, 11, 21, 0, 15, 30)
  const s = localStamp(d)
  assert.equal(s, '2026-12-21T00:15:30', '本地时间戳应为 YYYY-MM-DDTHH:MM:SS')
  assert.equal(localDate(d), '2026-12-21', '本地日期切片应与时间戳前 10 位一致')
  assert.ok(!s.includes('Z') && !s.includes('+'), '不得带 UTC 标记/偏移')
  // 解析回来是同一天
  assert.equal(parseLocalStamp(s), d.getTime(), '本地裸时间解析回同一时刻')
  assert.equal(parseLocalStamp(''), null)
  assert.equal(parseLocalStamp(null), null)
  assert.equal(parseLocalStamp('junk'), null)
  // 旧版 UTC 值（带 Z）仍能解析（重启兜底兼容），但不再是写入格式
  assert.equal(parseLocalStamp('2026-12-20T16:15:00.000Z'), Date.parse('2026-12-20T16:15:00.000Z'))
}

function testPickDueTask() {
  const tasks = [{ time: '00:15', enabled: true }]
  // 凌晨 00:16（UTC 还是前一天）：最近一次应触发 = 今天 00:15
  let due = pickDueTask(tasks, T(2026, 12, 21, 0, 16), null, true)
  assert.ok(due, '00:16 应命中 00:15')
  assert.equal(due.dueAt, T(2026, 12, 21, 0, 15))
  // 刚跑完（lastDaily=00:15:30）→ 同一时刻不再命中（不会每 30 秒重跑）
  assert.equal(pickDueTask(tasks, T(2026, 12, 21, 0, 16), T(2026, 12, 21, 0, 15, 30), true), null,
    '00:15 已整理过，00:16 不应再触发')
  assert.equal(pickDueTask(tasks, T(2026, 12, 21, 7, 59), T(2026, 12, 21, 0, 15, 30), true), null,
    '到 UTC 翻日之前都不应重复触发')
  // 第二天：昨天的 00:15 已整理过，今天 00:15 还没到 → 不命中
  assert.equal(pickDueTask(tasks, T(2026, 12, 22, 0, 5), T(2026, 12, 21, 0, 15, 30), true), null,
    '今天 00:15 还没到，不应提前触发')
  // 第二天 00:16 → 今天 00:15 到点且之后未整理 → 命中
  due = pickDueTask(tasks, T(2026, 12, 22, 0, 16), T(2026, 12, 21, 0, 15, 30), true)
  assert.ok(due && due.dueAt === T(2026, 12, 22, 0, 15))

  // 跨天补跑：23:30 的任务，昨天没跑、今天 09:00 才开机 → 最近一次应触发 = 昨天 23:30
  const late = [{ time: '23:30', enabled: true }]
  due = pickDueTask(late, T(2026, 12, 21, 9, 0), T(2026, 12, 19, 23, 30, 5), true)
  assert.ok(due, '跨天错过应补跑')
  assert.equal(due.dueAt, T(2026, 12, 20, 23, 30), '补跑的是昨天 23:30 那一轮')
  // 昨天 23:30 已跑过 → 今天 09:00 不再补跑
  assert.equal(pickDueTask(late, T(2026, 12, 21, 9, 0), T(2026, 12, 20, 23, 30, 5), true), null,
    '昨天已整理过，今天 09:00 不补跑')
  // 首次安装（无任何整理记录）：今天的还没到，不能把昨天当错过立刻跑
  assert.equal(pickDueTask(late, T(2026, 12, 21, 9, 0), null, true), null,
    '首次安装不应把昨天当成错过而立刻补跑')
  // 首次安装且今天的已过点 → 到点触发
  due = pickDueTask(late, T(2026, 12, 21, 23, 31), null, true)
  assert.ok(due && due.dueAt === T(2026, 12, 21, 23, 30))

  // catchUp=false：错过就不补，只在容差窗口内触发
  assert.equal(pickDueTask(late, T(2026, 12, 21, 9, 0), T(2026, 12, 19, 23, 30, 5), false), null,
    'catchUp=false 时错过不补跑')
  due = pickDueTask(late, T(2026, 12, 21, 23, 32), T(2026, 12, 19, 23, 30, 5), false)
  assert.ok(due, 'catchUp=false 时到点后 5 分钟内仍触发')
  assert.equal(pickDueTask(late, T(2026, 12, 21, 23, 40), T(2026, 12, 19, 23, 30, 5), false), null,
    'catchUp=false 时超过容差窗口不触发')

  // 多任务：命中最近一次应触发的那个；禁用任务跳过；非法时间跳过
  const many = [
    { time: '23:30', enabled: true },
    { time: '00:15', enabled: true },
    { time: '09:00', enabled: false },
    { time: '99:99', enabled: true },
  ]
  due = pickDueTask(many, T(2026, 12, 21, 0, 16), T(2026, 12, 20, 23, 30, 5), true)
  assert.ok(due && due.task.time === '00:15', '00:15 比昨天 23:30 更近，应命中 00:15')
  due = pickDueTask(many, T(2026, 12, 21, 1, 0), T(2026, 12, 21, 0, 15, 30), true)
  assert.equal(due, null, '两个任务都已整理过 → 不触发')
  assert.equal(pickDueTask([], T(2026, 12, 21, 9, 0), null, true), null, '空任务列表不触发')
  assert.equal(pickDueTask([{ time: '09:00', enabled: false }], T(2026, 12, 21, 9, 5), null, true), null,
    '禁用任务不触发')
}

function testIdleDue() {
  const now = T(2026, 12, 21, 12, 0)
  const idle = { enabled: true, minutes: 240, onlyPending: true, maxOncePerDay: true }
  assert.equal(idleDue(idle, now, now - 3 * 3600000, false), false, '未达阈值不触发')
  assert.equal(idleDue(idle, now, now - 4 * 3600000, false), true, '达到阈值触发')
  assert.equal(idleDue(idle, now, now - 4 * 3600000, true), false, 'maxOncePerDay=true 时今天已整理过不再触发')
  const free = { ...idle, maxOncePerDay: false }
  assert.equal(idleDue(free, now, now - 4 * 3600000, true), true,
    'maxOncePerDay=false 时即使今天整理过，空闲达标仍触发')
  assert.equal(idleDue({ ...idle, enabled: false }, now, now - 4 * 3600000, false), false, '通道关闭不触发')
}

function testStorageValidation() {
  assert.equal(validateSaveLocations([]).ok, false, '空数组拒绝')
  assert.equal(validateSaveLocations([{ path: '  ', enabled: true }]).ok, false, '空 path 拒绝')
  assert.equal(validateSaveLocations([{ path: 'D:\\a', enabled: false }]).ok, false, '全部禁用拒绝')
  const ok = validateSaveLocations([{ path: ' D:\\a ', enabled: true }, { path: 'E:\\b', enabled: false }])
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.locs, [{ path: 'D:\\a', enabled: true }, { path: 'E:\\b', enabled: false }])
  // 归一化兜底：全禁用 → 第一个强制启用（读侧自愈）
  const n = normalizeRuntimeSettings({
    saveLocations: [{ path: 'D:\\a', enabled: false }, { path: 'E:\\b', enabled: false }],
  }, 'C:\\fallback', 40)
  assert.equal(n.saveLocations[0].enabled, true, '全禁用时第一个位置被强制启用')
  assert.equal(n.saveLocations[1].enabled, false)
}

async function testArchiveExternalDb() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'arch-ext-'))
  const source = path.join(tmp, 'data')
  const dbDir = path.join(tmp, 'elsewhere')
  const out = path.join(tmp, 'out')
  fs.mkdirSync(source, { recursive: true })
  fs.mkdirSync(path.join(dbDir, 'backups'), { recursive: true })
  fs.mkdirSync(path.join(source, 'backups'), { recursive: true })
  fs.writeFileSync(path.join(dbDir, 'mem.db'), 'DBDATA')
  fs.writeFileSync(path.join(dbDir, 'mem.db-wal'), 'WAL')
  fs.writeFileSync(path.join(dbDir, 'backups', 'snapshot-2026-12-20.json'), '{"ext":1}')
  fs.writeFileSync(path.join(source, 'backups', 'snapshot-2026-12-20.json'), '{"src":1}')
  try {
    // 1) 旧 bug：外部库必失败 → 现在应成功
    const r = await archiveFolder(source, out, {
      dbFile: path.join(dbDir, 'mem.db'),
      extraSnapshotDirs: [path.join(dbDir, 'backups')],
    })
    assert.equal(r.files.length, 1, '应生成 1 个归档')
    assert.ok(fs.existsSync(r.files[0].file), '归档文件应存在')
    // 2) 归档内应含外部库与两个位置的快照（同名快照以数据目录的为准）
    const listing = spawnSync('tar', ['-tf', r.files[0].file], { encoding: 'utf8' })
    assert.equal(listing.status, 0, 'tar -tf 应成功: ' + listing.stderr)
    const names = listing.stdout.split(/\r?\n/u).filter(Boolean).map((l) => l.replaceAll('\\', '/'))
    assert.ok(names.some((n) => n.endsWith('/mem.db')), '归档应含 mem.db: ' + names.join(', '))
    assert.ok(names.some((n) => n.endsWith('/mem.db-wal')), '归档应含 mem.db-wal')
    assert.ok(names.some((n) => n.endsWith('/backups/snapshot-2026-12-20.json')), '归档应含快照')
    // 解出 mem.db 校验内容来自外部库而不是数据目录
    const extract = path.join(tmp, 'x')
    fs.mkdirSync(extract)
    spawnSync('tar', ['-xf', r.files[0].file, '-C', extract], { encoding: 'utf8' })
    const dbFound = []
    const walk = (d) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) { const p = path.join(d, e.name); if (e.isDirectory()) walk(p); else if (e.name === 'mem.db') dbFound.push(p) } }
    walk(extract)
    assert.equal(dbFound.length, 1, '归档内应恰好一个 mem.db')
    assert.equal(fs.readFileSync(dbFound[0], 'utf8'), 'DBDATA', 'mem.db 内容应来自外部库')
    // 3) 全部保存位置为空 → 明确报错（不再误导为「不能是数据目录本身」）
    await assert.rejects(() => archiveFolder(source, [], { dbFile: path.join(dbDir, 'mem.db') }), /没有启用的保存位置/)
    // 4) 多目标：每个位置各一份
    const out2 = path.join(tmp, 'out2')
    const r2 = await archiveFolder(source, [out, out2], { dbFile: path.join(dbDir, 'mem.db') })
    assert.equal(r2.files.length, 2, '两个保存位置应各生成一份')
    assert.ok(r2.files.every((f) => fs.existsSync(f.file)))
  } finally {
    try { fs.rmSync(tmp, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

function testOutboxRetry() {
  const dbPath = path.join(os.tmpdir(), `dafeiyu-outbox-${process.pid}-${Date.now()}.db`)
  try {
    // 用 Python 写一条 pending 开场白
    const seed = spawnSync(python, ['-c', [
      'import sys, json; sys.path.insert(0, r"' + root + '")',
      'from memagent import db, system',
      'db.init_db(r"' + dbPath + '")',
      'conn = db.connect(r"' + dbPath + '")',
      'conn.execute("INSERT INTO proactive_outbox(content, status, created_at) VALUES (?,?,?)", ("在吗", "pending", "2026-12-20T10:00:00"))',
      'conn.commit(); conn.close()',
      'print(json.dumps(system.fetch_outbox(db_path=r"' + dbPath + '")))',
    ].join('\n')], { encoding: 'utf8', cwd: root })
    assert.equal(seed.status, 0, 'seed 失败: ' + seed.stderr)
    const fetched = JSON.parse(seed.stdout.trim())
    assert.equal(fetched.status, 'sent')
    // fetch 后：pending 为空
    const empty = spawnSync(python, ['-m', 'memagent', '--db', dbPath, 'outbox', 'fetch'], { encoding: 'utf8', cwd: root })
    assert.equal(JSON.parse(empty.stdout.trim()).status, 'empty', 'fetch 后不应再有 pending')
    // retry → 放回 pending，下次 fetch 能再次取到
    const retry = spawnSync(python, ['-m', 'memagent', '--db', dbPath, 'outbox', 'retry', String(fetched.id)], { encoding: 'utf8', cwd: root })
    assert.equal(retry.status, 0, 'retry 失败: ' + retry.stderr)
    assert.equal(JSON.parse(retry.stdout.trim()).requeued, 1, '应放回 1 条')
    const again = spawnSync(python, ['-m', 'memagent', '--db', dbPath, 'outbox', 'fetch'], { encoding: 'utf8', cwd: root })
    const refetched = JSON.parse(again.stdout.trim())
    assert.equal(refetched.status, 'sent', 'retry 后应能再次取到')
    assert.equal(refetched.content, '在吗')
    // 不存在的 id：retry 不改任何行
    const retry2 = spawnSync(python, ['-m', 'memagent', '--db', dbPath, 'outbox', 'retry', '999999'], { encoding: 'utf8', cwd: root })
    assert.equal(JSON.parse(retry2.stdout.trim()).requeued, 0, '不存在的 id retry 应无变化')
  } finally {
    for (const suffix of ['', '-wal', '-shm']) { try { fs.rmSync(dbPath + suffix, { force: true }) } catch { /* ignore */ } }
  }
}

async function testOutboxRequeueOnFollowupError() {
  // 用 fake ctx 驱动 apply：followup 抛错 → outbox 放回 pending
  const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-requeue-'))
  const dbPath = path.join(tmpHome, 'dafeiyu', 'mem.db')
  fs.mkdirSync(path.dirname(dbPath), { recursive: true })
  const cleanups = []
  try {
    const seed = spawnSync(python, ['-c', [
      'import sys; sys.path.insert(0, r"' + root + '")',
      'from memagent import db',
      'db.init_db(r"' + dbPath + '")',
      'conn = db.connect(r"' + dbPath + '")',
      'conn.execute("INSERT INTO proactive_outbox(content, status, created_at) VALUES (?,?,?)", ("测试开场白", "pending", "2026-12-20T10:00:00"))',
      'conn.commit(); conn.close()',
    ].join('\n')], { encoding: 'utf8', cwd: root })
    assert.equal(seed.status, 0, 'seed 失败: ' + seed.stderr)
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
      pythonPath: python, cwd: root, dbPath,
      turnEnabled: false, writeEnabled: false,
      proactiveEnabled: true, pulseEveryMs: 30 * 60 * 1000,
      timeoutMs: 30000, toolEnabled: true,
    }
    process.env.DSH_HOME = tmpHome
    await apply(fakeCtx, config)
    // 等首次 pulseTick（8 秒）触发：followup 抛错 → 应回滚为 pending
    const deadline = Date.now() + 15000
    let requeued = false
    while (Date.now() < deadline) {
      const r = spawnSync(python, ['-c', [
        'import sqlite3,sys',
        'c=sqlite3.connect(r"' + dbPath + '")',
        'print(c.execute("select status from proactive_outbox order by id limit 1").fetchone()[0])',
      ].join('\n')], { encoding: 'utf8' })
      if (r.stdout.trim() === 'pending') { requeued = true; break }
      await new Promise((res) => setTimeout(res, 300))
    }
    assert.ok(requeued, 'followup 抛错后开场白应被放回 pending（而不是永久丢失）')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    try { fs.rmSync(tmpHome, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

async function main() {
  testLocalStamp()
  testPickDueTask()
  testIdleDue()
  testStorageValidation()
  await testArchiveExternalDb()
  testOutboxRetry()
  await testOutboxRequeueOnFollowupError()
  console.log('触发器/存储/outbox 回归测试全部通过 ✓')
}

main().catch((e) => { console.error('回归测试失败:', e); process.exit(1) })
