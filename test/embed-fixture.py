# -*- coding: utf-8 -*-
"""语义检索 fixture：进程内注入假向量后端 / 假模型打分器，验证 rrf_w_sem 的接线。
输出一个 JSON（由 embed.test.mjs 断言）。只操作临时库。"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from memagent import db, embed, memory, system  # noqa: E402


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="dafeiyu-embed-")
    dbp = os.path.join(tmp, "mem.db")
    out = {}
    try:
        db.init_db(dbp)
        memory.set_root(db_path=dbp)
        a = memory.add_node("leaf", "他说最近睡不着，凌晨三点还醒着", protect_level=3,
                            importance=0.7, db_path=dbp)
        b = memory.add_node("leaf", "周末去爬山，天气很好", protect_level=3,
                            importance=0.5, db_path=dbp)
        c = memory.add_node("leaf", "失眠严重，在吃褪黑素", protect_level=3,
                            importance=0.6, db_path=dbp)

        def fake_vec(text):
            # 「睡」「失眠」类文本落在一维，其它落在另一维（4 维足够验证余弦接线）
            return [1.0, 0.0, 0.0, 0.0] if ("睡" in text or "失眠" in text) else [0.0, 1.0, 0.0, 0.0]

        embed.set_embed_backend(lambda texts: [fake_vec(t) for t in texts])
        calls = {"n": 0}

        def fake_scorer(query, cands):
            calls["n"] += 1
            return {c["id"]: (0.9 if ("睡" in c["content"] or "失眠" in c["content"]) else 0.1)
                    for c in cands}

        embed.set_semantic_scorer(fake_scorer)
        q = "我最近失眠"

        # 1) 基线：权重 0、stub 档
        base = memory.recall(q, db_path=dbp)
        out["base_scores"] = {it["id"]: it["score"] for it in base}

        # 2) 切到 openai 档但权重仍为 0 → 结果必须与基线逐条相同（权重 0 连后端都不碰）
        os.environ["MEMAGENT_EMBED_BACKEND"] = "openai"
        os.environ["MEMAGENT_EMBED_MODEL"] = "fake"
        w0 = memory.recall(q, db_path=dbp)
        out["w0_same"] = [(it["id"], it["score"]) for it in w0] == \
            [(it["id"], it["score"]) for it in base]

        # 3) reembed 把 3 个节点全部向量化（维度 4）
        out["reembed"] = embed.reembed(db_path=dbp)

        # 4) 权重 0.8 → a/c 得到语义通道加分，b 没有 → 分数不变
        system.adjust_param("rrf_w_sem", "0.8", reason="test", source="manual", db_path=dbp)
        sem = memory.recall(q, db_path=dbp)
        out["sem_scores"] = {it["id"]: it["score"] for it in sem}

        # 5) 内容变更 → 向量失效（refresh_node_index 清空），reembed 只重做这一条
        conn = db.connect(dbp)
        conn.execute("UPDATE nodes SET content=? WHERE id=?", ("失眠好了，不再吃褪黑素", c))
        conn.commit()
        conn.close()
        memory.refresh_node_index(c, db_path=dbp)
        conn = db.connect(dbp)
        emb_c = conn.execute("SELECT embedding FROM nodes WHERE id=?", (c,)).fetchone()[0]
        conn.close()
        out["vector_cleared_on_refresh"] = emb_c is None
        out["reembed_after_change"] = embed.reembed(db_path=dbp)

        # 6) dsh 档模型打分：weak 策略下词面命中已满不调用；不足时调用一次；always 每轮调用；开关关则不调用
        os.environ["MEMAGENT_EMBED_BACKEND"] = "dsh"
        os.environ["MEMAGENT_EMBED_LLM_SCORE"] = "1"
        os.environ["MEMAGENT_EMBED_LLM_TRIGGER"] = "weak"
        system.adjust_param("recall_limit_max", "8", reason="test", source="manual", db_path=dbp)
        before = calls["n"]
        memory.recall(q, db_path=dbp)
        out["weak_calls"] = calls["n"] - before
        system.adjust_param("recall_limit_max", "1", reason="test", source="manual", db_path=dbp)
        before = calls["n"]
        memory.recall(q, db_path=dbp)
        out["weak_full_calls"] = calls["n"] - before
        os.environ["MEMAGENT_EMBED_LLM_TRIGGER"] = "always"
        before = calls["n"]
        memory.recall(q, db_path=dbp)
        out["always_calls"] = calls["n"] - before
        os.environ["MEMAGENT_EMBED_LLM_SCORE"] = "0"
        before = calls["n"]
        memory.recall(q, db_path=dbp)
        out["score_off_calls"] = calls["n"] - before

        # 7) 状态与回滚
        st = embed.status(db_path=dbp)
        out["status"] = {k: st[k] for k in ("backend", "produces_vectors", "vectored", "active", "dim")}
        out["rollback"] = system.rollback_param("rrf_w_sem", db_path=dbp)
        out["ids"] = {"a": a, "b": b, "c": c}

        # 8) 一键配置本地模型：依赖已在 → 直接成功；缺依赖 → pip 安装（失败换镜像重试；成功则复查可导入）
        out["install_present"] = embed.install_local("json")
        real_run = embed.subprocess.run
        real_has = embed._has_module

        class _R:
            def __init__(self, code, txt):
                self.returncode, self.stdout, self.stderr = code, txt, ""

        calls = []

        def fake_run_fail(cmd, **kw):
            calls.append(list(cmd))
            return _R(1, "ERROR: Could not fetch URL (simulated SSL failure)")

        try:
            embed.subprocess.run = fake_run_fail
            embed._has_module = lambda name: False if name == "fastembed" else real_has(name)
            out["install_fail"] = embed.install_local("fastembed")
            out["install_fail_calls"] = len(calls)
            # 成功路径：首次检查未装 → pip 成功 → 复查可导入
            state = {"n": 0}

            def fake_has_then_ok(name):
                if name != "fastembed":
                    return real_has(name)
                state["n"] += 1
                return state["n"] > 1

            embed._has_module = fake_has_then_ok
            embed.subprocess.run = lambda cmd, **kw: (calls.append(list(cmd)) or _R(0, "Successfully installed fastembed-0.0.0"))
            out["install_ok"] = embed.install_local("fastembed")
        finally:
            embed.subprocess.run = real_run
            embed._has_module = real_has
    finally:
        embed.reset_injections()
        shutil.rmtree(tmp, ignore_errors=True)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
