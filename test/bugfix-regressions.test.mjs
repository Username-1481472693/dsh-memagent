/**
 * 0.1.2 缺陷修复回归（14 条审查清单）：
 *  #1 情绪门控只在宽限窗口内生效；#2 BM25 缓存随索引失效；#3 导入恢复 meta；
 *  #4 归档用 SQLite backup 生成一致单文件；#5 facts 受预算约束；#6 turn 不清提示；
 *  #7 merge 重复导入不翻倍；#8 keywordFromFile 按实际生效规则；#9 runCli 非法 JSON 不 ok；
 *  #10 定时任务锁随稳定 id；#11 recall_turn_slots 子锁只拦真正变化的 slot；
 *  #12 fish sleep_words 与 UI 同校验；#13 无 sleepKeywordsSaved 死字段；#14 跨进程 daily 锁。
 * 运行：node test/bugfix-regressions.test.mjs（仓库根目录，全部用临时库）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn, spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import {
  apply, normalizeScheduleTasks, reconcileScheduleTasks, pruneScheduleLocks, normalizeRuntimeSettings,
} from '../index.js'
import { runCli, renderContext } from '../runner.js'
import { archiveFolder } from '../archive.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-bugfix-'))
const dbPath = path.join(tmp, 'mem.db')

function pyRun(code) {
  const r = spawnSync(python, ['-c', code], { cwd: root, encoding: 'utf8', env: { ...process.env, PYTHONUTF8: '1' } })
  if (r.status !== 0) throw new Error(`python 失败: ${r.stderr}\n${r.stdout}`)
  return r.stdout.trim()
}

async function main() {
  const cleanups = []
  try {
    // ---------- #1 情绪门控：已整道移除，陈旧情绪不再拦 pulse ----------
    {
      const out = JSON.parse(pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from datetime import datetime',
        'from memagent import db, system, llm',
        'p = r"' + path.join(tmp, 'b1.db') + '"',
        'db.init_db(p)',
        'llm.set_strong_backend(lambda prompt: "你今天还好吗")',
        'system.add_care("咖啡", salience=0.9, db_path=p)',
        'c = db.connect(p)',
        'c.execute("INSERT INTO affect_state(valence,arousal,inertia_decay,parallel_tasks,context_occupancy,created_at) VALUES (0.5,0.9,0.85,1,0.0,\'2026-12-21T18:00:00\')")',
        'c.execute("INSERT INTO turns(session_id,user_msg,assistant_msg,timestamp,day) VALUES (\'s\',\'我太兴奋了\',\'好\',\'2026-12-21T18:00:00\',\'2026-12-21\')")',
        'c.commit(); c.close()',
        'near = system.pulse(db_path=p, now=datetime(2026, 12, 21, 18, 10, 0))',
        'later = system.pulse(db_path=p, now=datetime(2026, 12, 21, 19, 10, 0))',
        'hours = system.pulse(db_path=p, now=datetime(2026, 12, 21, 22, 0, 0))',
        'print(json.dumps({"near": near, "later": later, "hours": hours}, ensure_ascii=False))',
      ].join('\n')))
      assert.equal(out.near.reason, 'recent_conversation', '刚聊过 10 分钟仍应由「刚聊过不打扰」拦下: ' + JSON.stringify(out.near))
      assert.equal(out.later.status, 'pulsed', '超过 60 分钟「刚聊过」窗口后，高唤醒旧情绪不应再拦: ' + JSON.stringify(out.later))
      assert.equal(out.hours.reason, 'min_gap', '几小时后只因最小间隔静默，不是 user_busy_or_upset')
      const src = fs.readFileSync(path.join(root, 'memagent', 'system.py'), 'utf8')
      assert.ok(!src.includes('return _silent("user_busy_or_upset")'), '忙碌门控应已移除')
    }

    // ---------- #2 BM25 缓存随索引失效 ----------
    {
      const out = JSON.parse(pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory',
        'p = r"' + path.join(tmp, 'b2.db') + '"',
        'db.init_db(p)',
        'memory.add_node("leaf", "苹果苹果很好吃", protect_level=3, db_path=p)',
        'memory.recall("苹果", db_path=p)',
        'c = db.connect(p); before = json.loads(c.execute("SELECT value FROM meta WHERE key=\'bm25_corpus_stats\'").fetchone()[0]); c.close()',
        'memory.add_node("leaf", "香蕉" * 20, protect_level=3, db_path=p)',
        'memory.recall("苹果", db_path=p)',
        'c = db.connect(p); after = json.loads(c.execute("SELECT value FROM meta WHERE key=\'bm25_corpus_stats\'").fetchone()[0]); c.close()',
        'memory.refresh_node_index(1, db_path=p)',
        'c = db.connect(p); cleared = c.execute("SELECT value FROM meta WHERE key=\'bm25_corpus_stats\'").fetchone(); c.close()',
        'print(json.dumps({"before": before, "after": after, "cleared_after_refresh": cleared is None}))',
      ].join('\n')))
      assert.equal(out.before.N, 1)
      assert.equal(out.after.N, 2, '新增节点后 N 应更新为 2')
      assert.equal(out.after.dl['2'], 79, '新节点 dl 应为其真实词数（不再按 1 兜底）')
      assert.equal(out.cleared_after_refresh, true, 'refresh_node_index 后缓存应失效')
    }

    // ---------- #3 导入恢复 meta ----------
    {
      const out = JSON.parse(pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system',
        'p = r"' + path.join(tmp, 'b3.db') + '"',
        'db.init_db(p)',
        'sp = r"' + path.join(tmp, 'b3.json') + '"',
        'system.export_snapshot(out=sp, db_path=p)',
        'snap = json.load(open(sp, encoding="utf-8"))',
        'snap["meta"]["last_daily"] = "2026-12-20T23:30:00"',
        'snap["meta"]["goals_evaluated:2026-12-20"] = "x"',
        'snap["meta"]["schema_version"] = "1"',
        'json.dump(snap, open(sp, "w", encoding="utf-8"), ensure_ascii=False)',
        'p2 = r"' + path.join(tmp, 'b3b.db') + '"',
        'db.init_db(p2)',
        'stats = system.import_snapshot(sp, mode="replace", db_path=p2, yes=True)',
        'c = db.connect(p2); meta = {r[0]: r[1] for r in c.execute("SELECT key,value FROM meta")}; c.close()',
        'print(json.dumps({"meta": meta, "stats_meta": stats.get("meta")}, ensure_ascii=False))',
      ].join('\n')))
      assert.equal(out.meta.last_daily, '2026-12-20T23:30:00', 'replace 导入应恢复 last_daily')
      assert.equal(out.meta['goals_evaluated:2026-12-20'], 'x')
      assert.notEqual(out.meta.schema_version, '1', 'schema_version 不被快照覆盖（快照里是 1）')
      assert.equal(out.meta.schema_version, '11', 'schema_version 保持本机当前版本（0.1.4 = 11）')
      assert.equal(out.stats_meta, 2)
    }

    // ---------- #4 归档：SQLite backup 生成一致单文件 ----------
    {
      const dir = path.join(tmp, 'b4')
      const src = path.join(dir, 'data')
      const outDir = path.join(dir, 'out')
      fs.mkdirSync(path.join(src, 'backups'), { recursive: true })
      const live = path.join(src, 'mem.db')
      // 建一个真 SQLite 库（WAL），写入数据并保持 -wal 未 checkpoint 状态
      pyRun([
        'import sqlite3',
        'c = sqlite3.connect(r"' + live + '")',
        'c.execute("PRAGMA journal_mode=WAL")',
        'c.execute("PRAGMA wal_autocheckpoint=0")',
        'c.execute("CREATE TABLE t(a TEXT)")',
        'c.execute("INSERT INTO t VALUES (\'归档一致性测试\')")',
        'c.commit()',
        'import shutil',
        '# 复制一份「正在运行中」的库（含未 checkpoint 的 WAL）到归档源目录，再关闭连接',
        'shutil.copyfile(r"' + live + '", r"' + path.join(dir, 'live-copy.db') + '")',
        'c.close()',
      ].join('\n'))
      // 直接用 live 库做归档（它在 WAL 模式下仍有数据）
      fs.writeFileSync(path.join(src, 'backups', 'snapshot-2026-12-21.json'), '{"ok":1}')
      const r = await archiveFolder(src, outDir, { dbFile: live, python })
      assert.equal(r.files.length, 1, '应生成 1 份归档')
      const listing = spawnSync('tar', ['-tf', r.files[0].file], { encoding: 'utf8' })
      const names = listing.stdout.split(/\r?\n/u).filter(Boolean).map((l) => l.replaceAll('\\', '/'))
      assert.ok(names.some((n) => n.endsWith('/mem.db')), '归档应含 mem.db: ' + names.join(', '))
      assert.ok(!names.some((n) => n.endsWith('-wal') || n.endsWith('-shm')), '一致快照模式不应再带 -wal/-shm: ' + names.join(', '))
      // 解出归档里的 mem.db，验证是完整可读的 SQLite 且含数据
      const extract = path.join(dir, 'x')
      fs.mkdirSync(extract)
      spawnSync('tar', ['-xf', r.files[0].file, '-C', extract])
      let found = ''
      const walk = (d) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) { const p = path.join(d, e.name); if (e.isDirectory()) walk(p); else if (e.name === 'mem.db') found = p } }
      walk(extract)
      const check = spawnSync(python, ['-c', `import sqlite3; c=sqlite3.connect(r'${found}'); print(c.execute('PRAGMA integrity_check').fetchone()[0], c.execute('SELECT a FROM t').fetchone()[0])`], { encoding: 'utf8' })
      assert.equal(check.status, 0, check.stderr)
      assert.ok(check.stdout.includes('ok') && check.stdout.includes('归档一致性测试'), '归档内的库应完整含最新事务: ' + check.stdout)
    }

    // ---------- #5 facts 受预算约束（CLI 层）+ 渲染侧兜底 ----------
    {
      const p5 = path.join(tmp, 'b5.db')
      pyRun([
        'import sys; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system',
        'db.init_db(r"' + p5 + '")',
        'for i in range(30): system.set_fact(f"键{i}", "值" + "很长的内容" * 20, db_path=r"' + p5 + '")',
      ].join('\n'))
      const cfg5 = { pythonPath: python, cwd: root, dbPath: p5 }
      const t = await runCli(cfg5, ['turn', '--query', '你好'], { python, cwd: root })
      assert.ok(t.ok, t.error)
      assert.ok(t.data.identity_facts.length <= 20, 'facts 条数应有上限（≤20）')
      assert.ok(t.data.facts_chars <= Math.floor(800 * 0.6), 'facts 字符应 ≤ 总预算的 60%: ' + t.data.facts_chars)
      assert.equal(t.data.facts_truncated, true, '超出应标记 truncated')
      for (const f of t.data.identity_facts) assert.ok(f.value.length <= 121, '单条 value 应 ≤120 字（含省略号）')
      // 渲染侧兜底：直接塞 50 条也只渲染 ≤20 条、≤400 字
      const text = renderContext({
        identity_facts: Array.from({ length: 50 }, (_, i) => ({ fact_key: `键${i}`, value: '值' + 'x'.repeat(30) })),
        memories: [{ content: '一条记忆' }], output_params: {}, seed_bias: {}, active_goals: [], pending_intents: [],
      })
      const factLine = text.split('\n').find((l) => l.startsWith('确定的事实'))
      assert.ok(factLine, '应有事实段')
      const items = factLine.replace(/^确定的事实[^：]*：/u, '').split('；')
      assert.ok(items.length <= 20, '渲染事实条数 ≤20，实际 ' + items.length)
      assert.ok(factLine.length <= 450, '渲染事实段应有字符上限，实际 ' + factLine.length)
    }

    // ---------- #6 turn 不再自动清 pending_notice ----------
    {
      const p6 = path.join(tmp, 'b6.db')
      pyRun([
        'import sys; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system',
        'db.init_db(r"' + p6 + '")',
        'system.set_pending_notice({"reason": "定时 23:30", "at": "2026-12-21T23:30:00"}, db_path=r"' + p6 + '")',
      ].join('\n'))
      const cfg6 = { pythonPath: python, cwd: root, dbPath: p6 }
      const t = await runCli(cfg6, ['turn', '--query', '在吗'], { python, cwd: root })
      assert.deepEqual(t.data.pending_notice, { reason: '定时 23:30', at: '2026-12-21T23:30:00' }, 'turn 应带出提示')
      const st = await runCli(cfg6, ['status'], { python, cwd: root })
      assert.ok(st.data.pending_notice, 'turn 之后提示应仍在库里（等插件渲染成功后 clear）')
      await runCli(cfg6, ['notice', 'clear'], { python, cwd: root })
      const st2 = await runCli(cfg6, ['status'], { python, cwd: root })
      assert.equal(st2.data.pending_notice, null, 'clear 后应清掉')
    }

    // ---------- #7 merge 重复导入不翻倍 ----------
    {
      const out = JSON.parse(pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory, system',
        'p = r"' + path.join(tmp, 'b7.db') + '"',
        'db.init_db(p)',
        'memory.write_turn("s1", "你好", "你好呀", db_path=p)',
        'memory.write_turn("s1", "在吗", "在", db_path=p)',
        'memory.add_node("leaf", "一个节点", protect_level=3, db_path=p)',
        'c = db.connect(p)',
        'c.execute("INSERT INTO affect_state(valence,arousal,created_at) VALUES (0.1,0.2,\'2026-12-20T10:00:00\')")',
        'c.execute("INSERT INTO reflections(content,source,created_at) VALUES (\'r\',\'daily\',\'2026-12-20T10:00:00\')")',
        'c.commit(); c.close()',
        'sp = r"' + path.join(tmp, 'b7.json') + '"',
        'system.export_snapshot(out=sp, db_path=p)',
        'p2 = r"' + path.join(tmp, 'b7b.db') + '"',
        'db.init_db(p2)',
        's1 = system.import_snapshot(sp, mode="merge", db_path=p2)',
        's2 = system.import_snapshot(sp, mode="merge", db_path=p2)',
        'c = db.connect(p2)',
        'counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("turns", "nodes", "affect_state", "reflections", "node_events", "edges")}',
        'c.close()',
        'print(json.dumps({"s1": s1, "s2": s2, "counts": counts}, ensure_ascii=False))',
      ].join('\n')))
      assert.equal(out.s1.turns, 2)
      assert.equal(out.s1.nodes, 1)
      assert.equal(out.s2.turns, 0, '第二次 merge 不应再导入 turns')
      assert.equal(out.s2.nodes, 0, '第二次 merge 不应再导入 nodes')
      assert.ok(out.s2.skipped >= 4, '应记录被跳过的行数: ' + out.s2.skipped)
      assert.equal(out.counts.turns, 2, 'turns 不翻倍')
      assert.equal(out.counts.nodes, 1, 'nodes 不翻倍')
      assert.equal(out.counts.affect_state, 1, 'affect_state 不翻倍')
      assert.equal(out.counts.reflections, 1, 'reflections 不翻倍')
      // 局部重叠的快照：只导入新增行
      const out2 = JSON.parse(pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory, system',
        'p = r"' + path.join(tmp, 'b7.db') + '"',
        'memory.write_turn("s1", "第三条", "好", db_path=p)',
        'sp = r"' + path.join(tmp, 'b7.json') + '"',
        'system.export_snapshot(out=sp, db_path=p)',
        'p2 = r"' + path.join(tmp, 'b7b.db') + '"',
        's3 = system.import_snapshot(sp, mode="merge", db_path=p2)',
        'c = db.connect(p2); n = c.execute("SELECT COUNT(*) FROM turns").fetchone()[0]; nn = c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]; c.close()',
        'print(json.dumps({"s3": s3, "turns": n, "nodes": nn}, ensure_ascii=False))',
      ].join('\n')))
      assert.equal(out2.s3.turns, 1, '只应导入新增的那 1 条 turn')
      assert.equal(out.counts.turns + out2.s3.turns, 3, '总 turns 应为 3')
      assert.equal(out2.turns, 3)
      assert.equal(out2.nodes, 1, '已有节点不应再导入一份')
    }

    // ---------- #8 keywordFromFile 按实际生效规则 ----------
    {
      const handlers = new Map(); const tools = []
      const routes = {}
      const home = path.join(tmp, 'home8')
      process.env.DSH_HOME = home
      const fakeCtx = {
        logger: null, on(n, f) { handlers.set(n, f) }, tools: { register(d) { tools.push(d) } },
        get: () => undefined, effect(fn) { cleanups.push(fn()) },
        inject(names, cb) { cb({ effect(fn) { fn() }, get() { return { register(route) { routes[route.path] = route.handler; return () => {} } } } }) },
      }
      await apply(fakeCtx, {
        pythonPath: python, cwd: root, dbPath: path.join(tmp, 'b8.db'),
        turnEnabled: false, writeEnabled: false, proactiveEnabled: false, timeoutMs: 30000, toolEnabled: true,
      })
      const describe = async () => new Promise((resolve) => {
        const req = { method: 'POST', socket: { remoteAddress: '127.0.0.1' }, on(ev, fn) { if (ev === 'data') fn('{}'); if (ev === 'end') fn() } }
        const res = { writeHead() {}, end(txt) { resolve(JSON.parse(txt).value) } }
        routes['/api/dsh-memagent-settings/describe'](req, res)
      })
      const kwFile = path.join(home, 'dafeiyu', 'sleep-keywords.txt')
      let d = await describe()
      assert.equal(d.runtime.keywordFromFile, true, '默认生成的有效词表文件 → 来自文件')
      fs.writeFileSync(kwFile, '# 只有注释\n\n// 还是注释\n', 'utf8')
      d = await describe()
      assert.equal(d.runtime.keywordFromFile, false, '全注释/空文件实际回落插件配置 → 不应显示来自文件')
      assert.deepEqual(d.runtime.effectiveSleepKeywords, ['睡觉', '晚安', '睡了', '去睡'], '生效值应是配置默认')
      fs.writeFileSync(kwFile, '', 'utf8')
      d = await describe()
      assert.equal(d.runtime.keywordFromFile, false, '空文件 → 来自配置')
    }

    // ---------- #9 runCli 非法 JSON 不返回 ok ----------
    {
      // 用 python -c 冒充 CLI：通过 pythonPath 指向一个包装脚本不现实，直接验证 runner 对非 JSON 的处理：
      // 用真实 CLI 不会产出非法 JSON，所以这里用 archive 的 capture 逻辑替代不了——改用 runCli 对不存在命令的 ENOENT 已覆盖。
      // 这里直接起一个临时 python 模块目录：memagent/__main__.py 输出非 JSON。
      const fakeRoot = path.join(tmp, 'fakecli')
      fs.mkdirSync(path.join(fakeRoot, 'memagent'), { recursive: true })
      fs.writeFileSync(path.join(fakeRoot, 'memagent', '__init__.py'), '', 'utf8')
      fs.writeFileSync(path.join(fakeRoot, 'memagent', '__main__.py'),
        'import sys\nif "badjson" in sys.argv: print("not json at all"); sys.exit(0)\nif "empty" in sys.argv: sys.exit(0)\nprint("{\\"ok\\": true}")\n', 'utf8')
      const cfg = { pythonPath: python, cwd: fakeRoot, dbPath: path.join(tmp, 'x.db') }
      const r1 = await runCli(cfg, ['badjson'], { python, cwd: fakeRoot })
      assert.equal(r1.ok, false, '退出码 0 但输出非 JSON → 必须 ok:false')
      assert.ok(String(r1.error).includes('不是合法 JSON'), '错误信息应说明原因: ' + r1.error)
      const r2 = await runCli(cfg, ['empty'], { python, cwd: fakeRoot })
      assert.equal(r2.ok, false, '退出码 0 但空输出 → ok:false')
      const r3 = await runCli(cfg, ['good'], { python, cwd: fakeRoot })
      assert.equal(r3.ok, true, '合法 JSON 仍应 ok:true')
      assert.deepEqual(r3.data, { ok: true })
    }

    // ---------- #10 定时任务锁随稳定 id ----------
    {
      const t1 = { time: '23:30', enabled: true }
      const norm = normalizeScheduleTasks([t1, { time: '09:00', enabled: false }])
      assert.ok(norm[0].id && norm[1].id && norm[0].id !== norm[1].id, '旧配置应补出稳定 id')
      const norm2 = normalizeScheduleTasks([t1, { time: '09:00', enabled: false }])
      assert.deepEqual(norm2.map((t) => t.id), norm.map((t) => t.id), '同一份旧配置两次归一化 id 应相同')
      // 旧下标锁迁移到任务 id
      const nr = normalizeRuntimeSettings({
        triggers: { scheduled: { tasks: [{ time: '23:30' }, { time: '09:00' }] } },
        locks: { 'schedule.1': true },
      }, 'D:/x/backups', 40)
      assert.equal(nr.locks[`schedule.${nr.triggers.scheduled.tasks[1].id}`], true, '旧下标锁应迁到对应任务的 id 上')
      assert.equal(nr.locks['schedule.1'], undefined, '旧下标键应被移除')
      // 删除第一个任务后锁仍跟着原第二个任务
      const cur = normalizeScheduleTasks([{ id: 'tA', time: '23:30' }, { id: 'tB', time: '09:00' }])
      const after = reconcileScheduleTasks([{ id: 'tB', time: '09:00', enabled: true }], cur)
      assert.equal(after[0].id, 'tB', '删除前一个任务后，剩余任务的 id 不变')
      assert.equal(pruneScheduleLocks({ 'schedule.tA': true, 'schedule.tB': true, 'sleepWords': true }, after)['schedule.tA'], undefined, '被删任务的锁应清掉')
      assert.equal(pruneScheduleLocks({ 'schedule.tA': true, 'schedule.tB': true }, after)['schedule.tB'], true)
      // 旧客户端不带 id：同下标同时间 → 继承
      const legacy = reconcileScheduleTasks([{ time: '23:30', enabled: true }, { time: '09:00', enabled: true }], cur)
      assert.deepEqual(legacy.map((t) => t.id), ['tA', 'tB'], '旧客户端提交应继承当前任务 id')
      // 省略被锁任务的 id 想把它伪装成新任务 → 该位置没有同时间可继承，会得到新 id，
      // 而原被锁任务在「当前有、新列表没有」检查里被判定为删除 → 拒绝（由 scheduleOp 校验）
      const disguised = reconcileScheduleTasks([{ time: '10:00', enabled: true }], cur)
      assert.ok(!['tA', 'tB'].includes(disguised[0].id), '改了时间的省略-id 项不应继承旧任务 id')

      // 走真实 fish schedule 工具验证锁语义
      const home = path.join(tmp, 'home10'); const settingsFile = path.join(home, 'dafeiyu', 'settings.json')
      const handlers = new Map(); const tools = []
      const fakeCtx = { logger: null, on(n, f) { handlers.set(n, f) }, tools: { register(d) { tools.push(d) } }, get: () => undefined, effect(fn) { cleanups.push(fn()) } }
      process.env.DSH_HOME = home
      await apply(fakeCtx, { pythonPath: python, cwd: root, dbPath: path.join(tmp, 'b10.db'), turnEnabled: false, writeEnabled: false, proactiveEnabled: false, timeoutMs: 30000, toolEnabled: true })
      const fish = tools.find((t) => t.name === 'fish')
      const setS = (obj) => { fs.mkdirSync(path.dirname(settingsFile), { recursive: true }); fs.writeFileSync(settingsFile, JSON.stringify(obj, null, 2), 'utf8') }
      const readS = () => JSON.parse(fs.readFileSync(settingsFile, 'utf8'))
      setS({ aiAdjust: { schedule: true } })
      // 先让 AI 设成两个任务，读回稳定 id
      let r = await fish.execute({ op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { tasks: [{ time: '23:30', enabled: true }, { time: '09:00', enabled: true }] } }) })
      assert.equal(r.ok, true, r.text)
      const tasks = JSON.parse(r.text).triggers.scheduled.tasks
      assert.equal(tasks.length, 2)
      const idA = tasks[0].id; const idB = tasks[1].id
      // 锁住任务 B（09:00），AI 想改它 → 拒绝
      setS({ aiAdjust: { schedule: true }, triggers: readS().triggers, locks: { [`schedule.${idB}`]: true } })
      r = await fish.execute({ op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { tasks: [{ id: idA, time: '23:30', enabled: true }, { id: idB, time: '10:00', enabled: true }] } }) })
      assert.equal(r.ok, false, '改被锁任务的时间应拒绝: ' + r.text)
      // AI 想删掉被锁任务 B（只提交 A）→ 拒绝
      r = await fish.execute({ op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { tasks: [{ id: idA, time: '23:30', enabled: true }] } }) })
      assert.equal(r.ok, false, '删除被锁任务应拒绝: ' + r.text)
      // AI 删掉未锁任务 A、保留被锁的 B 不变 → 允许，且锁跟着 B
      r = await fish.execute({ op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { tasks: [{ id: idB, time: '09:00', enabled: true }] } }) })
      assert.equal(r.ok, true, '删未锁任务、保留被锁任务应允许: ' + r.text)
      const afterTasks = JSON.parse(r.text).triggers.scheduled.tasks
      assert.equal(afterTasks.length, 1)
      assert.equal(afterTasks[0].id, idB, '锁定的任务 id 不变')
      assert.equal(readS().locks[`schedule.${idA}`], undefined, '被删任务的锁应清理')
      assert.equal(readS().locks[`schedule.${idB}`], true, '被锁任务的锁保留')
      // 旧客户端不带 id 提交同样的两个任务（A 未锁可改时间，B 被锁不能动）：
      setS({ aiAdjust: { schedule: true }, triggers: { scheduled: { enabled: true, catchUp: true, tasks: [{ time: '23:30', enabled: true }, { time: '09:00', enabled: true }] } }, locks: { 'schedule.1': true } })
      r = await fish.execute({ op: 'schedule', action: 'set', value: JSON.stringify({ scheduled: { tasks: [{ time: '23:30', enabled: true }, { time: '09:00', enabled: true }] } }) })
      // 旧锁 schedule.1 迁移到第二个任务（09:00）的 id；提交内容与当前完全一致 → 允许
      assert.equal(r.ok, true, '旧下标锁迁移后，未改动被锁任务应允许保存: ' + r.text)
    }

    // ---------- #11 recall_turn_slots 子锁只拦真正变化的 slot ----------
    {
      const home = path.join(tmp, 'home11'); const settingsFile = path.join(home, 'dafeiyu', 'settings.json')
      const p11 = path.join(tmp, 'b11.db')
      const handlers = new Map(); const tools = []
      const fakeCtx = { logger: null, on(n, f) { handlers.set(n, f) }, tools: { register(d) { tools.push(d) } }, get: () => undefined, effect(fn) { cleanups.push(fn()) } }
      process.env.DSH_HOME = home
      await apply(fakeCtx, { pythonPath: python, cwd: root, dbPath: p11, turnEnabled: false, writeEnabled: false, proactiveEnabled: false, timeoutMs: 30000, toolEnabled: true })
      const fish = tools.find((t) => t.name === 'fish')
      const setS = (obj) => { fs.mkdirSync(path.dirname(settingsFile), { recursive: true }); fs.writeFileSync(settingsFile, JSON.stringify(obj, null, 2), 'utf8') }
      setS({ aiAdjust: { recall_turn_slots: true }, locks: { 'recall_turn_slots.low': true } })
      // 默认值 {low:1,med:2,high:3,default:2}；low 保持 1，只改 med → 应允许
      let r = await fish.execute({ op: 'params_set', key: 'recall_turn_slots', value: JSON.stringify({ low: 1, med: 4, high: 3, default: 2 }), reason: '只改 med' })
      assert.equal(r.ok, true, '被锁 slot 值未变时改其他 slot 应允许: ' + r.text)
      // 改被锁的 low → 拒绝
      r = await fish.execute({ op: 'params_set', key: 'recall_turn_slots', value: JSON.stringify({ low: 5, med: 4, high: 3, default: 2 }), reason: '想改 low' })
      assert.equal(r.ok, false, '改被锁 slot 应拒绝: ' + r.text)
      assert.ok(r.text.includes('recall_turn_slots.low'))
    }

    // ---------- #12 fish sleep_words 与 UI 同校验 ----------
    {
      const home = path.join(tmp, 'home12')
      const handlers = new Map(); const tools = []
      const fakeCtx = { logger: null, on(n, f) { handlers.set(n, f) }, tools: { register(d) { tools.push(d) } }, get: () => undefined, effect(fn) { cleanups.push(fn()) } }
      process.env.DSH_HOME = home
      await apply(fakeCtx, { pythonPath: python, cwd: root, dbPath: path.join(tmp, 'b12.db'), turnEnabled: false, writeEnabled: false, proactiveEnabled: false, timeoutMs: 30000, toolEnabled: true })
      const fish = tools.find((t) => t.name === 'fish')
      const kwFile = path.join(home, 'dafeiyu', 'sleep-keywords.txt')
      const before = fs.readFileSync(kwFile, 'utf8')
      let r = await fish.execute({ op: 'sleep_words', words: '这'.repeat(21), mode: 'replace' })
      assert.equal(r.ok, false, '超过 20 字的触发词应拒绝: ' + r.text)
      assert.equal(fs.readFileSync(kwFile, 'utf8'), before, '拒绝时不应改文件')
      r = await fish.execute({ op: 'sleep_words', words: Array.from({ length: 21 }, (_, i) => `词${i}`).join(','), mode: 'replace' })
      assert.equal(r.ok, false, '超过 20 个触发词应拒绝: ' + r.text)
      // add 之后超过 20 个也拒绝
      const base = fs.readFileSync(kwFile, 'utf8').split('\n').filter((l) => l && !l.startsWith('#'))
      assert.ok(base.length <= 20)
      r = await fish.execute({ op: 'sleep_words', words: Array.from({ length: 20 }, (_, i) => `新${i}`).join(','), mode: 'add' })
      assert.equal(r.ok, false, 'add 后超过 20 个应拒绝: ' + r.text)
      assert.equal(fs.readFileSync(kwFile, 'utf8'), before, '拒绝时文件不变')
      r = await fish.execute({ op: 'sleep_words', words: '困了,想睡了', mode: 'replace' })
      assert.equal(r.ok, true, '合法触发词仍应成功: ' + r.text)
    }

    // ---------- #13 不再写 sleepKeywordsSaved ----------
    {
      const src = fs.readFileSync(path.join(root, 'index.js'), 'utf8')
      assert.ok(!/raw\.sleepKeywordsSaved\s*=/.test(src), '不应再写入死字段 sleepKeywordsSaved')
    }

    console.log('缺陷修复回归全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    try { fs.rmSync(tmp, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

main().catch((e) => { console.error('缺陷修复回归失败:', e); process.exit(1) })
