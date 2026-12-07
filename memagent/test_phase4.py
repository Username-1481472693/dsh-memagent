"""阶段四验收测试（9 项核心验收 + 三阶段回归）。

运行：python -m memagent.test_phase4

要求落实：
- 模型调用全部经 llm.set_cheap_backend / set_strong_backend 注入确定性假后端（无网络）。
- 情境锚簇拉取用例显式 cooldown_minutes=0（绕过冷却干扰）。
- 修剪铁壁断言：protect_level=1 节点 retention 强改 0.1 后不得被 archived。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import affect, consolidate, db, hooks, llm, memory

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []
_state = {"dream_n": 0}


def fresh(name: str) -> Path:
    p = BASE / f"_test_p4_{name}.db"
    if p.exists():
        p.unlink()
    db.init_db(p)
    return p


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    suffix = f"  -> {detail}" if detail else ""
    print(("PASS " if cond else "FAIL ") + name + suffix)


# ----------------------------------------------------- 确定性假后端（无网络）
def fake_cheap(prompt: str) -> str:
    if "判断下面这条对话记录" in prompt:
        return '{"action": "discard"}' if "丢弃" in prompt else '{"action": "keep"}'
    if "抽取值得长期记忆" in prompt:
        return json.dumps([
            {"content": "重要记忆条目", "importance": 0.8, "emotion_arousal": 0.5,
             "confidence": 0.7, "self": True},
            {"content": "低显著条目", "importance": 0.3, "emotion_arousal": 0.2,
             "confidence": 0.5, "self": False},
        ], ensure_ascii=False)
    if "向稳定图式收敛" in prompt:
        return prompt.split("原记忆：", 1)[1] + " 已重构"
    if "合并成一条" in prompt:
        return "合并后的记忆内容"
    if "潜在关联" in prompt:
        _state["dream_n"] += 1
        if _state["dream_n"] == 1:
            return '{"related": true, "relation": "做梦超边关联", "kind": "hyper"}'
        return ('{"related": true, "relation": "做梦负向关联", '
                '"kind": "hook", "hook_type": "negative"}')
    return ""


def fake_strong(prompt: str) -> str:
    if "相互矛盾" in prompt:
        return '{"contradict": true, "winner": "B", "reason": "判伪测试"}'
    if "连贯化修订" in prompt:
        return "（自传体根：内容待填充）已修订"
    if "叙事修订" in prompt:
        return "（自传体根：内容待填充）已追加自传条目"
    return ""


def main() -> int:
    llm.set_cheap_backend(fake_cheap)
    llm.set_strong_backend(fake_strong)
    for p in BASE.glob("_test_p4_*.db"):
        p.unlink()

    # ---------- A. 验收1：每日整理（筛选/抽取/写树）----------
    pa = fresh("daily")
    memory.write_turn("s", "要丢弃的闲谈", db_path=pa)
    memory.write_turn("s", "重要内容记录", db_path=pa)
    summary = consolidate.run_daily(do_dream=False, db_path=pa)
    check("A1 daily: filter kept=1 discarded=1",
          summary["filter"]["kept"] == 1 and summary["filter"]["discarded"] == 1,
          str(summary["filter"]))
    check("A2 daily: extract 2 entries", summary["entries"] == 2, f"n={summary['entries']}")
    check("A3 daily: write_tree created leaf",
          len(summary["write_tree"]["created_ids"]) == 1, str(summary["write_tree"]))
    root = memory.get_node(memory.set_root(db_path=pa), db_path=pa)
    check("A4 daily: root revised", "已追加自传条目" in root["content"], root["content"])
    check("A5 daily: buffer consumed", summary["consumed"] >= 1,
          f"consumed={summary['consumed']}")

    # ---------- B. 验收1：修剪 + 铁壁断言 ----------
    pb = fresh("prune")
    low = memory.add_node("leaf", "低保留叶节点", db_path=pb)
    iron = memory.add_node("trunk", "强保护干节点", protect_level=1, db_path=pb)
    conn = db.connect(pb)
    conn.execute("UPDATE nodes SET retention=0.1 WHERE id IN (?,?)", (low, iron))
    conn.commit()
    conn.close()
    pruned = consolidate.prune(db_path=pb)
    check("B1 prune: protect3 archived",
          low in pruned and memory.get_node(low, db_path=pb)["status"] == "archived",
          str(pruned))
    check("B2 IRON WALL: protect1 retention=0.1 NOT archived",
          iron not in pruned
          and memory.get_node(iron, db_path=pb)["status"] == "active",
          f"pruned={pruned}")

    # ---------- C. 验收2：失真重构 + 版本链 ----------
    # 阶段四：pending_reconstruct 改为选择性标记（低置信节点才进重构队列），
    # 测试用低置信节点触发该机制。
    pc = fresh("recon")
    root_id = memory.set_root(db_path=pc)
    leaf = memory.add_node("leaf", "原始记忆内容甲", confidence=0.3, db_path=pc)
    conn = db.connect(pc)
    conn.execute("UPDATE nodes SET confidence=0.3 WHERE id=?", (root_id,))
    conn.commit()
    conn.close()
    memory.recall("原始记忆内容甲", db_path=pc)
    memory.recall("自传体根", db_path=pc)
    rr = consolidate.reconstruct_recalled(db_path=pc)
    check("C1 recon: leaf+root reconstructed",
          leaf in rr["reconstructed"] and root_id in rr["reconstructed"], str(rr))
    leaf_node = memory.get_node(leaf, db_path=pc)
    check("C2 recon: leaf content rewritten",
          leaf_node["content"] == "原始记忆内容甲 已重构", leaf_node["content"])
    versions = consolidate.get_versions(leaf, db_path=pc)
    check("C3 recon: version chain",
          len(versions) == 2 and versions[0]["status"] == "superseded"
          and versions[1]["status"] == "latest",
          str([(v["version_no"], v["status"]) for v in versions]))
    root_node = memory.get_node(root_id, db_path=pc)
    check("C4 recon: root revised within cap",
          root_node["content"] == "（自传体根：内容待填充）已修订", root_node["content"])

    # ---------- D. 验收3：冲突判真伪降权 ----------
    pd = fresh("conflict")
    c1 = memory.add_node("leaf", "家里猫的名字叫大黄", confidence=0.9, importance=0.8,
                         db_path=pd)
    c2 = memory.add_node("leaf", "家里猫的名字叫小黑", confidence=0.9, importance=0.8,
                         db_path=pd)
    res = consolidate.resolve_conflicts(db_path=pd)
    check("D1 conflict: verdict B loser=c1",
          len(res) == 1 and res[0]["verdict"] == "B" and res[0]["loser"] == c1, str(res))
    n1 = memory.get_node(c1, db_path=pd)
    check("D2 conflict: loser downweighted",
          abs(n1["confidence"] - 0.45) < 1e-9 and abs(n1["importance"] - 0.64) < 1e-9,
          f"conf={n1['confidence']} imp={n1['importance']}")
    check("D3 conflict: not deleted", n1["status"] == "active")
    conn = db.connect(pd)
    ncc = conn.execute(
        "SELECT COUNT(*) FROM node_conflicts WHERE loser_id=?", (c1,)).fetchone()[0]
    conn.close()
    check("D4 conflict: log persisted", ncc == 1, f"rows={ncc}")

    # ---------- E. 验收4：稳定叶子升格 ----------
    pe = fresh("promote")
    leaf = memory.add_node("leaf", "稳定记忆甲", importance=0.8, db_path=pe)
    conn = db.connect(pe)
    for i in range(1, 5):
        conn.execute(
            "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (leaf, i, "稳定记忆甲", "superseded" if i < 4 else "latest",
             "reconstruct", f"2026-01-0{i}T00:00:00"))
    conn.commit()
    conn.close()
    promoted = consolidate.promote_stable(db_path=pe)
    n = memory.get_node(leaf, db_path=pe)
    check("E1 promote: stable leaf -> branch",
          leaf in promoted and n["type"] == "branch" and n["protect_level"] == 1,
          str(promoted))

    # ---------- F. 验收5：随机激活 ----------
    pf = fresh("dream")
    memory.add_node("leaf", "我养了一只猫", db_path=pf)
    memory.add_node("leaf", "我在学Python编程", db_path=pf)
    memory.add_node("leaf", "今晚想做红烧肉", db_path=pf)
    memory.add_node("leaf", "计划去日本旅行", db_path=pf)
    _state["dream_n"] = 0
    cands = consolidate.dream(pairs=2, seed=42, db_path=pf)
    hyper = [x for x in cands if x["kind"] == "hyper"]
    neg = [x for x in cands if x["kind"] == "hook"]
    check("F1 dream: 2 candidates", len(cands) == 2, str([x["kind"] for x in cands]))
    check("F2 dream: hyper pending not enabled",
          len(hyper) == 1 and hyper[0]["status"] == "pending"
          and hyper[0]["edge_id"] is not None, str(hyper))
    check("F3 dream: negative auto-enabled",
          len(neg) == 1 and neg[0]["status"] == "auto_enabled"
          and neg[0]["hook_id"] is not None, str(neg))
    conn = db.connect(pf)
    act = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE edge_type='hyper' AND status='active'"
    ).fetchone()[0]
    cand_e = conn.execute(
        "SELECT COUNT(*) FROM edges WHERE edge_type='hyper' AND status='candidate'"
    ).fetchone()[0]
    conn.close()
    check("F4 dream: candidate edge not active", cand_e == 1 and act == 0,
          f"candidate={cand_e} active={act}")

    # ---------- G. 验收6：定向遗忘可撤销 ----------
    pg = fresh("forget")
    fn = memory.add_node("leaf", "要遗忘的记忆", db_path=pg)
    before = [it for it in memory.recall("要遗忘的记忆", db_path=pg) if it["id"] == fn]
    memory.forget(fn, db_path=pg)
    mid = [it for it in memory.recall("要遗忘的记忆", db_path=pg) if it["id"] == fn]
    memory.unforget(fn, db_path=pg)
    after = [it for it in memory.recall("要遗忘的记忆", db_path=pg) if it["id"] == fn]
    check("G1 forget: suppressed not recalled",
          len(before) == 1 and len(mid) == 0, f"before={len(before)} mid={len(mid)}")
    check("G2 unforget: recalled again", len(after) == 1, f"after={len(after)}")

    # ---------- H. 验收7：时效性 ----------
    ph = fresh("expiry")
    nid = memory.add_node("leaf", "会过期的记忆", expires_at="2026-01-01T00:00:00",
                          db_path=ph)
    expired = consolidate.apply_expiry(now=datetime(2026, 6, 1), db_path=ph)
    items = memory.recall("会过期的记忆", db_path=ph)
    check("H1 expiry: stale not recalled",
          nid in expired and memory.get_node(nid, db_path=ph)["status"] == "stale"
          and not any(it["id"] == nid for it in items), str(expired))

    # ---------- I. 验收8：干扰抑制 ----------
    pi = fresh("suppress")
    a = memory.add_node("leaf", "同主题记忆甲", db_path=pi)
    b = memory.add_node("leaf", "同主题记忆乙", db_path=pi)
    conn = db.connect(pi)
    conn.execute("UPDATE nodes SET retention=0.5 WHERE id=?", (b,))
    conn.commit()
    conn.close()
    created = consolidate.apply_suppress_edges(db_path=pi)
    items = memory.recall("同主题记忆", db_path=pi)
    it_a = [it for it in items if it["id"] == a][0]
    it_b = [it for it in items if it["id"] == b][0]
    check("I1 suppress: edge created", created >= 1, f"created={created}")
    check("I2 suppress: low scorer halved",
          it_b.get("edge_suppressed") is True and abs(it_b["score"] - 0.4375) < 1e-3,
          f"b={it_b['score']}")
    check("I3 suppress: high scorer untouched", not it_a.get("edge_suppressed"),
          f"a={it_a['score']}")

    # ---------- J. 验收9：情境锚簇拉取（cooldown_minutes=0 绕过冷却）----------
    pj = fresh("cluster")
    branch = memory.add_node("branch", "目标枝节点", db_path=pj)
    c1 = memory.add_node("leaf", "子节点一", db_path=pj)
    c2 = memory.add_node("leaf", "孙节点二", db_path=pj)
    memory.add_edge(branch, c1, db_path=pj)
    memory.add_edge(c1, c2, db_path=pj)
    hooks.create_hook("context_anchor", "簇拉取", hint="pull", target_id=branch,
                      recall_radius=1, cooldown_minutes=0, db_path=pj)
    res = memory.recall_with_hooks("簇拉取", db_path=pj)
    ids = {it["id"] for it in res["memory"]}
    check("J1 cluster: anchor+child pulled", branch in ids and c1 in ids, str(ids))
    check("J2 cluster: depth2 excluded", c2 not in ids, str(ids))
    res2 = memory.recall_with_affect("簇拉取", valence_delta=0.0, arousal_delta=0.0,
                                     db_path=pj)
    ids2 = {it["id"] for it in res2["memory"]}
    check("J3 cluster: recall_with_affect pulls", branch in ids2 and c1 in ids2, str(ids2))

    # ---------- K. 三阶段回归（内联）----------
    pk = fresh("regress")
    for i in range(10):
        memory.add_node("leaf", f"回归条目 {i}", db_path=pk)
    many = memory.recall("回归条目", db_path=pk)
    check("K1 phase1: recall <= 8", len(many) <= 8, f"n={len(many)}")
    hk = hooks.create_hook("reflex", "回归钩子", db_path=pk)
    r = hooks.apply_hooks("回归钩子", db_path=pk)
    check("K2 phase2: hook fires", r["triggered"] == [hk], str(r["triggered"]))
    s1 = affect.update_affect(arousal_delta=0.5, db_path=pk)
    s2 = affect.update_affect(arousal_delta=0.0, db_path=pk)
    check("K3 phase3: affect decays", 0.3 < s2["arousal"] < s1["arousal"],
          f"{s1['arousal']}->{s2['arousal']}")

    # ---------- 汇总 ----------
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    rate = passed / total * 100 if total else 0.0
    print(f"\n==== phase4 acceptance: {passed}/{total} passed ({rate:.1f}%) ====")
    llm.reset_backends()
    for p in BASE.glob("_test_p4_*.db"):
        p.unlink()
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
