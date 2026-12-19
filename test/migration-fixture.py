# -*- coding: utf-8 -*-
"""v9→v10 迁移测试夹具：把库的 node_index 退化成 v9 形状（无 tf 列），供测试走迁移。

用法：
  python test/migration-fixture.py degrade <db>   造 v10 库后把索引表退化成 v9 形状
  python test/migration-fixture.py meta <db>      输出 meta 里的关键键
  python test/migration-fixture.py indexdump <db> 输出 node_index 全部行
"""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memagent import db, memory


def main() -> None:
    mode = sys.argv[1]
    db_path = sys.argv[2]
    if mode == "degrade":
        db.init_db(db_path)
        # 先在 v10 上造节点（带 tf 的索引）
        memory.add_node("leaf", "关于记忆的实验节点", protect_level=3, db_path=db_path)
        memory.add_node("leaf", "另一条索引正常的节点", protect_level=3, db_path=db_path)
        # 把 node_index 退化成 v9 形状（无 tf 列），并塞一条旧格式索引行
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP TABLE node_index")
            conn.execute(
                "CREATE TABLE node_index (token TEXT NOT NULL, node_id INTEGER NOT NULL, "
                "PRIMARY KEY (token, node_id)) WITHOUT ROWID")
            conn.execute("INSERT INTO node_index(token, node_id) VALUES ('记忆', 1)")
            conn.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
            conn.execute("DELETE FROM meta WHERE key='index_tf_pending'")
            conn.commit()
        finally:
            conn.close()
        print("v9-shaped ready")
    elif mode == "meta":
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = {r["key"]: r["value"] for r in conn.execute(
                "SELECT key, value FROM meta "
                "WHERE key IN ('schema_version', 'index_tf_pending')")}
        finally:
            conn.close()
        print(json.dumps(rows))
    elif mode == "indexdump":
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM node_index ORDER BY node_id, token")]
        finally:
            conn.close()
        print(json.dumps(rows, ensure_ascii=False))
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
