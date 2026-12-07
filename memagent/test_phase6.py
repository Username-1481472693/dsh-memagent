"""阶段六验收测试（动机引擎：自我节点/目标池/内驱力绑定/脉搏外呼 + 阶段一~五回归）。

运行：python -m memagent.test_phase6
模型调用统一注入确定性假后端（无网络）。
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import affect, consolidate, db, hooks, llm, memory, seed, system
from memagent import __main__ as cli

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []


def fresh(name: str) -> Path:
    p = BASE / f"_test_p6_{name}.db"
    if p.exists():
        p.unlink()
    db.init_db(p)
    return p


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    suffix = f"  -> {detail}" if detail else ""
    print(("PASS " if cond else "FAIL ") + name + suffix)


def run_cli(args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(args)
    return code, buf.getvalue().strip()


def fake_cheap(prompt):
    if "抽取值得长期记忆" in prompt:
        return json.dumps([
            {"content": "客观记忆条目", "importance": 0.8, "emotion_arousal": 0.5,
             "confidence": 0.7},
            {"content": "我发现自己对他的沉默感到好奇", "importance": 0.3,
             "emotion_arousal": 0.6, "confidence": 0.6,
             "is_self": True, "self_kind": "self"},
            {"content": "我对音乐制作感兴趣", "importance": 0.4,
             "emotion_arousal": 0.5, "confidence": 0.6,
             "is_self": True, "self_kind": "interest"},
        ], ensure_ascii=False)
    return ""


def fake_strong(prompt):
    if "判断以下目标是否已完成" in prompt:
        return '{"done": [2]}'
    if "生成 1~2 个值得追踪的新目标" in prompt:
        return json.dumps([{"content": "我想弄清他为什么今天叹气", "drive_level": 0.6}],
                          ensure_ascii=False)
    if "开场白" in prompt:
        return "你今天看起来有点不一样，愿意聊聊吗？"
    return ""


def fake_cheap_intro(prompt):
    if "内省" in prompt:
        return "他今天那句'算了'我还没放下。"
    return ""


def main() -> int:
    llm.set_cheap_backend(fake_cheap)
    llm.set_strong_backend(fake_strong)
    for p in BASE.glob("_test_p6_*"):
        p.unlink()

    # ---------- A. 模块1：schema v7 ----------
    pa = fresh("schema")
    conn = db.connect(pa)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    check("A1 v7: goals/outbox tables", {"goals", "proactive_outbox"} <= tables)
    check("A2 v7: NODE_TYPES 6 kinds", db.NODE_TYPES ==
          ("root", "trunk", "branch", "leaf", "self", "interest"))
    sid = memory.add_node("self", "自我节点", db_path=pa)
    check("A3 v7: self node insertable", memory.get_node(sid, db_path=pa)["type"] == "self")

    # ---------- B. 模块2：is_self 写树 + run_daily ----------
    pb = fresh("write")
    memory.write_turn("s", "今天他叹气了", db_path=pb)
    summary = consolidate.run_daily(do_dream=False, db_path=pb)
    wt = summary["write_tree"]
    check("B1 is_self: objective leaf 1", len(wt["created_ids"]) == 1, str(wt))
    check("B2 is_self: self+interest nodes", len(wt["self_ids"]) == 2, str(wt["self_ids"]))
    types = {memory.get_node(nid, db_path=pb)["type"] for nid in wt["self_ids"]}
    check("B3 is_self: kinds correct", types == {"self", "interest"}, str(types))
    check("B4 is_self: protect1 (绕过门槛)",
          all(memory.get_node(nid, db_path=pb)["protect_level"] == 1 for nid in wt["self_ids"]))
    check("B5 run_daily: goals step wired",
          "goals" in summary and len(summary["goals"]["created"]) == 1,
          str(summary.get("goals")))
    conn = db.connect(pb)
    g = conn.execute("SELECT drive_level, status FROM goals").fetchone()
    conn.close()
    check("B6 new goal: pending drive 0.6",
          g is not None and abs(g["drive_level"] - 0.6) < 1e-9 and g["status"] == "pending")

    # ---------- C. 模块2：evaluate_goals ----------
    pc = fresh("goals")
    conn = db.connect(pc)
    for i in range(10):
        conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                     "VALUES (?, 0.5, 'active', '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
                     (f"目标{i}",))
    conn.commit()
    conn.close()
    res = consolidate.evaluate_goals(db_path=pc)
    conn = db.connect(pc)
    g1 = conn.execute("SELECT * FROM goals WHERE id=1").fetchone()
    g2 = conn.execute("SELECT * FROM goals WHERE id=2").fetchone()
    total = conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0]
    conn.close()
    check("C1 goals: drive +0.05 all", res["bumped"] == 10, str(res))
    check("C2 goals: strong model done", res["done"] == [2] and g2["status"] == "done")
    check("C3 goals: cap 10 overwrite lowest",
          res["overwritten"] == [1] and total == 10
          and g1["content"] == "我想弄清他为什么今天叹气" and g1["status"] == "pending",
          f"g1={g1['content']}")

    # ---------- D. 模块3：内驱力绑定 ----------
    pd = fresh("bind")
    s1 = affect.update_affect(arousal_delta=0.0, db_path=pd)
    conn = db.connect(pd)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('高驱目标', 0.9, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.commit()
    conn.close()
    s2 = affect.update_affect(arousal_delta=0.0, db_path=pd)
    check("D1 bind: arousal +0.1",
          abs(s2["arousal"] - (s1["arousal"] * 0.85 + 0.1)) < 1e-9,
          f"s1={s1['arousal']} s2={s2['arousal']}")
    calm = {"valence": 0.1, "arousal": 0.2, "parallel_tasks": 1, "context_occupancy": 0.0}
    low = {"valence": -0.5, "arousal": 0.2, "parallel_tasks": 1, "context_occupancy": 0.0}
    check("D2 bind: calm->excited", affect.modulate_output(calm, {}, db_path=pd)["tone"] == "兴奋")
    check("D3 bind: low->urgent", affect.modulate_output(low, {}, db_path=pd)["tone"] == "紧迫")
    conn = db.connect(pd)
    conn.execute("UPDATE goals SET status='done'")
    conn.commit()
    conn.close()
    check("D4 bind: revert to calm without active goal",
          affect.modulate_output(calm, {}, db_path=pd)["tone"] == "平静")

    # ---------- E. 模块4：pulse / outbox / goal ----------
    # 阶段四补强后 pulse 带打扰门控（静默时段/最小间隔/日上限/去重）：
    # 测试用固定时间轴穿过门控，验证选题与写箱主链路。
    noon = datetime(2026, 6, 1, 12, 0, 0)
    pe = fresh("pulse")
    conn = db.connect(pe)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('想知道他为什么叹气', 0.85, 'active', "
                 "'2026-01-01T00:00:00', '2026-01-01T00:00:00')")
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('次要目标', 0.4, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.commit()
    conn.close()
    r1 = system.pulse(db_path=pe, now=noon)
    check("E1 pulse: fires on high drive",
          r1["status"] == "pulsed"
          and r1["content"] == "你今天看起来有点不一样，愿意聊聊吗？", str(r1))
    conn = db.connect(pe)
    g = conn.execute("SELECT drive_level FROM goals WHERE id=?", (r1["goal_id"],)).fetchone()
    pend = conn.execute(
        "SELECT COUNT(*) FROM proactive_outbox WHERE status='pending'").fetchone()[0]
    conn.close()
    check("E2 pulse: drive reset 0.6 + pending row",
          abs(g["drive_level"] - 0.6) < 1e-9 and pend == 1,
          f"drive={g['drive_level']} pending={pend}")
    check("E3 pulse: no repeat", system.pulse(db_path=pe, now=noon)["status"] == "silent")
    f1 = system.fetch_outbox(db_path=pe)
    check("E4 outbox: fetch returns sent",
          f1["status"] == "sent" and f1["goal_id"] == r1["goal_id"], str(f1))
    check("E5 outbox: fetch empty after", system.fetch_outbox(db_path=pe)["status"] == "empty")
    llm.set_strong_backend(lambda p: "")
    conn = db.connect(pe)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('兜底目标', 0.9, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.commit()
    conn.close()
    r3 = system.pulse(db_path=pe, now=datetime(2026, 6, 1, 16, 0, 0))
    check("E6 pulse: empty opener -> silent no-write",
          r3 == {"status": "silent", "reason": "empty_opener"}, str(r3))
    conn = db.connect(pe)
    pend = conn.execute(
        "SELECT COUNT(*) FROM proactive_outbox WHERE status='pending'").fetchone()[0]
    g3 = conn.execute("SELECT drive_level FROM goals WHERE content='兜底目标'").fetchone()
    conn.close()
    check("E7 pulse: empty opener leaves outbox+drive untouched",
          pend == 0 and abs(g3["drive_level"] - 0.9) < 1e-9,
          f"pending={pend} drive={g3['drive_level']}")
    llm.set_strong_backend(fake_strong)

    # F 段走真实时钟：把静默时段拨到「现在+1 小时」的 1 分钟窗口，保证不在静默期
    qs = (datetime.now() + timedelta(minutes=61)).strftime("%H:%M")
    qe = (datetime.now() + timedelta(minutes=62)).strftime("%H:%M")
    system.adjust_param("pulse_quiet_start", qs, db_path=pe)
    system.adjust_param("pulse_quiet_end", qe, db_path=pe)

    # ---------- F. CLI ----------
    code, out = run_cli(["--db", str(pe), "goal", "list"])
    check("F1 cli: goal list", code == 0 and len(json.loads(out)) == 3,
          f"n={len(json.loads(out))}")
    code, out = run_cli(["--db", str(pe), "pulse"])
    check("F2a cli: pulse fires again", code == 0
          and json.loads(out)["status"] == "pulsed")
    code, out = run_cli(["--db", str(pe), "outbox", "fetch"])
    check("F2 cli: outbox fetch", code == 0 and json.loads(out)["status"] == "sent")
    code, out = run_cli(["--db", str(pe), "pulse"])
    check("F3 cli: pulse silent", code == 0 and json.loads(out)["status"] == "silent")

    # ---------- H. 阶段七：种子注入 / 内省 / 生长指标 ----------
    hdb = fresh("seed")
    llm.set_cheap_backend(lambda p: "")      # 空抽取 → 走种子注入路径
    s1 = consolidate.run_daily(do_dream=False, db_path=hdb)
    check("H1 seed: default seed after daily",
          seed.get_seed(db_path=hdb)["name"] == "大肥鱼"
          and len(seed.get_seed(db_path=hdb)["values"]) == 3,
          str(seed.get_seed(db_path=hdb)))
    selfs = memory.list_nodes(node_type="self", db_path=hdb)
    ints = memory.list_nodes(node_type="interest", db_path=hdb)
    check("H2 seed: injected 3 self + 3 interest",
          len(selfs) == 3 and len(ints) == 3, f"self={len(selfs)} interest={len(ints)}")
    check("H2b seed: injected flag", s1["seed"] == {"injected": True}, str(s1["seed"]))
    s2 = consolidate.run_daily(do_dream=False, db_path=hdb)
    check("H3 seed: second daily idempotent",
          s2["seed"] == {"injected": False}
          and len(memory.list_nodes(node_type="self", db_path=hdb)) == 3
          and len(memory.list_nodes(node_type="interest", db_path=hdb)) == 3,
          str(s2["seed"]))
    llm.set_cheap_backend(fake_cheap)        # 恢复

    ihdb = fresh("intro")
    memory.add_node("leaf", "他今天说了句算了", db_path=ihdb)
    llm.set_cheap_backend(fake_cheap_intro)
    r = consolidate._introspect(db_path=ihdb)
    check("H4 intro: persisted with content",
          r["skipped"] is False and isinstance(r["id"], int) and "算了" in r["content"],
          str(r))
    llm.set_cheap_backend(lambda p: "")
    r2 = consolidate._introspect(db_path=ihdb)
    conn = db.connect(ihdb)
    cnt = conn.execute("SELECT COUNT(*) FROM reflections").fetchone()[0]
    conn.close()
    check("H5 intro: empty -> skipped no write",
          r2["skipped"] is True and r2["id"] is None and cnt == 1, str(r2))
    llm.set_cheap_backend(fake_cheap)

    mdb = fresh("metrics")
    memory.add_node("self", "指标自我节点", db_path=mdb)
    m = consolidate._record_metrics(db_path=mdb)
    conn = db.connect(mdb)
    row = conn.execute("SELECT * FROM growth_metrics WHERE day=?",
                       (m["day"],)).fetchone()
    conn.close()
    check("H6 metrics: today row with self_node_count",
          row is not None and row["self_node_count"] == 1
          and m["self_node_count"] == 1, str(dict(row)) if row else "")

    # ---------- G. 阶段一~五回归（内联）----------
    pg = fresh("regress")
    for i in range(10):
        memory.add_node("leaf", f"回归条目{i}", db_path=pg)
    check("G1 phase1: recall <= 8", len(memory.recall("回归条目", db_path=pg)) <= 8)
    hk = hooks.create_hook("reflex", "回归钩子", db_path=pg)
    check("G2 phase2: hook fires",
          hooks.apply_hooks("回归钩子", db_path=pg)["triggered"] == [hk])
    s1 = affect.update_affect(arousal_delta=0.5, db_path=pg)
    s2 = affect.update_affect(arousal_delta=0.0, db_path=pg)
    check("G3 phase3: affect decay", 0.3 < s2["arousal"] < s1["arousal"])
    leaf = memory.add_node("leaf", "稳定回归叶", importance=0.8, db_path=pg)
    conn = db.connect(pg)
    for i in range(1, 5):
        conn.execute(
            "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (leaf, i, "稳定回归叶", "superseded" if i < 4 else "latest",
             "reconstruct", f"2026-01-0{i}T00:00:00"))
    conn.commit()
    conn.close()
    check("G4 phase4: promote",
          leaf in consolidate.promote_stable(db_path=pg)
          and memory.get_node(leaf, db_path=pg)["type"] == "branch")

    # ---------- 汇总 ----------
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    rate = passed / total * 100 if total else 0.0
    print(f"\n==== phase6 acceptance: {passed}/{total} passed ({rate:.1f}%) ====")
    llm.reset_backends()
    for p in BASE.glob("_test_p6_*"):
        p.unlink()
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
