"""阶段一验收测试。

运行（在仓库根目录）：
    python -m memagent.test_phase1
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memagent import db, memory

TEST_DB = Path(__file__).resolve().parent / "_test_phase1.db"

_results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    suffix = f"  -> {detail}" if detail else ""
    print(("PASS " if cond else "FAIL ") + name + suffix)


def main() -> int:
    if TEST_DB.exists():
        TEST_DB.unlink()
    db.init_db(TEST_DB)

    # 1) schema
    conn = db.connect(TEST_DB)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    check("建表 nodes/edges/turns/hooks", {"nodes", "edges", "turns", "hooks"} <= tables)

    # 2) 跨会话记忆：写入节点 -> 新连接 recall 命中
    memory.set_root(db_path=TEST_DB)
    nid = memory.add_node("leaf", "我养了一只叫大黄的猫，它很亲人", db_path=TEST_DB)
    items = memory.recall("大黄的猫", db_path=TEST_DB)
    hits = [it for it in items if it["source"] == "node" and it["id"] == nid]
    check("跨会话 recall 命中已存节点", len(hits) == 1, f"命中 {len(hits)} 条")

    # 3) 短期缓冲每日消费
    memory.write_turn("s1", "今天天气不错", db_path=TEST_DB)
    memory.write_turn("s1", "下午要开会", db_path=TEST_DB)
    first = memory.consume_buffer(db_path=TEST_DB)
    second = memory.consume_buffer(db_path=TEST_DB)
    check("consume_buffer 首次取回全部当日 turn", len(first) == 2, f"取回 {len(first)} 条")
    check("consume_buffer 二次返回空(已标记)", len(second) == 0, f"取回 {len(second)} 条")

    # 4) recall <= 8
    for i in range(12):
        memory.add_node("leaf", f"关于项目进展的备忘条目 {i}", db_path=TEST_DB)
    many = memory.recall("项目进展", db_path=TEST_DB)
    check("recall 返回 <= 8 条", len(many) <= 8, f"返回 {len(many)} 条")

    # 5) write 只写原始日志
    memory.write_turn("s2", "原始消息ABC", db_path=TEST_DB)
    conn = db.connect(TEST_DB)
    row = conn.execute(
        "SELECT user_msg, assistant_msg FROM turns WHERE session_id='s2'").fetchone()
    conn.close()
    check("write 只写原始日志(不加工)",
          row is not None and row["user_msg"] == "原始消息ABC" and row["assistant_msg"] is None)

    # 6) recall 写回访问计数与衰减
    conn = db.connect(TEST_DB)
    row = conn.execute(
        "SELECT access_count, last_access, retention FROM nodes WHERE id=?", (nid,)
    ).fetchone()
    conn.close()
    check("recall 写回 access_count/last_access/retention",
          row["access_count"] >= 1 and row["last_access"] is not None
          and 0.0 < row["retention"] <= 1.0,
          f"access_count={row['access_count']}, retention={row['retention']:.4f}")

    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print(f"\n==== 阶段一验收：{passed}/{total} 通过 ====")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
