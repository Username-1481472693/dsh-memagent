"""阶段二验收测试（含阶段一回归）。

运行：python -m memagent.test_phase2
覆盖：阶段一回归 / 迁移 / 双钩子不误触发 / 优先级压制 / 冷却 / 单日上限 /
      负向降分 / 权重微调 / 升级 / 隐式候选 / 休眠，并断言 hook_trigger_log 落库。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import db, hooks, memory

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []


def fresh(name: str) -> Path:
    p = BASE / f"_test_p2_{name}.db"
    if p.exists():
        p.unlink()
    db.init_db(p)
    return p


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    suffix = f"  -> {detail}" if detail else ""
    print(("PASS " if cond else "FAIL ") + name + suffix)


def count_log(db_path, outcome: str, reason: str | None = None) -> int:
    conn = db.connect(db_path)
    try:
        if reason is None:
            return conn.execute(
                "SELECT COUNT(*) FROM hook_trigger_log WHERE outcome=?", (outcome,)
            ).fetchone()[0]
        return conn.execute(
            "SELECT COUNT(*) FROM hook_trigger_log WHERE outcome=? AND reason=?",
            (outcome, reason)).fetchone()[0]
    finally:
        conn.close()


def main() -> int:
    for p in BASE.glob("_test_p2_*.db"):
        p.unlink()

    # ---------- A. 阶段一回归（无钩子）----------
    p1 = fresh("regress")
    memory.set_root(db_path=p1)
    nid = memory.add_node("leaf", "我养了一只叫大黄的猫，它很亲人", db_path=p1)
    items = memory.recall("大黄的猫", db_path=p1)
    hit = [it for it in items if it["source"] == "node" and it["id"] == nid]
    check("A1 regression: cross-session recall", len(hit) == 1, f"hits={len(hit)}")

    memory.write_turn("s1", "今天天气不错", db_path=p1)
    memory.write_turn("s1", "下午要开会", db_path=p1)
    first = memory.consume_buffer(db_path=p1)
    second = memory.consume_buffer(db_path=p1)
    check("A2 regression: consume_buffer first", len(first) == 2, f"n={len(first)}")
    check("A3 regression: consume_buffer second empty", len(second) == 0, f"n={len(second)}")

    for i in range(12):
        memory.add_node("leaf", f"关于项目进展的备忘条目 {i}", db_path=p1)
    many = memory.recall("项目进展", db_path=p1)
    check("A4 regression: recall <= 8", len(many) <= 8, f"n={len(many)}")

    memory.write_turn("s2", "原始消息ABC", db_path=p1)
    conn = db.connect(p1)
    row = conn.execute(
        "SELECT user_msg, assistant_msg FROM turns WHERE session_id='s2'").fetchone()
    conn.close()
    check("A5 regression: write raw only",
          row is not None and row["user_msg"] == "原始消息ABC" and row["assistant_msg"] is None)

    conn = db.connect(p1)
    row = conn.execute(
        "SELECT access_count, last_access, retention FROM nodes WHERE id=?", (nid,)).fetchone()
    conn.close()
    check("A6 regression: recall write-back",
          row["access_count"] >= 1 and row["last_access"] is not None
          and 0.0 < row["retention"] <= 1.0,
          f"acc={row['access_count']}, ret={row['retention']:.4f}")

    r0 = memory.recall_with_hooks("项目进展", db_path=p1)
    check("A7 regression: recall_with_hooks no hooks",
          len(r0["memory"]) <= 8 and r0["injections"] == [] and r0["suppressions"] == [],
          f"mem={len(r0['memory'])}")

    # ---------- B. 迁移补列 ----------
    pm = BASE / "_test_p2_mig.db"
    if pm.exists():
        pm.unlink()
    c = sqlite3.connect(str(pm))
    c.execute(
        "CREATE TABLE hooks (id INTEGER PRIMARY KEY AUTOINCREMENT, hook_type TEXT, "
        "pattern TEXT, action TEXT, weight REAL, status TEXT, recall_radius REAL, "
        "cooldown_minutes INTEGER, last_triggered_at TEXT, trigger_count INTEGER, "
        "adopted_count INTEGER, expires_at TEXT, created_at TEXT, observation_period TEXT)")
    c.execute("INSERT INTO hooks(hook_type, pattern, weight, status, created_at) "
              "VALUES ('reflex','x',1.0,'active','2026-11-08T00:00:00')")
    c.commit()
    c.close()
    db.init_db(pm)
    cc = db.connect(pm)
    cols = {r[1] for r in cc.execute("PRAGMA table_info(hooks)")}
    cc.close()
    check("B1 migration: old db adds columns",
          {"hint", "target_id", "parent_id", "ignored_count", "is_implicit", "enabled"} <= cols)

    # ---------- C. 双钩子不误触发（验收1）----------
    p2 = fresh("two")
    h1 = hooks.create_hook("temp_intent", "开会", hint="记得开会", db_path=p2)
    h2 = hooks.create_hook("reflex", "健身", hint="去健身", db_path=p2)
    t1 = hooks.apply_hooks("下午要开会", db_path=p2)
    t2 = hooks.apply_hooks("今天去健身", db_path=p2)
    t3 = hooks.apply_hooks("天气不错", db_path=p2)
    check("C1 accept1: hookA fires on meeting", t1["triggered"] == [h1], str(t1["triggered"]))
    check("C2 accept1: hookB fires on gym", t2["triggered"] == [h2], str(t2["triggered"]))
    check("C3 accept1: unrelated no false trigger", t3["triggered"] == [], str(t3["triggered"]))

    # ---------- D. 优先级 + priority 压制日志（验收2）----------
    p3 = fresh("prio")
    hooks.create_hook("context_anchor", "项目", hint="anchor", recall_radius=3, db_path=p3)
    hooks.create_hook("temp_intent", "项目", hint="temp", db_path=p3)
    hooks.create_hook("reflex", "项目", hint="reflex", db_path=p3)
    r3 = hooks.apply_hooks("讨论项目进度", db_path=p3)
    check("D1 accept2: priority picks temp_intent",
          [x["hook_type"] for x in r3["injections"]] == ["temp_intent"], str(r3["injections"]))
    check("D2 accept2: 2 hooks suppressed", len(r3["suppressed_log"]) == 2, str(r3["suppressed_log"]))
    check("D3 accept2: priority log persisted", count_log(p3, "suppressed", "priority") == 2,
          f"rows={count_log(p3, 'suppressed', 'priority')}")

    # ---------- E. 冷却 ----------
    pcd = fresh("cooldown")
    hooks.create_hook("reflex", "冷却测试", cooldown_minutes=30, db_path=pcd)
    n1 = datetime(2026, 1, 1, 12, 0, 0)
    q1 = hooks.apply_hooks("冷却测试", now=n1, db_path=pcd)
    q2 = hooks.apply_hooks("冷却测试", now=n1 + timedelta(minutes=10), db_path=pcd)
    check("E1 cooldown: first fires", len(q1["triggered"]) == 1, str(q1["triggered"]))
    check("E2 cooldown: second blocked",
          q2["triggered"] == [] and any(x["reason"] == "cooldown" for x in q2["suppressed_log"]),
          str(q2["suppressed_log"]))
    check("E3 cooldown: cooldown log persisted", count_log(pcd, "suppressed", "cooldown") == 1,
          f"rows={count_log(pcd, 'suppressed', 'cooldown')}")

    # ---------- F. 单日上限 + daily_cap 日志 ----------
    p4 = fresh("cap")
    for i in range(5):
        hooks.create_hook("reflex", f"pat{i}", db_path=p4)
    raised = False
    try:
        hooks.create_hook("reflex", "pat5", db_path=p4)
    except hooks.DailyCapExceeded:
        raised = True
    check("F1 cap: 6th raises DailyCapExceeded", raised)
    check("F2 cap: daily_cap log persisted", count_log(p4, "suppressed", "daily_cap") == 1,
          f"rows={count_log(p4, 'suppressed', 'daily_cap')}")

    # ---------- G. 负向降分（验收4）----------
    p5 = fresh("neg")
    a = memory.add_node("leaf", "记忆测试节点甲", db_path=p5)
    b = memory.add_node("leaf", "记忆测试节点乙", db_path=p5)
    hooks.create_hook("negative", "记忆测试节点", target_id=a, db_path=p5)
    r5 = memory.recall_with_hooks("记忆测试节点", db_path=p5)
    items5 = {it["id"]: it for it in r5["memory"]}
    sa, sb = items5.get(a), items5.get(b)
    ok5 = sa is not None and sb is not None
    check("G1 accept4: both nodes recalled", ok5, str(sorted(items5)))
    check("G2 accept4: suppressed A score < B",
          ok5 and sa["score"] < sb["score"],
          f"A={sa['score'] if sa else None} B={sb['score'] if sb else None}")
    check("G3 accept4: A annotated suppressed 0.3",
          ok5 and sa.get("suppressed") is True and abs(sa.get("suppressed_factor", 0) - 0.3) < 1e-9,
          str({k: sa.get(k) for k in ("suppressed", "suppressed_factor")}) if sa else "")
    check("G4 accept4: suppression from apply_hooks",
          any(s["target_id"] == a for s in r5["suppressions"]), str(r5["suppressions"]))

    # ---------- H. 权重微调（验收3）----------
    p6 = fresh("fb")
    h6 = hooks.create_hook("reflex", "反馈", weight=0.5, db_path=p6)
    w1 = hooks.record_feedback(h6, True, db_path=p6)["weight"]
    w2 = hooks.record_feedback(h6, False, db_path=p6)["weight"]
    check("H1 accept3: adopted +0.05", abs(w1 - 0.55) < 1e-9, f"{w1}")
    check("H2 accept3: ignored -0.05", abs(w2 - 0.50) < 1e-9, f"{w2}")

    # ---------- I. 升级 temp->reflex ----------
    p7 = fresh("up")
    h7 = hooks.create_hook("temp_intent", "升级", db_path=p7)
    conn = db.connect(p7)
    conn.execute("UPDATE hooks SET trigger_count=3 WHERE id=?", (h7,))
    conn.commit()
    conn.close()
    newid = hooks.maybe_upgrade_temp_intent(h7, db_path=p7)
    check("I1 upgrade: creates reflex", newid is not None)
    st = hooks.list_hooks(hook_type="temp_intent", db_path=p7)[0]["status"]
    check("I2 upgrade: temp archived", st == "upgraded", st)

    # ---------- J. 隐式候选 ----------
    p8 = fresh("implicit")
    hooks.create_implicit_candidate("reflex", "隐式候选", hint="x", db_path=p8)
    row = hooks.list_hooks(db_path=p8)[0]
    check("J1 implicit: weight 0.3", abs(row["weight"] - 0.3) < 1e-9, f"{row['weight']}")
    check("J2 implicit: disabled by default",
          row["enabled"] == 0 and row["is_implicit"] == 1, f"enabled={row['enabled']}")
    r8 = hooks.apply_hooks("隐式候选", db_path=p8)
    check("J3 implicit: disabled not triggered", r8["triggered"] == [], str(r8["triggered"]))

    # ---------- K. 休眠降权 ----------
    p9 = fresh("sleep")
    hs = hooks.create_hook("reflex", "休眠", weight=0.15, db_path=p9)
    conn = db.connect(p9)
    conn.execute(
        "UPDATE hooks SET created_at='2026-01-01T00:00:00', "
        "last_triggered_at='2026-01-01T00:00:00' WHERE id=?", (hs,))
    conn.commit()
    conn.close()
    slept = hooks.decay_and_sleep(now=datetime(2026, 11, 8, 12, 0, 0), db_path=p9)
    row = hooks.list_hooks(db_path=p9)[0]
    check("K1 sleep: long idle -> dormant", hs in slept and row["status"] == "dormant",
          f"slept={slept}, status={row['status']}")

    # ---------- 汇总 ----------
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    rate = passed / total * 100 if total else 0.0
    print(f"\n==== phase2 acceptance: {passed}/{total} passed ({rate:.1f}%) ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
