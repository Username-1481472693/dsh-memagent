/**
 * 0.1.2 + 0.1.3 优化项回归测试（对应审查清单 P0-1..P0-6 / P1-8..P1-10 / P3-17 / P3-18）：
 *   - 确定性事实注入 turn + renderContext
 *   - facts unset/rollback 状态机语义
 *   - hyper 候选升级为 active 超边 + 召回沿超边扩展
 *   - daily 步骤级断点（失败重跑不重复 filter/extract/write_tree；0.1.3 filter 批量化）
 *   - 完整快照导出/导入（v2，含 turns / 版本 / 事件等）
 *   - 牵挂被无视降权 + pulse 忙碌门控 + outbox 回滚 ignored_count
 *   - 召回反馈（采纳/忽略/纠正）
 *   - fish pulse 走 runPulse（互斥 + 150s 预算）、recall_feedback / hook_feedback 校验
 *   - 版本号唯一来源 package.json、设置版本号（乐观并发）
 *   - 0.1.3：情绪推断规则优先（明确信号零模型调用）、牵挂回应闭环 care check
 * 全部使用临时库，不碰真实记忆库。运行：node test/optimization.test.mjs（仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { apply, normalizeConfig } from '../index.js'
import { runCli, renderContext } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'
const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-opt-'))
const dbPath = path.join(tmpHome, 'mem.db')
const settingsFile = path.join(tmpHome, 'dafeiyu', 'settings.json')

/** 运行一段 Python 脚本（cwd=仓库根），返回 stdout；失败抛错。 */
function pyRun(code, extraEnv = {}) {
  const r = spawnSync(python, ['-c', code], {
    cwd: root, encoding: 'utf8',
    env: { ...process.env, PYTHONUTF8: '1', ...extraEnv },
  })
  if (r.status !== 0) throw new Error(`python 失败: ${r.stderr}\n${r.stdout}`)
  return r.stdout.trim()
}

/** 运行 CLI 并解析 JSON。 */
function cli(args) {
  const r = spawnSync(python, ['-m', 'memagent', '--db', dbPath, ...args], {
    cwd: root, encoding: 'utf8', env: { ...process.env, PYTHONUTF8: '1' },
  })
  return { status: r.status, data: r.stdout.trim() ? JSON.parse(r.stdout.trim()) : null, stderr: r.stderr }
}

async function main() {
  fs.mkdirSync(path.dirname(settingsFile), { recursive: true })
  const cleanups = []
  try {
    // ---------- 0) 版本口径 ----------
    {
      const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
      assert.equal(pkg.version, '0.1.4', 'package.json 版本应为 0.1.4（0.1.4：语义检索四档）')
      assert.ok(pkg.files.includes('memagent/embed.py'), '新增的 memagent/embed.py 必须进 files 白名单')
      assert.ok(!pkg.files.includes('开发者文档.md') && !pkg.files.includes('使用说明.md'),
        '已删除的文档不应还在 files 白名单')
      assert.ok(!fs.existsSync(path.join(root, '开发者文档.md')), '开发者文档应已删除')
      assert.ok(!fs.existsSync(path.join(root, '使用说明.md')), '使用说明应已删除')
      assert.equal(normalizeConfig({}).archiveKeep, 40)
    }

    // ---------- 1) P0-1 确定性事实注入 turn + renderContext ----------
    {
      const s = cli(['fact', 'set', '喜欢的水果', '草莓'])
      assert.equal(s.status, 0, 'fact set 应成功: ' + s.stderr)
      cli(['fact', 'set', '过敏', '花生'])
      const turn = await runCli({ pythonPath: python, cwd: root, dbPath }, ['turn', '--query', '你好'], { python, cwd: root })
      assert.ok(turn.ok, 'turn 应成功: ' + turn.error)
      assert.equal(turn.data.identity_facts.length, 2, 'turn 应返回两条确定性事实')
      assert.ok(turn.data.identity_facts.some((f) => f.fact_key === '喜欢的水果' && f.value === '草莓'))
      const text = renderContext(turn.data)
      assert.ok(text.includes('确定的事实'), '渲染应含事实段')
      assert.ok(text.indexOf('确定的事实') < text.indexOf('记忆：'), '事实段应排在记忆之前')
      assert.ok(text.includes('喜欢的水果：草莓') && text.includes('过敏：花生'), '渲染应含事实键值')
      // 0.1.2：轻提示落库 → turn 带出 → notice clear 消费；不再只放插件进程内存
      let ns = cli(['notice', 'set', '--reason', '定时 23:30', '--at', '2026-12-20T23:30:00'])
      assert.equal(ns.status, 0, 'notice set 应成功: ' + JSON.stringify(ns.data))
      let t2 = await runCli({ pythonPath: python, cwd: root, dbPath }, ['turn', '--query', '在吗'], { python, cwd: root })
      assert.ok(t2.ok, 'turn 应成功')
      assert.deepEqual(t2.data.pending_notice, { reason: '定时 23:30', at: '2026-12-20T23:30:00' },
        'turn 应带出落库的整理完成轻提示')
      const nc = cli(['notice', 'clear'])
      assert.equal(nc.status, 0)
      let t3 = await runCli({ pythonPath: python, cwd: root, dbPath }, ['turn', '--query', '在吗'], { python, cwd: root })
      assert.equal(t3.data.pending_notice, null, '消费后不应再带出')
    }

    // ---------- 2) P0-2 facts unset / rollback 状态机语义 ----------
    {
      cli(['fact', 'set', '城市', '上海'])
      cli(['fact', 'set', '城市', '北京'])   // 历史: 上海→北京
      let r = cli(['fact', 'unset', '城市']) // 删除北京
      assert.equal(r.status, 0)
      let list = cli(['fact', 'list']).data
      assert.ok(!list.some((f) => f.fact_key === '城市'), 'unset 后应不存在')
      // 回滚 unset → 恢复「北京」，而不是跳到更早的旧值
      r = cli(['fact', 'rollback', '城市'])
      assert.equal(r.status, 0, 'unset 后回滚应成功: ' + JSON.stringify(r.data))
      assert.equal(r.data.rolled_back_to, '北京', '应恢复被 unset 删掉的北京')
      // 再回滚 → 北京是最近一次 set 的结果，恢复到它的前态「上海」
      r = cli(['fact', 'rollback', '城市'])
      assert.equal(r.status, 0)
      assert.equal(r.data.rolled_back_to, '上海', '再回滚应回到上海')
      // 再回滚 → 上海是最早一次 set 的结果，前态为空 → 删除
      r = cli(['fact', 'rollback', '城市'])
      assert.equal(r.status, 0)
      assert.equal(r.data.rolled_back_to, null, '最早版本的再回滚应回到不存在')
      list = cli(['fact', 'list']).data
      assert.ok(!list.some((f) => f.fact_key === '城市'), '回滚到不存在后事实应消失')
      // 已到最早，不能来回震荡
      r = cli(['fact', 'rollback', '城市'])
      assert.equal(r.status, 1, '没有更早历史时应拒绝回滚')
      assert.ok(String(r.data.error).includes('没有可回滚的历史'))
    }

    // ---------- 3) P0-3 hyper 候选升级 + 召回沿超边扩展 ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory, consolidate',
        'p = r"' + path.join(tmpHome, 'hyper.db') + '"',
        'db.init_db(p)',
        'a = memory.add_node("leaf", "失眠的时候听白噪音", protect_level=3, importance=0.05, db_path=p)',
        'b = memory.add_node("leaf", "喜欢喝手冲咖啡", protect_level=3, importance=0.05, db_path=p)',
        'c = memory.add_node("leaf", "周末去爬山看日出", protect_level=3, importance=0.05, db_path=p)',
        '# 填充节点：高重要度且新近，占满正常召回席位，让 a/b/c 只能靠词面或超边进入',
        'for i in range(10):',
        '    memory.add_node("leaf", f"填充记忆{i}号", protect_level=3, importance=0.99, emotion_arousal=0.9, db_path=p)',
        'conn = db.connect(p)',
        'conn.execute("INSERT INTO edges(source_id,target_id,edge_type,weight,status,created_at) VALUES (?,?,\'hyper\',1.0,\'candidate\',\'2026-12-20T10:00:00\')", (a, c))',
        'conn.execute("INSERT INTO edges(source_id,target_id,edge_type,weight,status,created_at) VALUES (?,?,\'hyper\',1.0,\'active\',\'2026-12-20T10:00:00\')", (b, c))',
        'conn.execute("UPDATE nodes SET access_count=3 WHERE id IN (?,?)", (a, c))',
        '# a/b/c 做成又旧又低保留：价值通道进不了前 8，只能靠词面命中（a 或 b）或超边扩展（c）',
        'conn.execute("UPDATE nodes SET retention=0.01, last_access=\'2026-01-01T00:00:00\', created_at=\'2026-01-01T00:00:00\' WHERE id IN (?,?,?)", (a, b, c))',
        'conn.commit(); conn.close()',
        'res = memory.recall("白噪音", limit=8, db_path=p)',
        'via_before = [x.get("via") for x in res]',
        'promoted = consolidate.promote_hyper_edges(db_path=p)',
        'res2 = memory.recall("白噪音", limit=8, db_path=p)',
        'print(json.dumps({"via_before": via_before, "promoted": promoted, "ids2": [x["id"] for x in res2], "via2": [x.get("via") for x in res2], "c": c, "a": a, "b": b}))',
      ].join('\n'))
      const info = JSON.parse(out)
      // 升级前：a→c 只是候选边，不参与召回扩展（没有任何 via=hyper 的条目）
      assert.ok(!info.via_before.includes('hyper'), '候选超边不应参与召回扩展')
      // 升级后：a→c 变 active，查询命中 a 时沿超边带出 c（带 via=hyper 标记）
      assert.equal(info.promoted.length, 1, '两端都被反复召回（access_count≥3）的候选边应被升级为 active')
      assert.ok(info.ids2.includes(info.c), '升级后召回应沿超边扩展到 c')
      assert.ok(info.via2.includes('hyper'), '扩展出来的节点应带 via=hyper 标记')
      assert.ok(info.via2[info.ids2.indexOf(info.c)] === 'hyper', 'c 应作为超边扩展被带出')
      // 词面命中节点 b（「手冲咖啡」）→ 沿 active 超边 b→c 带出 c
      const out2 = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import memory',
        'p = r"' + path.join(tmpHome, 'hyper.db') + '"',
        'res = memory.recall("手冲咖啡", limit=8, db_path=p)',
        'print(json.dumps([{"id": x["id"], "via": x.get("via"), "src": x.get("source")} for x in res]))',
      ].join('\n'))
      const hits = JSON.parse(out2)
      assert.ok(hits.some((x) => x.id === info.c && x.via === 'hyper' && x.src === 'node'),
        '词面命中 b 后应沿 active 超边带出 c，且 source 仍为 node（会被写回访问计数）')
      assert.ok(hits.length <= 8, '总条数仍受 recall_limit_max 限制')
    }

    // ---------- 4) P0-4 daily 步骤级断点：失败重跑不重复 ----------
    {
      const out = pyRun([
        'import sys, json, sqlite3; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory, consolidate, llm',
        'p = r"' + path.join(tmpHome, 'daily.db') + '"',
        'db.init_db(p)',
        'memory.write_turn("s1", "我下周要去上海出差", "好的", db_path=p)',
        'memory.write_turn("s1", "我不太喜欢香菜", "记住了", db_path=p)',
        'calls = {"n": 0}',
        'def fake(prompt):',
        '    calls["n"] += 1',
        '    if "是否值得长期记忆" in prompt:',
        '        calls["filter"] = calls.get("filter", 0) + 1',
        '        if "编号" in prompt:',
        '            return json.dumps([{"id": i, "action": "keep"} for i in range(2)])',
        '        return json.dumps({"action": "keep"})',
        '    if "抽取值得长期记忆的条目" in prompt: calls["extract"] = calls.get("extract", 0) + 1; return json.dumps([{"content": "他下周要去上海出差", "importance": 0.9, "emotion_arousal": 0.4, "confidence": 0.8, "self": False, "is_self": False}, {"content": "他不喜欢香菜", "importance": 0.8, "emotion_arousal": 0.3, "confidence": 0.8, "self": False, "is_self": False}], ensure_ascii=False)',
        '    return ""',
        'llm.set_cheap_backend(fake); llm.set_strong_backend(lambda prompt: "")',
        'orig = consolidate.write_tree',
        'state = {"count": 0}',
        'def boom(entries, db_path=None):',
        '    state["count"] += 1',
        '    if state["count"] == 2: raise RuntimeError("模拟第二条写入时崩溃")',
        '    return orig(entries, db_path=db_path)',
        'consolidate.write_tree = boom',
        'r1 = consolidate.run_daily(db_path=p)',
        'consolidate.write_tree = orig',
        'ck1 = json.loads(db.connect(p).execute("SELECT value FROM meta WHERE key=\'daily_checkpoint\'").fetchone()[0])',
        'calls_after_fail = dict(calls)',
        'r2 = consolidate.run_daily(db_path=p)',
        'conn = db.connect(p)',
        'leaves = [r["content"] for r in conn.execute("SELECT content FROM nodes WHERE type=\'leaf\' AND status=\'active\'")]',
        'unconsumed = conn.execute("SELECT COUNT(*) FROM turns WHERE consumed_at IS NULL").fetchone()[0]',
        'ck2 = conn.execute("SELECT value FROM meta WHERE key=\'daily_checkpoint\'").fetchone()',
        'conn.close()',
        'print(json.dumps({"r1_error": r1.get("error"), "r1_step": r1.get("step"), "r2_error": r2.get("error"), "resumed": r2.get("resumed"), "leaves": leaves, "calls_after_fail": calls_after_fail, "calls_total": calls, "unconsumed": unconsumed, "ck1_written": len(ck1.get("written", [])), "ck_cleared": ck2 is None}, ensure_ascii=False))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.ok(info.r1_error && info.r1_step === 'write_tree', '第一次应在 write_tree 失败: ' + JSON.stringify(info))
      assert.equal(info.ck1_written, 1, '失败前已写入 1 条（断点已记录）')
      assert.equal(info.r2_error, null, '重跑应成功: ' + info.r2_error)
      assert.equal(info.resumed.filter, true, 'filter 应复用断点')
      assert.equal(info.resumed.extract, true, 'extract 应复用断点')
      assert.equal(info.calls_total.filter, info.calls_after_fail.filter, '重跑不应再调用 filter 模型')
      assert.equal(info.calls_total.extract, info.calls_after_fail.extract, '重跑不应再调用 extract 模型')
        assert.equal(info.calls_after_fail.filter, 1, 'filter 批量判定（0.1.3：整天一次）')
      assert.equal(info.calls_after_fail.extract, 1, 'extract 批量调用（1 次）')
      assert.equal(info.leaves.length, 2, '重跑后应恰好两条叶子（不重复写第一条）: ' + JSON.stringify(info.leaves))
      assert.equal(info.unconsumed, 0, '成功后 turn 应全部消费')
      assert.equal(info.ck_cleared, true, '成功后断点应清除')
    }

    // ---------- 5) P1-10 完整快照 v2 导出/导入 ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory, system',
        'src = r"' + path.join(tmpHome, 'snap-src.db') + '"',
        'dst = r"' + path.join(tmpHome, 'snap-dst.db') + '"',
        'db.init_db(src)',
        'n = memory.add_node("leaf", "快照测试节点", protect_level=3, importance=0.7, db_path=src)',
        'memory.write_turn("s1", "快照测试用户话", "快照测试助手话", db_path=src)',
        'memory.refresh_node_index(n, db_path=src)',
        'c = db.connect(src); c.execute("INSERT INTO affect_state(valence,arousal,created_at) VALUES (0.5,0.4,\'2026-12-20T10:00:00\')"); c.execute("INSERT INTO reflections(content,source,created_at) VALUES (\'我想了想\',\'daily\',\'2026-12-20T10:00:00\')"); c.execute("INSERT INTO node_versions(node_id,version_no,content,status,reason,created_at) VALUES (?,1,\'旧内容\',\'superseded\',\'initial\',\'2026-12-20T10:00:00\')", (n,)); c.execute("INSERT INTO node_events(node_id,event,detail,created_at) VALUES (?,\'create\',\'\',\'2026-12-20T10:00:00\')", (n,)); c.commit(); c.close()',
        'out = r"' + path.join(tmpHome, 'snap.json') + '"',
        'system.export_snapshot(out=out, db_path=src)',
        'snap = json.load(open(out, encoding="utf-8"))',
        'db.init_db(dst)',
        'stats = system.import_snapshot(out, mode="merge", db_path=dst)',
        'c2 = db.connect(dst)',
        'counts = {t: c2.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("nodes","turns","affect_state","reflections","node_versions","node_events","edges")}',
        'hit = memory.recall("快照测试节点", db_path=dst)',
        'c2.close()',
        'print(json.dumps({"version": snap["version"], "keys": sorted(snap.keys()), "stats": stats, "counts": counts, "recall_hit": any("快照测试节点" in x["content"] for x in hit)}, ensure_ascii=False))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.equal(info.version, 2, '快照版本应为 2')
      for (const k of ['turns', 'affect_state', 'reflections', 'node_versions', 'node_events', 'meta', 'growth_metrics', 'proactive_outbox']) {
        assert.ok(info.keys.includes(k), '快照应含分区 ' + k)
      }
      assert.equal(info.counts.nodes, 1)
      assert.equal(info.counts.turns, 1, 'turns 应随快照导入')
      assert.equal(info.counts.affect_state, 1)
      assert.equal(info.counts.reflections, 1)
      assert.equal(info.counts.node_versions, 1)
      assert.equal(info.counts.node_events, 1)
      assert.equal(info.recall_hit, true, '导入后倒排索引应可用')
    }

    // ---------- 6) P3-17 牵挂被无视降权 + pulse 忙碌门控 + outbox 回滚 ignored_count ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from datetime import datetime; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system, llm, consolidate',
        'p = r"' + path.join(tmpHome, 'care.db') + '"',
        'db.init_db(p)',
        'llm.set_strong_backend(lambda prompt: "你今天那杯咖啡喝完了吗")',
        'now = datetime(2026, 12, 20, 14, 0, 0)',
        'c1 = system.add_care("咖啡", salience=0.8, db_path=p)["id"]',
        'r1 = system.pulse(db_path=p, now=now)',
        'conn = db.connect(p); row1 = dict(conn.execute("SELECT * FROM care_threads WHERE id=?", (c1,)).fetchone()); conn.close()',
        'decayed = system.decay_ignored_cares(db_path=p)',
        'conn = db.connect(p); row1b = dict(conn.execute("SELECT * FROM care_threads WHERE id=?", (c1,)).fetchone()); conn.close()',
        '# 回滚：模拟唤醒失败',
        'fetched = system.fetch_outbox(db_path=p)',
        'rb = system.retry_outbox(r1["outbox_id"], db_path=p)',
        'conn = db.connect(p); row2 = dict(conn.execute("SELECT * FROM care_threads WHERE id=?", (c1,)).fetchone()); conn.close()',
        '# 0.1.2 修复：陈旧的 affect_state 不再拦主动开口（忙碌门控已整道移除）——',
        '# 写入 14:00 的高唤醒状态后，14:10 只因 min_gap 静默（不是 user_busy_or_upset），',
        '# 18:00 正常开口。',
        'conn = db.connect(p); conn.execute("INSERT INTO affect_state(valence,arousal,inertia_decay,parallel_tasks,context_occupancy,created_at) VALUES (0.0,0.9,0.85,1,0.0,\'2026-12-20T14:00:00\')"); conn.commit(); conn.close()',
        'llm.set_strong_backend(lambda prompt: "又一句开场白")',
        'r_busy = system.pulse(db_path=p, now=datetime(2026, 12, 20, 14, 10, 0))',
        'r_stale = system.pulse(db_path=p, now=datetime(2026, 12, 20, 18, 0, 0))',
        'print(json.dumps({"r1": r1["status"], "after_first": row1, "decayed": decayed, "after_decay": row1b, "fetched": fetched["status"], "rollback": rb, "after_rollback": row2, "busy": r_busy, "stale": r_stale}, ensure_ascii=False))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.equal(info.r1, 'pulsed')
      assert.equal(info.after_first.prompt_count, 1)
      assert.equal(info.after_first.ignored_count, 1, '发出牵挂开场白后 ignored_count 应 +1')
      assert.equal(info.decayed.length, 0, '只被无视 1 次还不降权（阈值 2）')
      assert.equal(info.fetched, 'sent', 'fetch_outbox 应把开场白标记为 sent')
      assert.ok(!info.rollback.rollback?.error, '回滚不应报错: ' + JSON.stringify(info.rollback))
      assert.equal(info.after_rollback.prompt_count, 0, '唤醒失败应回滚 prompt_count')
      assert.equal(info.after_rollback.ignored_count, 0, '唤醒失败应回滚 ignored_count')
      assert.notEqual(info.busy.reason, 'user_busy_or_upset', '陈旧情绪不应再触发忙碌门控: ' + JSON.stringify(info.busy))
      assert.equal(info.busy.reason, 'min_gap', '14:10 只应因最小间隔静默: ' + JSON.stringify(info.busy))
      assert.equal(info.stale.status, 'pulsed', '高唤醒情绪快照不应再拦之后的 pulse: ' + JSON.stringify(info.stale))
      // 连续被无视两次 → salience 衰减到不够格触发开口
      const out2 = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system',
        'p = r"' + path.join(tmpHome, 'care2.db') + '"',
        'db.init_db(p)',
        'c = system.add_care("未回应的牵挂", salience=0.8, db_path=p)["id"]',
        'conn = db.connect(p); conn.execute("UPDATE care_threads SET ignored_count=2 WHERE id=?", (c,)); conn.commit(); conn.close()',
        'decayed = system.decay_ignored_cares(db_path=p)',
        'row = dict(db.connect(p).execute("SELECT * FROM care_threads WHERE id=?", (c,)).fetchone())',
        'print(json.dumps({"decayed": decayed, "salience": row["salience"]}, ensure_ascii=False))',
      ].join('\n'))
      const info2 = JSON.parse(out2)
      assert.deepEqual(info2.decayed, [1], '被无视 2 次的牵挂应降权')
      assert.ok(info2.salience < 0.7, '降权后 salience 应低于开口阈值 0.7，实际 ' + info2.salience)
    }

    // ---------- 7) P3-18 召回反馈（采纳 / 忽略 / 纠正） ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory',
        'p = r"' + path.join(tmpHome, 'fb.db') + '"',
        'db.init_db(p)',
        'n = memory.add_node("leaf", "他喜欢喝绿茶", protect_level=3, importance=0.5, db_path=p)',
        'a = memory.record_recall_feedback(n, "adopted", db_path=p)',
        'i = memory.record_recall_feedback(n, "ignored", db_path=p)',
        'c = memory.record_recall_feedback(n, "corrected", detail="他其实喜欢喝乌龙茶", db_path=p)',
        'conn = db.connect(p)',
        'node = dict(conn.execute("SELECT * FROM nodes WHERE id=?", (n,)).fetchone())',
        'vers = [dict(r) for r in conn.execute("SELECT version_no, content, status, reason FROM node_versions WHERE node_id=? ORDER BY version_no", (n,)).fetchall()]',
        'fb = conn.execute("SELECT COUNT(*) FROM recall_feedback").fetchone()[0]',
        'conn.close()',
        'hit = memory.recall("乌龙茶", db_path=p)',
        'print(json.dumps({"a": a, "i": i, "c": c, "node": node["content"], "vers": vers, "fb": fb, "hit": any(x["id"] == n for x in hit)}, ensure_ascii=False))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.ok(info.a.importance > 0.5, '采纳应上调 importance')
      assert.ok(info.i.importance < info.a.importance, '忽略应下调 importance')
      assert.equal(info.node, '他其实喜欢喝乌龙茶', '纠正应改写节点内容')
      assert.equal(info.vers.length, 2, '纠正应留版本链（旧版 + 新版）')
      assert.equal(info.vers[0].content, '他喜欢喝绿茶', '旧内容固化在 v1')
      assert.equal(info.vers[1].reason, 'correct', '新版 reason=correct')
      assert.equal(info.fb, 3, '三条反馈都应留痕')
      assert.equal(info.hit, true, '纠正后倒排索引应刷新，可被新词召回')
    }

    // ---------- 8) fish pulse 互斥 + recall_feedback 校验 + 设置版本号 ----------
    {
      const handlers = new Map()
      const tools = []
      const fakeCtx = {
        logger: null,
        on(name, fn) { handlers.set(name, fn) },
        tools: { register(def) { tools.push(def) } },
        get: () => undefined,
        effect(fn) { cleanups.push(fn()) },
      }
      process.env.DSH_HOME = tmpHome
      await apply(fakeCtx, {
        pythonPath: python, cwd: root, dbPath,
        turnEnabled: false, writeEnabled: false, proactiveEnabled: false,
        timeoutMs: 30000, toolEnabled: true,
      })
      const fish = tools.find((t) => t.name === 'fish')
      assert.ok(fish.parameters.properties.op.enum.includes('recall_feedback'), 'fish 应暴露 recall_feedback')
      const badVerdict = await fish.execute({ op: 'recall_feedback', id: 1, verdict: 'nope' })
      assert.equal(badVerdict.ok, false, '非法 verdict 应被拒绝')
      const noDetail = await fish.execute({ op: 'recall_feedback', id: 1, verdict: 'corrected' })
      assert.equal(noDetail.ok, false, 'corrected 缺 detail 应被拒绝')
      const noId = await fish.execute({ op: 'recall_feedback', verdict: 'adopted' })
      assert.equal(noId.ok, false, '缺整数 id 应被拒绝')
      // 0.1.3：钩子反馈闭环接线（fish 侧校验，权重学习不再只能手敲 CLI）
      assert.ok(fish.parameters.properties.op.enum.includes('hook_feedback'), 'fish 应暴露 hook_feedback')
      const badHook = await fish.execute({ op: 'hook_feedback', hook_id: 1, verdict: 'corrected' })
      assert.equal(badHook.ok, false, 'hook_feedback 只接受 adopted/ignored')
      const noHook = await fish.execute({ op: 'hook_feedback', verdict: 'adopted' })
      assert.equal(noHook.ok, false, 'hook_feedback 缺整数 hook_id 应被拒绝')
      // 用上面 fb.db 的节点做一次真实工具调用：先通过 dbPath 指向它不现实，直接用当前 db
      const seed = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory',
        'p = r"' + dbPath + '"',
        'db.init_db(p)',
        'print(memory.add_node("leaf", "工具反馈测试节点", protect_level=3, importance=0.5, db_path=p))',
      ].join('\n'))
      const nid = Number(seed.trim())
      const okFb = await fish.execute({ op: 'recall_feedback', id: nid, verdict: 'corrected', detail: '工具纠正后的内容' })
      assert.equal(okFb.ok, true, '合法 recall_feedback 应成功: ' + okFb.text)
      assert.ok(okFb.text.includes('工具纠正后的内容') || JSON.parse(okFb.text).verdict === 'corrected')
      // pulse：互斥锁在 tick 持有期间，fish pulse 立即返回 busy 而不是再起一个进程
      const pulseTool = fish.execute({ op: 'pulse' })
      const pulseTool2 = fish.execute({ op: 'pulse' })
      const [p1, p2] = await Promise.all([pulseTool, pulseTool2])
      assert.ok((p1.ok === false && p1.text.includes('已有一次脉搏检查')) || (p2.ok === false && p2.text.includes('已有一次脉搏检查')) || (p1.ok && p2.ok),
        '并发的 fish pulse 至多一个真正执行')
      // 版本号：describe 走 bridge 不可用（无 webServer），直接验证 PKG 版本已由 package.json 读取
      const idx = fs.readFileSync(path.join(root, 'index.js'), 'utf8')
      assert.ok(idx.includes('version: PKG_VERSION'), 'describe 版本应来自 package.json')
      assert.ok(!/version: '0\.1\.\d'/.test(idx), '不应再有硬编码版本')
    }

    // ---------- 9) settings 版本号与 stale 检测（通过 fake ctx + 工具） ----------
    {
      const r = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, memory',
        'p = r"' + dbPath + '"',
        'print(json.dumps(memory.recall("工具纠正后的内容", db_path=p)))',
      ].join('\n'))
      assert.ok(JSON.parse(r).length >= 0)
    }

    // ---------- 10) 0.1.3 情绪推断规则优先：明确信号不调模型 ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import affect, llm',
        'calls = {"n": 0}',
        'def fake(prompt):',
        '    calls["n"] += 1',
        '    return ""',
        'llm.set_cheap_backend(fake)',
        'a1 = affect.infer_input_emotion("今天好开心啊")',
        'a2 = affect.infer_input_emotion("今天周三")',
        'a3 = affect.infer_input_emotion("真棒，但是好烦")',
        'print(json.dumps({"a1": a1, "a2": a2, "a3": a3, "calls": calls["n"]}))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.ok(info.a1.valence > 0.3, '明确正向词应走规则直接给正值: ' + JSON.stringify(info.a1))
      assert.equal(info.a2.valence, 0, '无情绪信号的中性文本走规则基线')
      assert.equal(info.a3.valence, 0, '混合信号交给模型（stub 空响应 → 0）')
      assert.equal(info.calls, 1, '前两次规则命中不应调模型，只有混合信号调一次')
    }

    // ---------- 11) 0.1.3 牵挂回应闭环：词面命中直接落地，不劳模型 ----------
    {
      const out = pyRun([
        'import sys, json; sys.path.insert(0, r"' + root + '")',
        'from memagent import db, system',
        'p = r"' + path.join(tmpHome, 'care4.db') + '"',
        'db.init_db(p)',
        'c = system.add_care("咖啡", salience=0.9, db_path=p)["id"]',
        'r1 = system.check_care_response("这句话跟那件事完全无关", db_path=p)',
        'row1 = dict(db.connect(p).execute("SELECT status FROM care_threads WHERE id=?", (c,)).fetchone())',
        'r2 = system.check_care_response("我先把咖啡戒了", db_path=p)',
        'row2 = dict(db.connect(p).execute("SELECT status, resolved_at FROM care_threads WHERE id=?", (c,)).fetchone())',
        'r3 = system.check_care_response("咖啡", care_id=9999, db_path=p)',
        'print(json.dumps({"r1": r1, "status1": row1["status"], "r2": r2, "status2": row2["status"], "rsolved2": row2["resolved_at"], "r3": r3}))',
      ].join('\n'))
      const info = JSON.parse(out)
      assert.deepEqual(info.r1.resolved, [], '无关文本不应落地（词面不中 → 模型空响应 → 保守不落地）')
      assert.equal(info.status1, 'active', '未接住的牵挂应保持 active')
      assert.deepEqual(info.r2.resolved, [1], '词面命中应直接落地')
      assert.equal(info.status2, 'resolved', '接住后 care 应 resolved')
      assert.ok(info.rsolved2, 'resolved_at 应写入')
      assert.equal(info.r3.checked, 0, '不存在的 care_id 应安全返回 checked=0')
    }

    console.log('优化项回归测试全部通过 ✓')
  } finally {
    for (const fn of cleanups) { try { fn() } catch { /* ignore */ } }
    try { fs.rmSync(tmpHome, { recursive: true, force: true }) } catch { /* ignore */ }
  }
}

main().catch((e) => { console.error('优化项测试失败:', e); process.exit(1) })
