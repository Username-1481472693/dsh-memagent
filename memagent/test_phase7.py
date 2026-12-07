"""阶段七验收测试：阶段四「查漏补缺」的回归保护。

覆盖内容（对应阶段四修复清单）：
- CLI 鲁棒性：空库自动建库、--db 任意位置、错误 JSON 信封、非法参数拒绝
- 导入导出：新库 import 可用、参数导入写调节日志
- 参数回滚链：连续回滚不震荡、可退回出厂默认
- 版本链：merge / root_revise 落版本
- 树生长：write_tree 新叶挂边、簇拉取可见
- 选择性失真重构标记：高置信不标记、低置信标记
- 目标池：done/abandoned 永不复活、超限只覆盖未完成目标
- 每日整理：往日 turn 兜底、冷节点 retention 批量衰减、残留清理、
  临时意图判定/升级接线
- 安全阀：forget 保护铁壁、trigger 拒绝停用钩子、feedback 闭环

运行：python -m memagent.test_phase7
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import affect, consolidate, db, hooks, llm, memory, system
from memagent import __main__ as cli

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []

_JUDGE_ANSWER = ""  # 临时意图判定假后端返回值（KEEP/DROP/空）


def fresh(name: str) -> Path:
    p = BASE / f"_test_p7_{name}.db"
    if p.exists():
        p.unlink()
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
    global _JUDGE_ANSWER
    if "是否值得长期记忆" in prompt:
        return '{"action": "keep"}'
    if "抽取值得长期记忆" in prompt:
        return json.dumps([
            {"content": "今天他叹气了，我有点在意", "importance": 0.8,
             "emotion_arousal": 0.5, "confidence": 0.7},
        ], ensure_ascii=False)
    if "合并成一条" in prompt:
        return "主题内容甲（补充：他叹气了）"
    if "只回答 KEEP 或 DROP" in prompt:
        return _JUDGE_ANSWER
    return ""


def fake_strong(prompt):
    if "叙事修订者" in prompt:
        return "（自传体根：内容待填充）修订后的叙事"
    if "判断以下目标是否已完成" in prompt:
        return '{"done": [2]}'
    if "生成 1~2 个值得追踪的新目标" in prompt:
        return json.dumps([{"content": "我想弄清他为什么今天叹气", "drive_level": 0.6}],
                          ensure_ascii=False)
    return ""


def main() -> int:
    llm.set_cheap_backend(fake_cheap)
    llm.set_strong_backend(fake_strong)
    for p in BASE.glob("_test_p7_*"):
        p.unlink()

    # ---------- A. CLI 鲁棒性 ----------
    pa = fresh("cli")
    code, out = run_cli(["--db", str(pa), "recall", "测试"])
    check("A1 auto-init: recall on fresh db",
          code == 0 and isinstance(json.loads(out), list), f"code={code}")
    code, out = run_cli(["turn", "--query", "测试", "--db", str(pa)])
    check("A2 --db after subcommand", code == 0 and "memories" in json.loads(out),
          f"code={code} out={out[:80]}")
    code, out = run_cli(["--db", str(pa), "hook", "create", "--type", "bogus",
                         "--pattern", "x"])
    check("A3 hook create invalid type -> JSON error",
          code == 1 and json.loads(out).get("error"), f"code={code}")
    code, out = run_cli(["--db", str(pa), "hook", "approve", "999"])
    check("A4 hook approve missing -> JSON error",
          code == 1 and json.loads(out).get("error"), f"code={code}")
    code, out = run_cli(["--db", str(pa), "params", "set", "seed", "{bad json"])
    check("A5 params set seed invalid -> JSON error",
          code == 1 and "JSON" in json.loads(out).get("error", ""), f"code={code}")
    code, out = run_cli(["--db", str(pa), "params", "set", "match_threshold", "5.0"])
    check("A6 params set out of range -> JSON error",
          code == 1 and "0.0~1.0" in json.loads(out).get("error", ""), f"code={code}")
    code, out = run_cli(["--db", str(pa), "import", str(BASE / "_nope.json")])
    check("A7 import missing file -> JSON error",
          code == 1 and json.loads(out).get("error"), f"code={code}")
    code, out = run_cli(["--db", str(pa), "node", "show", "99999"])
    check("A8 node show missing -> exit 1", code == 1, f"code={code}")
    hx = hooks.create_hook("reflex", "反馈钩子", weight=0.3, db_path=pa)
    code, out = run_cli(["--db", str(pa), "hook", "feedback", str(hx)])
    check("A9 hook feedback needs flag -> exit 1", code == 1, f"code={code}")
    before = hooks.list_hooks(hook_type="reflex", db_path=pa)[0]["weight"]
    code, out = run_cli(["--db", str(pa), "hook", "feedback", str(hx), "--adopted"])
    after = hooks.list_hooks(hook_type="reflex", db_path=pa)[0]
    check("A10 hook feedback --adopted bumps weight",
          code == 0 and after["weight"] > before and after["adopted_count"] == 1,
          f"w={after['weight']}")
    hooks.set_enabled(hx, False, db_path=pa)
    err = False
    try:
        system.trigger_hook(hx, db_path=pa)
    except ValueError:
        err = True
    check("A11 trigger rejects disabled hook", err)

    # ---------- B. 导入导出 ----------
    pb = fresh("exim")
    db.init_db(pb)
    memory.set_root(db_path=pb)
    nid = memory.add_node("leaf", "导出节点甲", db_path=pb)
    system.adjust_param("match_threshold", "0.6", db_path=pb)
    snapfile = BASE / "_test_p7_snap.json"
    system.export_snapshot(scope=["hooks", "tree", "params"], out=snapfile,
                           db_path=pb)
    pb2 = fresh("exim2")
    stats = system.import_snapshot(snapfile, mode="merge", db_path=pb2)
    check("B1 import merge into fresh db",
          stats["nodes"] >= 2 and memory.get_node(nid, db_path=pb2) is not None,
          str(stats))
    pb3 = fresh("exim3")
    system.adjust_param("match_threshold", "0.7", db_path=pb3)
    stats = system.import_snapshot(snapfile, mode="replace", db_path=pb3)
    hist = system.param_history(key="match_threshold", db_path=pb3)
    check("B2 import replace + param history written",
          stats["nodes"] >= 2 and any(r["source"] == "import" for r in hist),
          str(stats))
    snapfile.unlink()

    # ---------- C. 参数回滚链 ----------
    pc = fresh("rollback")
    for v in ("0.5", "0.7", "0.9"):
        system.adjust_param("match_threshold", v, db_path=pc)
    r1 = system.rollback_param("match_threshold", db_path=pc)
    r2 = system.rollback_param("match_threshold", db_path=pc)
    r3 = system.rollback_param("match_threshold", db_path=pc)
    check("C1 rollback chain: .9 -> .7 -> .5 -> .5",
          r1["new_value"] == "0.7" and r2["new_value"] == "0.5"
          and r3["new_value"] == "0.5",
          f"{r1['new_value']},{r2['new_value']},{r3['new_value']}")

    # ---------- D. 版本链：merge / root_revise ----------
    pd = fresh("versions")
    entry = {"content": "主题内容甲", "importance": 0.8, "emotion_arousal": 0.5,
             "confidence": 0.7, "self": False, "is_self": False, "self_kind": "self"}
    wt1 = consolidate.write_tree([dict(entry)], db_path=pd)
    wt2 = consolidate.write_tree([dict(entry)], db_path=pd)
    leaf = wt1["created_ids"][0]
    versions = consolidate.get_versions(leaf, db_path=pd)
    check("D1 merge: version chain written",
          len(wt2["merged_ids"]) == 1 and len(versions) == 2
          and versions[-1]["reason"] == "merge", str(versions))
    root_id = memory.set_root(db_path=pd)
    assert consolidate.revise_root(["新自我认知"], db_path=pd)
    rv = consolidate.get_versions(root_id, db_path=pd)
    check("D2 root_revise: version chain written",
          len(rv) >= 1 and rv[-1]["reason"] == "root_revise",
          str([(v["reason"], v["status"]) for v in rv]))

    # ---------- E. 树生长 + 选择性重构标记 ----------
    pe = fresh("tree")
    wt = consolidate.write_tree([dict(entry)], db_path=pe)
    leaf = wt["created_ids"][0]
    conn = db.connect(pe)
    edge_n = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE edge_type='tree' AND target_id=?",
        (leaf,)).fetchone()[0]
    root_id = memory.set_root(db_path=pe)
    conn.close()
    cluster = memory.pull_cluster(root_id, radius=2, db_path=pe)
    check("E1 write_tree: new leaf attached + cluster visible",
          edge_n == 1 and leaf in [c["id"] for c in cluster],
          f"edges={edge_n} cluster={[c['id'] for c in cluster]}")
    hi = memory.add_node("leaf", "高置信节点", confidence=0.9, db_path=pe)
    lo = memory.add_node("leaf", "低置信节点", confidence=0.2, db_path=pe)
    memory.recall("高置信节点", db_path=pe)
    memory.recall("低置信节点", db_path=pe)
    check("E2 selective pending flag",
          memory.get_node(hi, db_path=pe)["pending_reconstruct"] == 0
          and memory.get_node(lo, db_path=pe)["pending_reconstruct"] == 1)

    # ---------- F. 目标池：不复活 + 只覆盖未完成 ----------
    pf = fresh("goalcap")
    conn = db.connect(pf)
    for i in range(10):
        conn.execute("INSERT INTO goals(content, drive_level, status, created_at, "
                     "updated_at) VALUES (?, 0.5, 'active', '2026-01-01T00:00:00', "
                     "'2026-01-01T00:00:00')", (f"目标{i}",))
    conn.commit()
    conn.close()
    res = consolidate.evaluate_goals(db_path=pf)
    conn = db.connect(pf)
    g1 = dict(conn.execute("SELECT * FROM goals WHERE id=1").fetchone())
    g2 = dict(conn.execute("SELECT * FROM goals WHERE id=2").fetchone())
    total = conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0]
    conn.close()
    check("F1 goal overflow: done untouched, lowest active overwritten",
          res["overwritten"] == [1] and g2["status"] == "done"
          and g1["content"] == "我想弄清他为什么今天叹气" and total == 10,
          str(res))

    # ---------- G. 每日整理兜底 / 衰减 / 残留 / 钩子卫生 ----------
    pg = fresh("daily")
    stale_day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    stale_ts = f"{stale_day}T10:00:00"
    memory.write_turn("s", "两天前他叹气了", timestamp=stale_ts, db_path=pg)
    summary = consolidate.run_daily(do_dream=False, db_path=pg)
    check("G1 daily: stale day backfilled + consumed",
          stale_day in summary.get("backfilled_days", [])
          and memory.consume_buffer(stale_day, db_path=pg) == [],
          str(summary.get("backfilled_days")))
    old = memory.add_node("leaf", "久未访问节点", db_path=pg)
    conn = db.connect(pg)
    conn.execute("UPDATE nodes SET last_access=? WHERE id=?",
                 ((datetime.now() - timedelta(days=100)).isoformat(timespec="seconds"),
                  old))
    conn.execute("INSERT INTO attention_residue(node_id, boost, expires_at, created_at) "
                 "VALUES (?, 1.5, '2020-01-01T00:00:00', '2020-01-01T00:00:00')", (old,))
    conn.commit()
    conn.close()
    refreshed = memory.refresh_retention(db_path=pg)
    check("G2 retention refresh decays cold node",
          refreshed >= 1 and memory.get_node(old, db_path=pg)["retention"] < 0.5,
          f"ret={memory.get_node(old, db_path=pg)['retention']}")
    summary2 = consolidate.run_daily(do_dream=False, db_path=pg)
    conn = db.connect(pg)
    residue_n = conn.execute("SELECT COUNT(*) FROM attention_residue").fetchone()[0]
    conn.close()
    check("G3 daily clears expired residue",
          summary2.get("residue_cleared", 0) >= 1 and residue_n == 0, str(summary2.get("residue_cleared")))

    ph = fresh("hygiene")
    tid = hooks.create_hook("temp_intent", "意图钩子甲", db_path=ph)
    conn = db.connect(ph)
    conn.execute("UPDATE hooks SET trigger_count=? WHERE id=?",
                 (hooks.UPGRADE_MIN_TRIGGER_COUNT, tid))
    conn.commit()
    conn.close()
    global _JUDGE_ANSWER
    _JUDGE_ANSWER = ""  # stub/空 → 保守保留
    hy = consolidate._hooks_hygiene(None, ph)
    rows = hooks.list_hooks(db_path=ph)
    by_id = {r["id"]: r for r in rows}
    upgraded = hy.get("upgraded", [])
    check("G4 hygiene: temp_intent kept + upgraded with parent_id",
          bool(upgraded) and by_id[upgraded[0]["temp"]]["status"] == "upgraded"
          and by_id[upgraded[0]["reflex"]]["parent_id"] == upgraded[0]["temp"],
          str(hy))
    tid2 = hooks.create_hook("temp_intent", "意图钩子乙", db_path=ph)
    _JUDGE_ANSWER = "DROP"
    hy2 = consolidate._hooks_hygiene(None, ph)
    dropped = hooks.list_hooks(hook_type="temp_intent", db_path=ph)
    check("G5 hygiene: judge DROP disables temp_intent",
          tid2 in hy2["judged"]["dropped"]
          and all(r["enabled"] == 0 for r in dropped if r["id"] == tid2),
          str(hy2["judged"]))
    _JUDGE_ANSWER = ""

    # ---------- H. 安全阀 ----------
    ph2 = fresh("protect")
    root_id = memory.set_root(db_path=ph2)
    err = False
    try:
        memory.forget(root_id, db_path=ph2)
    except ValueError:
        err = True
    check("H1 forget: root protected", err and
          memory.get_node(root_id, db_path=ph2)["status"] == "active")

    llm.reset_backends()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print(f"\n==== phase7 acceptance: {passed}/{total} passed "
          f"({passed / total * 100:.1f}%) ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
