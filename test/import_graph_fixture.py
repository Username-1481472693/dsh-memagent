# -*- coding: utf-8 -*-
"""import 层级验证：解析 memagent/*.py 的模块顶层相对 import，断言 DAG + 分层约束。
输出 JSON {"ok": bool, "errors": [...], "graph": {...}}；违规时退出码 1。"""
import ast
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "memagent")
MODULES = ["affect", "consolidate", "consts", "db", "embed", "hooks", "llm", "memory", "seed", "system"]


def top_relative_imports(path, mod):
    """只收模块顶层（tree.body，不进函数体）的相对 import → 包内模块名集合。"""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    deps = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                deps.add(node.module.split(".")[0])
            else:
                for a in node.names:
                    deps.add(a.name.split(".")[0])
    deps.discard(mod)
    return {d for d in deps if d in MODULES}


def main():
    graph = {m: sorted(top_relative_imports(os.path.join(ROOT, m + ".py"), m)) for m in MODULES}
    errors = []

    # 1) DAG（DFS 三色找环）
    state = {}

    def dfs(n, stack):
        if state.get(n) == 1:
            errors.append("循环导入: " + " -> ".join(stack + [n]))
            return
        if state.get(n) == 2:
            return
        state[n] = 1
        for d in graph[n]:
            dfs(d, stack + [n])
        state[n] = 2

    for m in MODULES:
        dfs(m, [])

    # 2) 底层模块必须零包内依赖
    for low in ("consts", "db", "llm"):
        if graph[low]:
            errors.append(f"{low}.py 必须零包内依赖，实际: {graph[low]}")

    # 3) 上层模块顶层不得 import 会把图弄出环（或破坏分层）的模块
    forbid = {
        "system": {"memory", "hooks", "affect", "seed", "consolidate", "embed"},
        "memory": {"hooks", "affect", "system", "consolidate", "seed", "embed"},
        "embed": {"memory", "hooks", "affect", "system", "consolidate", "seed"},
        "consolidate": {"system", "hooks", "affect", "seed"},
    }
    for mod, bad in forbid.items():
        hit = sorted(set(graph[mod]) & bad)
        if hit:
            errors.append(f"{mod}.py 顶层不得 import {hit}（应在函数体内局部 import）")

    print(json.dumps({"ok": not errors, "errors": errors, "graph": graph}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
