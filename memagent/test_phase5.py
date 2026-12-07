"""阶段五验收测试（8 项验收 + 阶段一~四回归）。

运行：python -m memagent.test_phase5
模型调用统一注入确定性假后端（本套件本身不依赖模型，仅兜底防网络）。
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import affect, consolidate, db, hooks, llm, memory, system
from memagent import __main__ as cli

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []


def fresh(name: str) -> Path:
    p = BASE / f"_test_p5_{name}.db"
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


def main() -> int:
    llm.set_cheap_backend(lambda p: "")
    llm.set_strong_backend(lambda p: "")
    for p in BASE.glob("_test_p5_*"):
        p.unlink()

    # ---------- A. 验收1：查看 ----------
    pa = fresh("view")
    nid = memory.add_node("leaf", "查看测试节点", importance=0.8, db_path=pa)
    hx = hooks.create_hook("reflex", "查看测试钩子", cooldown_minutes=0, db_path=pa)
    hooks.apply_hooks("查看测试钩子", db_path=pa)
    code, out = run_cli(["--db", str(pa), "hooks"])
    data = json.loads(out)
    check("A1 view: hooks list",
          code == 0 and any(h["pattern"] == "查看测试钩子" and h["trigger_count"] == 1
                            and h["last_triggered_at"] for h in data), out[:100])
    conn = db.connect(pa)
    conn.execute(
        "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
        "created_at) VALUES (?,?,?,?,?,?)",
        (nid, 1, "查看测试节点", "latest", "initial", "2026-01-01T00:00:00"))
    conn.commit()
    conn.close()
    code, out = run_cli(["--db", str(pa), "node", "show", str(nid), "--versions"])
    data = json.loads(out)
    check("A2 view: node show --versions",
          code == 0 and data["node"]["protect_level"] == 3 and len(data["versions"]) == 1,
          out[:120])
    code, out = run_cli(["--db", str(pa), "logs", "--hook", str(hx)])
    check("A3 view: trigger logs", code == 0 and any(
        x["outcome"] == "triggered" for x in json.loads(out)), out[:120])
    code, out = run_cli(["--db", str(pa), "affect"])
    check("A4 view: affect history", code == 0 and isinstance(json.loads(out), list))

    # ---------- B. 验收1：手动操作 ----------
    pb = fresh("ops")
    h1 = hooks.create_hook("reflex", "手动操作钩子", cooldown_minutes=0, db_path=pb)
    hooks.set_enabled(h1, False, db_path=pb)
    t = hooks.apply_hooks("手动操作钩子", db_path=pb)
    check("B1 manual: disable blocks", t["triggered"] == [], str(t["triggered"]))
    hooks.set_enabled(h1, True, db_path=pb)
    check("B2 manual: enable restores",
          hooks.apply_hooks("手动操作钩子", db_path=pb)["triggered"] == [h1])
    w = system.set_hook_weight(h1, 0.7, db_path=pb)
    check("B3 manual: weight set", abs(w["weight"] - 0.7) < 1e-9, f"w={w['weight']}")
    x = system.set_hook_expires(h1, "2099-01-01T00:00:00", db_path=pb)
    check("B4 manual: expires set", x["expires_at"] == "2099-01-01T00:00:00",
          x["expires_at"])
    hooks.set_enabled(h1, False, db_path=pb)
    err = False
    try:
        system.trigger_hook(h1, "手动情境", db_path=pb)
    except ValueError:
        err = True
    check("B5 manual: trigger rejects disabled", err)
    hooks.set_enabled(h1, True, db_path=pb)
    mt = system.trigger_hook(h1, "手动情境", db_path=pb)
    check("B5b manual: trigger bypass (enabled)", mt["triggered"] == [h1],
          str(mt["triggered"]))
    conn = db.connect(pb)
    man = conn.execute(
        "SELECT COUNT(*) FROM hook_trigger_log WHERE hook_id=? AND reason='manual'",
        (h1,)).fetchone()[0]
    conn.close()
    check("B6 manual: trigger logged", man == 1, f"rows={man}")
    fn = memory.add_node("leaf", "手动遗忘节点", db_path=pb)
    memory.forget(fn, db_path=pb)
    check("B7 manual: forget", memory.get_node(fn, db_path=pb)["status"] == "suppressed")
    memory.unforget(fn, db_path=pb)
    check("B8 manual: unforget", memory.get_node(fn, db_path=pb)["status"] == "active")

    # ---------- C. 验收2：人工审核流 ----------
    pc = fresh("review")
    for i in range(5):
        hooks.create_hook("reflex", f"审核钩子{i}", db_path=pc)
    pending = []
    for i in range(2):
        try:
            hooks.create_hook("reflex", f"超限钩子{i}", db_path=pc)
        except hooks.DailyCapExceeded as e:
            pending.append(e.pending_hook_id)
    rows = hooks.list_hooks(status="pending_review", db_path=pc)
    check("C1 review: pending rows",
          len(pending) == 2 and len(rows) == 2 and all(r["enabled"] == 0 for r in rows),
          str(pending))
    ap = system.approve_hook(pending[0], db_path=pc)
    check("C2 review: approve active", ap["status"] == "active" and ap["enabled"] == 1)
    rj = system.reject_hook(pending[1], db_path=pc)
    check("C3 review: reject disabled", rj["status"] == "disabled" and rj["enabled"] == 0)
    conn = db.connect(pc)
    rev = conn.execute(
        "SELECT COUNT(*) FROM hook_trigger_log WHERE outcome='review'").fetchone()[0]
    conn.close()
    check("C4 review: logs written", rev == 2, f"rows={rev}")
    err = False
    try:
        system.approve_hook(pending[0], db_path=pc)
    except ValueError:
        err = True
    check("C5 review: non-pending raises", err)

    # ---------- D. 验收3：AI 调节日志 + 回滚 ----------
    pd = fresh("params")
    system.adjust_param("match_threshold", "0.7", reason="AI 调参", source="ai", db_path=pd)
    hist = system.param_history(key="match_threshold", db_path=pd)
    check("D1 adjust: ai log",
          len(hist) == 1 and hist[0]["source"] == "ai" and hist[0]["reason"] == "AI 调参"
          and hist[0]["old_value"] == "0.5" and hist[0]["new_value"] == "0.7",
          str([(h["source"], h["old_value"], h["new_value"]) for h in hist]))
    rb = system.rollback_param("match_threshold", db_path=pd)
    check("D2 rollback: restored", rb["new_value"] == "0.5", str(rb))
    hist2 = system.param_history(key="match_threshold", db_path=pd)
    check("D3 rollback: logged",
          len(hist2) == 2 and hist2[0]["source"] == "rollback"
          and hist2[0]["old_value"] == "0.7",
          str([(h["source"], h["old_value"], h["new_value"]) for h in hist2]))
    code, out = run_cli(["--db", str(pd), "params", "history", "match_threshold"])
    check("D4 cli: params history visible", code == 0 and len(json.loads(out)) == 2)

    # ---------- E. 验收4：回放 ----------
    pe = fresh("replay")
    root = memory.add_node("branch", "回放父节点", db_path=pe)
    child = memory.add_node("leaf", "回放子节点", db_path=pe)
    memory.add_edge(root, child, db_path=pe)
    conn = db.connect(pe)
    conn.execute(
        "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
        "created_at) VALUES (?,?,?,?,?,?)",
        (root, 1, "回放v1", "superseded", "initial", "2026-01-01T00:00:00"))
    conn.execute(
        "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
        "created_at) VALUES (?,?,?,?,?,?)",
        (root, 2, "回放v2", "latest", "reconstruct", "2026-01-02T00:00:00"))
    conn.execute("INSERT INTO node_events(node_id, event, detail, created_at) "
                 "VALUES (?,?,?,?)", (root, "forget", "", "2026-01-03T00:00:00"))
    conn.execute("INSERT INTO node_events(node_id, event, detail, created_at) "
                 "VALUES (?,?,?,?)", (child, "unforget", "", "2026-01-04T00:00:00"))
    conn.commit()
    conn.close()
    tl = system.timeline(root, db_path=pe)
    check("E1 replay: ordered timeline",
          len(tl) == 3 and tl[0]["version_no"] == 1 and tl[1]["version_no"] == 2
          and tl[2]["event"] == "forget",
          str([(x["kind"], x.get("version_no"), x.get("event")) for x in tl]))
    tl2 = system.timeline(root, subtree=True, db_path=pe)
    check("E2 replay: subtree",
          len(tl2) == 4 and any(x.get("event") == "unforget" for x in tl2),
          str([(x["kind"], x.get("event")) for x in tl2]))
    code, out = run_cli(["--db", str(pe), "replay", "node", str(root), "--subtree"])
    check("E3 replay: cli", code == 0 and len(json.loads(out)) == 4)

    # ---------- F. 验收5：导入导出 ----------
    pf = fresh("io")
    na = memory.add_node("branch", "快照节点甲", db_path=pf)
    nb = memory.add_node("leaf", "快照节点乙", db_path=pf)
    memory.add_edge(na, nb, db_path=pf)
    hooks.create_hook("context_anchor", "快照钩子", target_id=na, recall_radius=1, db_path=pf)
    system.adjust_param("cluster_radius", "2", reason="导出", source="manual", db_path=pf)
    f = BASE / "_test_p5_snap.json"
    if f.exists():
        f.unlink()
    snap = system.export_snapshot(scope=("hooks", "tree", "params"), out=str(f), db_path=pf)
    check("F1 io: export shape",
          "hooks" in snap and "nodes" in snap and "edges" in snap and "params" in snap
          and f.exists(), str(sorted(snap)))
    pg = fresh("io2")
    memory.add_node("leaf", "占位节点", db_path=pg)
    stats = system.import_snapshot(str(f), mode="merge", db_path=pg)
    check("F2 io: import stats",
          stats["nodes"] == 2 and stats["edges"] == 1 and stats["hooks"] == 1
          and stats["params"] == 1, str(stats))
    contents = {n["content"] for n in memory.list_nodes(db_path=pg)}
    check("F3 io: nodes equivalent", {"快照节点甲", "快照节点乙"} <= contents, str(contents))
    conn = db.connect(pg)
    rows = conn.execute(
        "SELECT s.content AS sc, t.content AS tc FROM edges e "
        "JOIN nodes s ON s.id=e.source_id JOIN nodes t ON t.id=e.target_id "
        "WHERE e.edge_type='tree'").fetchall()
    conn.close()
    check("F4 io: edge remapped",
          any(r["sc"] == "快照节点甲" and r["tc"] == "快照节点乙" for r in rows),
          str([(r["sc"], r["tc"]) for r in rows]))
    hrow = [h for h in hooks.list_hooks(db_path=pg) if h["pattern"] == "快照钩子"]
    check("F5 io: hook fields",
          len(hrow) == 1 and hrow[0]["hook_type"] == "context_anchor"
          and hrow[0]["recall_radius"] == 1, str(hrow))
    check("F6 io: hook target remapped",
          hrow[0]["target_id"] in [n["id"] for n in memory.list_nodes(db_path=pg)
                                   if n["content"] == "快照节点甲"],
          f"target={hrow[0]['target_id']}")
    check("F7 io: params equivalent",
          system.get_param("cluster_radius", db_path=pg) == "2")

    # ---------- G. 验收6：负向钩子误抑制解除 ----------
    ph = fresh("neg")
    nd = memory.add_node("leaf", "解除抑制节点", db_path=ph)
    neg = hooks.create_hook("negative", "解除抑制", target_id=nd, cooldown_minutes=0,
                            db_path=ph)
    r1 = memory.recall_with_hooks("解除抑制", db_path=ph)
    check("G1 neg: suppresses", any(s["target_id"] == nd for s in r1["suppressions"]),
          str(r1["suppressions"]))
    hooks.set_enabled(neg, False, db_path=ph)
    r2 = memory.recall_with_hooks("解除抑制", db_path=ph)
    check("G2 neg: disabled no suppression",
          not any(s["target_id"] == nd for s in r2["suppressions"]),
          str(r2["suppressions"]))

    # ---------- H. 验收7：触发日志补记 ----------
    pi = fresh("log")
    hk = hooks.create_hook("reflex", "日志补记钩子", cooldown_minutes=0, db_path=pi)
    memory.add_node("leaf", "日志补记内容", db_path=pi)
    res = memory.recall_with_hooks("日志补记", db_path=pi)
    conn = db.connect(pi)
    rec = conn.execute(
        "SELECT detail FROM hook_trigger_log WHERE hook_id=? AND outcome='recalled' "
        "ORDER BY id DESC LIMIT 1", (hk,)).fetchone()
    conn.close()
    check("H1 log: recalled content",
          res["triggers"] == [hk] and rec is not None and "日志补记内容" in rec["detail"],
          rec["detail"] if rec else "")
    hooks.record_feedback(hk, True, db_path=pi)
    hooks.record_feedback(hk, False, db_path=pi)
    conn = db.connect(pi)
    ad = conn.execute(
        "SELECT COUNT(*) FROM hook_trigger_log WHERE outcome='feedback' "
        "AND reason='adopted'").fetchone()[0]
    ig = conn.execute(
        "SELECT COUNT(*) FROM hook_trigger_log WHERE outcome='feedback' "
        "AND reason='ignored'").fetchone()[0]
    conn.close()
    check("H2 log: feedback adopted/ignored", ad == 1 and ig == 1, f"{ad}/{ig}")

    # ---------- I. 阶段一~四回归（内联）----------
    pj = fresh("regress")
    for i in range(10):
        memory.add_node("leaf", f"回归条目{i}", db_path=pj)
    check("I1 phase1: recall <= 8", len(memory.recall("回归条目", db_path=pj)) <= 8)
    hooks.create_hook("context_anchor", "回归主题", db_path=pj)
    hooks.create_hook("temp_intent", "回归主题", db_path=pj)
    r = hooks.apply_hooks("回归主题", db_path=pj)
    check("I2 phase2: priority", [x["hook_type"] for x in r["injections"]] == ["temp_intent"])
    s1 = affect.update_affect(arousal_delta=0.5, db_path=pj)
    s2 = affect.update_affect(arousal_delta=0.0, db_path=pj)
    check("I3 phase3: affect decay", 0.3 < s2["arousal"] < s1["arousal"])
    leaf = memory.add_node("leaf", "稳定回归叶", importance=0.8, db_path=pj)
    conn = db.connect(pj)
    for i in range(1, 5):
        conn.execute(
            "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (leaf, i, "稳定回归叶", "superseded" if i < 4 else "latest",
             "reconstruct", f"2026-01-0{i}T00:00:00"))
    conn.commit()
    conn.close()
    promoted = consolidate.promote_stable(db_path=pj)
    check("I4 phase4: promote", leaf in promoted
          and memory.get_node(leaf, db_path=pj)["type"] == "branch")

    # ---------- 汇总 ----------
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    rate = passed / total * 100 if total else 0.0
    print(f"\n==== phase5 acceptance: {passed}/{total} passed ({rate:.1f}%) ====")
    llm.reset_backends()
    for p in BASE.glob("_test_p5_*"):
        p.unlink()
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
