"""成长型记忆 Agent —— 阶段一：存储骨架 + 三层记忆 + 基础 recall/write。

模块：
- db      : SQLite schema 与连接（幂等建表）
- memory  : 三层记忆读写 + 基础 recall/write

后续阶段规划（本阶段未实现）：
- 阶段二 hooks（钩子层）、阶段三 affect（情绪/注意力/输出调制）、
- 阶段四 consolidate（整理流程）、阶段五 admin（调试/回放/导入导出）。
"""

from . import affect, consolidate, db, hooks, llm, memory, seed, system

__all__ = ["affect", "consolidate", "db", "hooks", "llm", "memory", "seed", "system"]
