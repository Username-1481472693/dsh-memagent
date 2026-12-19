# -*- coding: utf-8 -*-
"""fish_admin 测试夹具：往指定库写入 根/叶子节点 + 确定性事实 + 当日回合。

用法：
  python test/seed_admin_fixture.py <db>
输出一行 JSON：{"root": id, "leaf1": id, "leaf2": id}
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memagent import db, memory, system


def main() -> None:
    db_path = sys.argv[1]
    db.init_db(db_path)
    root_id = memory.set_root(content="自传体根", protect_level=0, db_path=db_path)
    leaf1_id = memory.add_node("leaf", "用户喜欢吃草莓蛋糕", protect_level=3,
                               importance=0.8, db_path=db_path)
    leaf2_id = memory.add_node("leaf", "昨天聊到了旅行计划", protect_level=2,
                               importance=0.6, db_path=db_path)
    system.set_fact("喜欢的水果", "草莓", db_path=db_path)
    memory.write_turn("sess-admin", "今天天气不错", "是呀，适合出门走走",
                      is_fictional=False, db_path=db_path)
    print(json.dumps({"root": root_id, "leaf1": leaf1_id, "leaf2": leaf2_id}))


if __name__ == "__main__":
    main()
