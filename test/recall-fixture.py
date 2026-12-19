# -*- coding: utf-8 -*-
"""混合检索测试夹具。

用法：
  python test/recall-fixture.py seed <db>                     造节点与当日回合
  python test/recall-fixture.py setparam <db> <key> <value>   调节参数（写历史）
  python test/recall-fixture.py query <db> <q> [breadth]      直接调 memory.recall，输出 JSON
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memagent import db, memory, system


def main() -> None:
    mode = sys.argv[1]
    db_path = sys.argv[2]
    if mode == "seed":
        db.init_db(db_path)
        # 有词面重叠的节点（词频差异："苹果"在第一条出现两次）
        memory.add_node("leaf", "苹果苹果很好吃", protect_level=3,
                        importance=0.5, db_path=db_path)
        memory.add_node("leaf", "苹果一次", protect_level=3,
                        importance=0.5, db_path=db_path)
        # 与查询词毫无重叠的节点（验证 sim=0 不再硬丢、价值兜底）
        memory.add_node("leaf", "他下周去上海出差", protect_level=3,
                        importance=0.9, db_path=db_path)
        memory.add_node("leaf", "失眠的时候听白噪音", protect_level=3,
                        importance=0.8, db_path=db_path)
        memory.add_node("leaf", "喜欢喝手冲咖啡", protect_level=3,
                        importance=0.7, db_path=db_path)
        # 当日原始回合（验证 turns 固定名额）
        for i in range(5):
            memory.write_turn("sess-rec", f"第{i}句当日对话", f"回应{i}",
                              is_fictional=False, db_path=db_path)
        print("seeded")
    elif mode == "setparam":
        system.adjust_param(sys.argv[3], sys.argv[4], reason="test",
                            source="manual", db_path=db_path)
        print("set")
    elif mode == "query":
        breadth = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
        print(json.dumps(memory.recall(sys.argv[3], limit=8, breadth=breadth,
                                       db_path=db_path), ensure_ascii=False))
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
