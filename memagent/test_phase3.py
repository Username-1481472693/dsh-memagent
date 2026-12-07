"""阶段三验收测试（含阶段一/二回归）。

运行：python -m memagent.test_phase3
覆盖：情绪跨轮残留与衰减 / 任务切换残留与重置 / 输出参数变化 /
      低置信度模糊限定 / 阶段一回归 / 阶段二回归。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import affect, db, hooks, memory

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []


def fresh(name: str) -> Path:
    p = BASE / f"_test_p3_{name}.db"
    if p.exists():
        p.unlink()
    db.init_db(p)
    return p


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    suffix = f"  -> {detail}" if detail else ""
    print(("PASS " if cond else "FAIL ") + name + suffix)


def main() -> int:
    for p in BASE.glob("_test_p3_*.db"):
        p.unlink()

    # ---------- A. schema ----------
    p0 = fresh("schema")
    conn = db.connect(p0)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    check("A1 schema: affect tables",
          {"affect_state", "attention_focus", "attention_residue"} <= tables)
    check("A2 schema: phase1/2 tables",
          {"nodes", "edges", "turns", "hooks", "hook_trigger_log"} <= tables)

    # ---------- B. 验收1：情绪跨轮残留与衰减 ----------
    p1 = fresh("emotion")
    s0 = affect.get_state(db_path=p1)
    check("B1 default arousal 0.3", abs(s0["arousal"] - 0.3) < 1e-9, f"{s0['arousal']}")

    s1 = affect.update_affect(valence_delta=0.4, arousal_delta=0.5, db_path=p1)
    exp_v1, exp_a1 = 0.0 * 0.85 + 0.4, 0.3 * 0.85 + 0.5  # 0.4 / 0.755
    check("B2 turn1 decay+add formula",
          abs(s1["valence"] - exp_v1) < 1e-9 and abs(s1["arousal"] - exp_a1) < 1e-9,
          f"v={s1['valence']} a={s1['arousal']}")

    s2 = affect.update_affect(valence_delta=0.0, arousal_delta=0.0, db_path=p1)
    exp_v2, exp_a2 = exp_v1 * 0.85, exp_a1 * 0.85  # 0.34 / 0.64175
    check("B3 turn2 decay formula",
          abs(s2["valence"] - exp_v2) < 1e-9 and abs(s2["arousal"] - exp_a2) < 1e-9,
          f"v={s2['valence']} a={s2['arousal']}")
    check("B4 cross-turn residual decreasing",
          0.3 < s2["arousal"] < s1["arousal"], f"s1={s1['arousal']} s2={s2['arousal']}")

    conn = db.connect(p1)
    rows = conn.execute("SELECT COUNT(*) FROM affect_state").fetchone()[0]
    latest = conn.execute("SELECT arousal FROM affect_state ORDER BY id DESC LIMIT 1").fetchone()[0]
    conn.close()
    check("B5 affect_state persisted",
          rows == 2 and abs(latest - exp_a2) < 1e-9, f"rows={rows}")

    # ---------- C. 验收2：任务切换残留与重置 ----------
    p2 = fresh("residue")
    nid = memory.add_node("leaf", "残留测试节点", db_path=p2)
    base = [it for it in memory.recall("残留测试节点", db_path=p2) if it["id"] == nid][0]["score"]

    affect.note_focus([nid], db_path=p2)
    now = datetime(2026, 1, 1, 12, 0, 0)
    res = affect.on_task_switch(now=now, db_path=p2)
    act = affect.active_residue(now=now + timedelta(minutes=1), db_path=p2)
    check("C1 residue created boost 1.5",
          any(r["node_id"] == nid and abs(r["boost"] - 1.5) < 1e-9 for r in res)
          and act.get(nid) == 1.5, str(res))

    boosted = [it for it in memory.recall("残留测试节点", boost_map=act, db_path=p2)
               if it["id"] == nid][0]
    check("C2 boosted score > base",
          boosted["score"] > base and boosted.get("boosted") is True,
          f"base={base} boosted={boosted['score']}")

    act2 = affect.active_residue(now=now + timedelta(minutes=11), db_path=p2)
    check("C3 residue expired after 10min", nid not in act2, str(act2))

    reset = affect.reset_residue(now=now + timedelta(minutes=11), db_path=p2)
    check("C4 reset_residue removes rows", reset >= 1, f"reset={reset}")

    after = [it for it in memory.recall("残留测试节点", boost_map={}, db_path=p2)
             if it["id"] == nid][0]
    check("C5 score falls back after reset",
          abs(after["score"] - base) < 1e-3 and not after.get("boosted"),
          f"after={after['score']}")

    # ---------- D. 验收3：输出参数随情绪/负载变化 ----------
    high = {"valence": 0.0, "arousal": 0.8, "parallel_tasks": 1, "context_occupancy": 0.0}
    low = {"valence": -0.5, "arousal": 0.2, "parallel_tasks": 2, "context_occupancy": 0.9}
    o_high = affect.modulate_output(high, {}, low_confidence=False)
    o_low = affect.modulate_output(low, {}, low_confidence=False)
    check("D1 high arousal -> urgent/high-direct/low-detail",
          o_high["tone"] == "紧迫" and o_high["directness"] == "高"
          and o_high["detail_level"] == "低", str(o_high))
    check("D2 low valence/high load -> low mood/low-verbosity",
          o_low["tone"] == "低落" and o_low["verbosity"] == "低", str(o_low))
    check("D3 tone/verbosity/directness differ",
          o_high["tone"] != o_low["tone"]
          and o_high["verbosity"] != o_low["verbosity"]
          and o_high["directness"] != o_low["directness"],
          f"high={o_high} low={o_low}")

    # ---------- E. 验收4：低置信度模糊限定 ----------
    p5 = fresh("lowconf")
    low_node = memory.add_node("leaf", "低置信测试节点", confidence=0.2, db_path=p5)
    high_node = memory.add_node("leaf", "低置信测试节点高", confidence=0.9, db_path=p5)
    res5 = memory.recall_with_affect("低置信测试节点", valence_delta=0.0,
                                     arousal_delta=0.0, db_path=p5)
    low_items = [it for it in res5["memory"] if it["id"] == low_node and it["source"] == "node"]
    high_items = [it for it in res5["memory"] if it["id"] == high_node and it["source"] == "node"]
    check("E1 low-confidence node flagged",
          bool(low_items) and low_items[0].get("low_confidence") is True, str(low_items))
    check("E2 high-confidence node not flagged",
          bool(high_items) and not high_items[0].get("low_confidence"), str(high_items))
    check("E3 qualifier non-empty",
          res5["low_confidence"] is True
          and res5["qualifier"] == affect.LOW_CONFIDENCE_QUALIFIER, res5["qualifier"])

    # ---------- F. 阶段一回归 ----------
    p6 = fresh("regress1")
    n = memory.add_node("leaf", "回归记忆节点", db_path=p6)
    hit = [it for it in memory.recall("回归记忆节点", db_path=p6) if it["id"] == n]
    check("F1 phase1 recall works", len(hit) == 1, f"hits={len(hit)}")
    memory.write_turn("s", "原始turn", db_path=p6)
    got = memory.consume_buffer(db_path=p6)
    check("F2 phase1 consume_buffer works", len(got) == 1, f"n={len(got)}")

    # ---------- G. 阶段二回归 ----------
    p7 = fresh("regress2")
    h = hooks.create_hook("reflex", "回归钩子", db_path=p7)
    r = hooks.apply_hooks("回归钩子", db_path=p7)
    check("G1 phase2 hook fires", r["triggered"] == [h], str(r["triggered"]))
    nd = memory.add_node("leaf", "负向回归节点", db_path=p7)
    rr = memory.recall("负向回归节点",
                       suppressions=[{"target_id": nd, "factor": 0.3}], db_path=p7)
    item = [it for it in rr if it["id"] == nd and it["source"] == "node"]
    check("G2 phase2 negative suppression works",
          bool(item) and item[0].get("suppressed") is True, str(item))

    # ---------- 汇总 ----------
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    rate = passed / total * 100 if total else 0.0
    print(f"\n==== phase3 acceptance: {passed}/{total} passed ({rate:.1f}%) ====")
    for p in BASE.glob("_test_p3_*.db"):
        p.unlink()
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
