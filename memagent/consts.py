"""跨模块共享的常量（0.1.4，零依赖 — 不 import 包内任何模块）。

分层约定（顶层 import 只允许以下方向）：
    consts / db / llm  →  memory / embed  →  hooks / affect  →  seed  →  consolidate  →  system  →  __main__
任何“反向”依赖（例如 system 顶层 import memory/hooks/affect）都会在运行时造成循环导入，
必须写成函数体内的局部 import。本文件就是为此把 affect 需要的 HIGH_DRIVE 抽出来，
使 affect 不再顶层 import system。约定由 test/import_graph.test.mjs 用 ast 校验。
"""

# pulse 触发阈值（system.pulse 与 affect._has_high_drive_goal 共用，单一来源）
HIGH_DRIVE = 0.8
# pulse 发出开场白后目标驱动力回落值（防连发）
PULSE_RESET_DRIVE = 0.6
# 低置信节点才标记「待失真重构」（避免每天全量重写 + 版本链膨胀；memory 与 affect 共用口径）
PENDING_RECONSTRUCT_CONFIDENCE = 0.4
LOW_CONFIDENCE_THRESHOLD = 0.4
