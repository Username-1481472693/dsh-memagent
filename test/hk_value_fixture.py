# -*- coding: utf-8 -*-
"""0.1.4 夹具：housekeeping 保洁 + value_base 预筛/回填 + 抑制边枚举。
输出单个 JSON，由 housekeeping-value.test.mjs 断言。只操作临时库。"""
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from memagent import consolidate, db, memory, system  # noqa: E402


def main():
    tmp = tempfile.mkdtemp(prefix="dafeiyu-hk-")
    out = {}
    try:
        # ---------------- A. housekeeping ----------------
        dbp = os.path.join(tmp, "hk.db")
        db.init_db(dbp)
        conn = db.connect(dbp)
        now = datetime(2026, 12, 30, 12, 0, 0)
        old = "2020-01-01T00:00:00"
        recent = "2026-12-29T00:00:00"
        rows = []
        for i in range(3000):  # hook 1：3000 条旧日志 → 只留最近 200
            rows.append((1, "q", "triggered", "t", "", old))
        for i in range(300):  # hook 3：新日志 → 全部保留
            rows.append((3, "q", "triggered", "t", "", recent))
        for i in range(5):  # hook 2：5 条旧日志 → 不足 per_hook，全部保留
            rows.append((2, "q", "triggered", "t", "", old))
        conn.executemany(
            "INSERT INTO hook_trigger_log(hook_id, query, outcome, reason, detail, created_at) "
            "VALUES (?,?,?,?,?,?)", rows)
        conn.executemany(
            "INSERT INTO affect_state(valence, arousal, created_at) VALUES (?,?,?)",
            [(0.0, 0.3, f"2026-12-{(i % 28) + 1:02d}T00:00:{i % 60:02d}") for i in range(2500)])
        conn.executemany(
            "INSERT INTO turns(session_id, user_msg, timestamp, day, consumed_at) "
            "VALUES (?,?,?,?,?)",
            [("s1", "旧已消费", "2020-01-01T10:00:00", "2020-01-01", "2020-01-01T11:00:00")] * 3
            + [("s1", "旧未消费", "2020-01-02T10:00:00", "2020-01-02", None)] * 2
            + [("s1", "今日已消费", "2026-12-30T10:00:00", "2026-12-30", "2026-12-30T11:00:00")])
        conn.commit()
        conn.close()
        system.adjust_param("log_keep_per_hook", "200", reason="test", db_path=dbp)
        system.adjust_param("affect_keep_rows", "500", reason="test", db_path=dbp)
        system.adjust_param("turns_keep_days", "30", reason="test", db_path=dbp)
        hk = consolidate.housekeeping(now=now, db_path=dbp)
        conn = db.connect(dbp)
        out["hk"] = hk
        out["after"] = {
            "htl": conn.execute("SELECT COUNT(*) FROM hook_trigger_log").fetchone()[0],
            "htl_hook1": conn.execute(
                "SELECT COUNT(*) FROM hook_trigger_log WHERE hook_id=1").fetchone()[0],
            "htl_hook2": conn.execute(
                "SELECT COUNT(*) FROM hook_trigger_log WHERE hook_id=2").fetchone()[0],
            "htl_hook3": conn.execute(
                "SELECT COUNT(*) FROM hook_trigger_log WHERE hook_id=3").fetchone()[0],
            "affect": conn.execute("SELECT COUNT(*) FROM affect_state").fetchone()[0],
            "turns": conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0],
            "unconsumed": conn.execute(
                "SELECT COUNT(*) FROM turns WHERE consumed_at IS NULL").fetchone()[0],
        }
        out["auto_vacuum"] = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        conn.close()

        # daily 接线：summary 里应有 housekeeping
        dbp_run = os.path.join(tmp, "run.db")
        db.init_db(dbp_run)
        summary = consolidate.run_daily(now=now, db_path=dbp_run, do_dream=False,
                                        budget_seconds=30)
        out["daily_has_housekeeping"] = "housekeeping" in summary and "error" not in summary
        out["daily_step"] = summary.get("step")

        # ---------------- B. value_base ----------------
        vdb = os.path.join(tmp, "value.db")
        db.init_db(vdb)
        root = memory.set_root(db_path=vdb)
        high_ids = []
        for i in range(590):
            nid = memory.add_node("leaf", f"普通记忆 {i} 分享 同一批词", protect_level=3,
                                  importance=0.5, db_path=vdb)
            high_ids.append(nid)
        low_ids = []
        for i in range(10):
            content = f"低价值记忆 {i} 其它内容"
            if i == 9:
                content = "唯一词 zzzuniquetoken 苹果派"
            nid = memory.add_node("leaf", content, protect_level=3, importance=0.5, db_path=vdb)
            low_ids.append(nid)
        conn = db.connect(vdb)
        conn.execute(
            "UPDATE nodes SET retention=1.0, last_access='2026-12-30T00:00:00', "
            "created_at='2026-12-30T00:00:00' WHERE id IN (%s)" %
            ",".join("?" * len(high_ids)), high_ids)
        conn.execute(
            "UPDATE nodes SET retention=0.01, last_access='2024-01-01T00:00:00', "
            "created_at='2024-01-01T00:00:00' WHERE id IN (%s)" %
            ",".join("?" * len(low_ids)), low_ids)
        conn.commit()
        conn.close()
        # 懒回填：置 0 + 置标记 → recall 应触发回填并清标记
        conn = db.connect(vdb)
        conn.execute("UPDATE nodes SET value_base=0")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('value_base_pending','1')")
        conn.commit()
        conn.close()
        memory.recall("随便什么不命中的词 xyzqq", db_path=vdb)
        conn = db.connect(vdb)
        out["vb_pending_after"] = conn.execute(
            "SELECT value FROM meta WHERE key='value_base_pending'").fetchone()[0]
        out["vb_all_positive"] = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active' AND value_base > 0").fetchone()[0]
        out["active_total"] = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active'").fetchone()[0]
        # 低价值节点在 value_base 排名中的位置（应 > 200）
        target = low_ids[9]
        out["target_rank"] = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active' AND value_base > "
            "(SELECT value_base FROM nodes WHERE id=?)", (target,)).fetchone()[0]
        # 期望的 top-8（无词面命中时按 value 通道名次）
        expected = [r[0] for r in conn.execute(
            "SELECT id FROM nodes WHERE status='active' "
            "ORDER BY value_base DESC, id ASC LIMIT 8").fetchall()]
        conn.close()
        res = memory.recall("xyzqq 完全不存在", db_path=vdb)
        out["expected_top8"] = expected
        out["recalled_ids"] = [it["id"] for it in res if it["source"] == "node"]
        # 词面命中但排在 value_base 200 名之后的节点必须仍被召回
        res2 = memory.recall("zzzuniquetoken", db_path=vdb)
        out["lexical_hit_beyond_top200"] = target in [it["id"] for it in res2]
        out["target_id"] = target

        # ---------------- C. 抑制边枚举 ----------------
        sdb = os.path.join(tmp, "suppress.db")
        db.init_db(sdb)
        ids = [memory.add_node("leaf", "重复内容 完全相同 测试抑制", protect_level=3, db_path=sdb)
               for _ in range(50)]
        created = consolidate.apply_suppress_edges(db_path=sdb)
        created2 = consolidate.apply_suppress_edges(db_path=sdb)
        conn = db.connect(sdb)
        total_edges = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE edge_type='suppress'").fetchone()[0]
        conn.close()
        out["suppress"] = {"created": created, "created2": created2, "total": total_edges}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
