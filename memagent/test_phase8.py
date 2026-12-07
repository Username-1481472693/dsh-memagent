"""阶段八验收测试：对标补强（取其精华）回归保护。

覆盖：
- 确定性身份事实：fact_key 取代/历史/回滚 + 疑问句安全闸
- 意图队列：写入/注入标记/日上限/超期清理（方案二双模交互）
- 牵挂账本：到期牵挂选题、提醒计数、话题命中/到期扫尾
- pulse 打扰门控：静默时段/刚聊过/日上限/最小间隔/内容去重 + 证据
- 目标树：新目标挂父节点、低驱休眠、goal tree 视图
- 好奇心引擎：六类张力源（规则）+ 模型生成探索问题
- 虚构回合闸门：is_fictional 不进每日整理
- 注入字符预算：turn 截断
- 信念回灌：候选→人工审核→自我节点
- 每日快照备份 + 倒排索引

运行：python -m memagent.test_phase8
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import consolidate, db, llm, memory, system
from memagent import __main__ as cli

BASE = Path(__file__).resolve().parent
_results: list[tuple[str, bool, str]] = []


def fresh(name: str) -> Path:
    p = BASE / f"_test_p8_{name}.db"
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
    if "是否值得长期记忆" in prompt:
        return '{"action": "keep"}'
    if "抽取值得长期记忆" in prompt:
        return "[]"
    if "你是好奇心引擎" in prompt:
        return json.dumps([{"question": "我想弄清楚他为什么叹气"}],
                          ensure_ascii=False)
    return ""


def fake_strong(prompt):
    if "开场白" in prompt:
        return "你昨天说那事的时候停了一下，我到现在还在想那半句。"
    if "生成 1~2 个值得追踪的新目标" in prompt:
        return json.dumps([{"content": "我想弄清他为什么今天叹气", "drive_level": 0.6}],
                          ensure_ascii=False)
    return ""


NOON = datetime(2026, 6, 1, 12, 0, 0)


def main() -> int:
    llm.set_cheap_backend(fake_cheap)
    llm.set_strong_backend(fake_strong)
    for p in BASE.glob("_test_p8_*"):
        p.unlink()
    backups = BASE / "backups"
    if backups.exists():
        for f in backups.glob("*.json"):
            f.unlink()

    # ---------- A. 确定性身份事实 ----------
    pa = fresh("facts")
    system.set_fact("喜欢的水果", "草莓", db_path=pa)
    system.set_fact("喜欢的水果", "蓝莓", db_path=pa)
    facts = {f["fact_key"]: f["value"] for f in system.list_facts(db_path=pa)}
    check("A1 fact_key: new value replaces old",
          facts.get("喜欢的水果") == "蓝莓", str(facts))
    hist = system.fact_history("喜欢的水果", db_path=pa)
    check("A2 fact history: set rows kept",
          len(hist) >= 2 and hist[0]["old_value"] == "草莓", str(len(hist)))
    r = system.rollback_fact("喜欢的水果", db_path=pa)
    facts2 = {f["fact_key"]: f["value"] for f in system.list_facts(db_path=pa)}
    check("A3 fact rollback: restores previous",
          r["rolled_back_to"] == "草莓" and facts2.get("喜欢的水果") == "草莓")
    err = False
    try:
        system.set_fact("他喜欢的颜色", "他喜欢什么颜色", db_path=pa)
    except ValueError:
        err = True
    check("A4 fact gate: question rejected", err)
    system.unset_fact("喜欢的水果", db_path=pa)
    check("A5 fact unset: superseded not listed",
          "喜欢的水果" not in {f["fact_key"] for f in system.list_facts(db_path=pa)})
    code, out = run_cli(["--db", str(pa), "fact", "set", "生日", "11月17日"])
    check("A6 cli: fact set json", code == 0 and json.loads(out)["fact_key"] == "生日")

    # ---------- B. 意图队列 ----------
    pb = fresh("intents")
    i1 = system.add_intent("question", "他为什么叹气", source="curiosity:low_conf",
                           priority=0.8, ref_node_ids=[1, 2], db_path=pb)
    taken = system.take_pending_intents(limit=2, db_path=pb)
    check("B1 intent: pending -> injected on take",
          i1 is not None and len(taken) == 1 and taken[0]["id"] == i1
          and taken[0]["ref_node_ids"] == [1, 2], str(taken))
    system.adjust_param("intent_daily_cap", "1", db_path=pb)
    i2 = system.add_intent("question", "第二个意图", db_path=pb)
    check("B2 intent: daily cap blocks overflow", i2 is None)
    conn = db.connect(pb)
    conn.execute("UPDATE intents SET injected_at=? WHERE id=?",
                 ("2020-01-01T00:00:00", i1))
    conn.commit()
    conn.close()
    dropped = system.drop_stale_intents(days=7, db_path=pb)
    check("B3 intent: stale injected -> dropped", dropped == 1,
          f"dropped={dropped}")

    # ---------- C. 牵挂账本 ----------
    pc = fresh("care")
    c = system.add_care("他明天面试", kind="interview", salience=0.8,
                        expires_at=(NOON + timedelta(hours=2)).isoformat(),
                        db_path=pc)
    conn = db.connect(pc)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('想知道他面试怎么样', 0.85, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.commit()
    conn.close()
    r = system.pulse(db_path=pc, now=NOON)
    check("C1 pulse: due care chosen over goal",
          r["status"] == "pulsed" and r.get("care_id") == c["id"]
          and r["evidence"]["care_id"] == c["id"], str(r))
    cc = system.list_care(status="active", db_path=pc)
    check("C2 care: prompt_count bumped", cc[0]["prompt_count"] == 1,
          f"n={cc[0]['prompt_count']}")
    c2 = system.add_care("他要去上海出差", salience=0.6, db_path=pc)
    memory.write_turn("s", "他要去上海出差了", timestamp=NOON.isoformat(), db_path=pc)
    sweep = consolidate._care_sweep(NOON, pc)
    check("C3 care sweep: topic hit resolves",
          c2["id"] in sweep["resolved_hit"], str(sweep))
    c3 = system.add_care("过期牵挂", expires_at="2020-01-01T00:00:00", db_path=pc)
    sweep2 = consolidate._care_sweep(NOON, pc)
    check("C4 care sweep: expired resolves", c3["id"] in sweep2["resolved_expired"],
          str(sweep2))

    # ---------- D. pulse 打扰门控 ----------
    pd = fresh("gates")
    conn = db.connect(pd)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('想知道他为什么叹气', 0.85, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.commit()
    conn.close()
    rq = system.pulse(db_path=pd, now=datetime(2026, 6, 1, 2, 0, 0))
    check("D1 gate: quiet hours", rq == {"status": "silent", "reason": "quiet_hours"},
          str(rq))
    r1 = system.pulse(db_path=pd, now=NOON)
    check("D2 gate: fires outside quiet", r1["status"] == "pulsed", str(r1))
    r2 = system.pulse(db_path=pd, now=NOON + timedelta(minutes=10))
    check("D3 gate: min gap", r2 == {"status": "silent", "reason": "min_gap"}, str(r2))
    conn = db.connect(pd)
    conn.execute("UPDATE goals SET drive_level=0.9 WHERE id=1")
    conn.commit()
    conn.close()
    r3 = system.pulse(db_path=pd, now=NOON + timedelta(hours=5))
    check("D4 gate: content dedup", r3 == {"status": "silent", "reason": "dedup"}, str(r3))
    system.adjust_param("pulse_daily_cap", "1", db_path=pd)
    conn = db.connect(pd)
    conn.execute("UPDATE goals SET drive_level=0.9 WHERE id=1")
    conn.commit()
    conn.close()
    r4 = system.pulse(db_path=pd, now=NOON + timedelta(hours=10))
    check("D5 gate: daily cap", r4 == {"status": "silent", "reason": "daily_cap"}, str(r4))
    pd2 = fresh("gates2")
    memory.write_turn("s", "刚刚聊过", db_path=pd2)
    r5 = system.pulse(db_path=pd2)
    check("D6 gate: recent conversation", r5["status"] == "silent"
          and r5["reason"] == "recent_conversation", str(r5))

    # ---------- E. 目标树 ----------
    pe = fresh("goaltree")
    conn = db.connect(pe)
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('主线目标', 0.7, 'active', '2026-01-01T00:00:00', "
                 "'2026-01-01T00:00:00')")
    conn.execute("INSERT INTO goals(content, drive_level, status, created_at, updated_at) "
                 "VALUES ('低驱目标', 0.2, 'active', '2020-01-01T00:00:00', "
                 "'2020-01-01T00:00:00')")
    conn.commit()
    conn.close()
    res = consolidate.evaluate_goals(now=NOON, db_path=pe)
    conn = db.connect(pe)
    created_rows = conn.execute(
        "SELECT parent_id, status FROM goals WHERE id IN "
        "({})".format(",".join(str(x) for x in res["created"]))).fetchall() \
        if res["created"] else []
    g2 = conn.execute("SELECT status FROM goals WHERE id=2").fetchone()
    conn.close()
    check("E1 goal tree: new goal attached to parent",
          bool(created_rows) and created_rows[0]["parent_id"] == 1, str(created_rows))
    check("E2 goal tree: low-drive stale -> dormant",
          2 in res["dormant"] and g2["status"] == "dormant", str(res["dormant"]))
    code, out = run_cli(["--db", str(pe), "goal", "tree"])
    tree = json.loads(out)
    check("E3 cli: goal tree nested",
          code == 0 and isinstance(tree, list) and any(
              g.get("children") for g in tree), out[:150])

    # ---------- F. 好奇心引擎 ----------
    pf = fresh("curiosity")
    memory.add_node("leaf", "低置信记忆：我不确定他是不是生气了", confidence=0.2,
                    db_path=pf)
    n2 = memory.add_node("leaf", "经常想起的事", db_path=pf)
    conn = db.connect(pf)
    conn.execute("UPDATE nodes SET access_count=5 WHERE id=?", (n2,))
    conn.commit()
    conn.close()
    tensions = consolidate._collect_tensions(NOON, pf)
    sources = {t["source"] for t in tensions}
    check("F1 curiosity: tension sources collected",
          "low_conf" in sources and "hot_unlinked" in sources, str(sources))
    r = consolidate.run_curiosity(now=NOON, db_path=pf)
    intents = system.list_intents(db_path=pf)
    check("F2 curiosity: question -> intent queue",
          len(r["created"]) >= 1 and intents
          and intents[0]["source"].startswith("curiosity:"), str(r))

    # ---------- G. 虚构回合闸门 ----------
    pg = fresh("fictional")
    memory.write_turn("s", "真实内容：他今天面试", db_path=pg)
    memory.write_turn("s", "我们玩角色扮演", is_fictional=True, db_path=pg)
    f = consolidate.filter_buffer(db_path=pg)
    kept_texts = [t["user_msg"] for t in f["kept"]]
    check("G1 fictional: filtered out of daily",
          "真实内容：他今天面试" in kept_texts and "我们玩角色扮演" not in kept_texts,
          str(kept_texts))
    code, out = run_cli(["--db", str(pg), "write", "--session", "s2",
                         "--user", "虚构回合", "--fictional"])
    conn = db.connect(pg)
    row = conn.execute("SELECT is_fictional FROM turns WHERE session_id='s2'").fetchone()
    conn.close()
    check("G2 cli: write --fictional flag", code == 0 and row["is_fictional"] == 1)

    # ---------- H. 注入字符预算 ----------
    ph = fresh("budget")
    for i in range(3):
        memory.add_node("leaf", f"很长内容{i}" + "的细节" * 30, db_path=ph)
    system.adjust_param("inject_char_budget", "100", db_path=ph)
    code, out = run_cli(["--db", str(ph), "turn", "--query", "很长内容"])
    data = json.loads(out)
    check("H1 turn: char budget trims memories",
          code == 0 and data.get("inject_truncated")
          and len(data["memories"]) < 3, f"n={len(data['memories'])}")

    # ---------- I. 信念回灌 ----------
    pi = fresh("belief")
    cand = system.propose_belief("我发现自己越来越在意他说的话", db_path=pi)
    check("I1 belief: candidate pending", cand is not None, str(cand))
    cand2 = system.propose_belief("我发现自己越来越在意他说的话", db_path=pi)
    check("I2 belief: duplicate suppressed", cand2 is None)
    ap = system.approve_belief(cand, db_path=pi)
    node = memory.get_node(ap["node_id"], db_path=pi)
    check("I3 belief: approve -> self node",
          node is not None and node["type"] == "self" and node["protect_level"] == 1,
          str(node["content"]) if node else "")
    cand3 = system.propose_belief("我发现自己越来越在意他说的话", db_path=pi)
    check("I4 belief: similar to self node suppressed", cand3 is None)
    cand4 = system.propose_belief("另一条信念", db_path=pi)
    check("I5 belief: daily cap blocks extra candidate", cand4 is None)
    system.adjust_param("belief_daily_cap", "5", db_path=pi)
    cand5 = system.propose_belief("另一条信念", db_path=pi)
    rj = system.reject_belief(cand5, db_path=pi)
    check("I6 belief: reject", rj["rejected"] is True)

    # ---------- J. 每日快照备份 + 倒排索引 ----------
    pj = fresh("backup")
    memory.add_node("leaf", "备份测试节点", db_path=pj)
    summary = consolidate.run_daily(now=NOON, do_dream=False, db_path=pj)
    backup_out = summary.get("backup", {}).get("out")
    ok_backup = backup_out and Path(backup_out).exists()
    if ok_backup:
        snap = json.loads(Path(backup_out).read_text(encoding="utf-8"))
        ok_life = "identity_facts" in snap and "goals" in snap
    else:
        ok_life = False
    check("J1 daily: snapshot backup with life scope",
          ok_backup and ok_life, str(summary.get("backup")))
    conn = db.connect(pj)
    idx_n = conn.execute("SELECT COUNT(*) FROM node_index").fetchone()[0]
    conn.close()
    check("J2 index: rebuilt by daily", idx_n > 0, f"tokens={idx_n}")

    llm.reset_backends()
    for p in BASE.glob("_test_p8_*"):
        if p.exists():
            p.unlink()
    if backups.exists():
        for f in backups.glob("*.json"):
            f.unlink()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print(f"\n==== phase8 acceptance: {passed}/{total} passed "
          f"({passed / total * 100:.1f}%) ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
