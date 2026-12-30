"""可选语义检索后端（0.1.4）。

四档（环境变量 MEMAGENT_EMBED_BACKEND）：
- stub   ：关闭（默认）。recall 完全走词面（BM25）+ 价值两路，与 0.1.3 逐字节一致。
- dsh    ：DSH 模型服务（经插件的模型环回桥）。宿主 llm 服务（@deepseek-ai/dsh-llm）
           目前只有对话流接口、没有 embedding 方法——所以这一档**默认是占位**：
           不产生向量。桥在启动时探测宿主能力，有 embedding 接口时注入
           MEMAGENT_EMBED_HOST_EMBEDDINGS=1，本档自动改走真实向量。
           另有可选项「模型打分」（MEMAGENT_EMBED_LLM_SCORE=1）：把候选记忆编号
           列给 DSH 当前对话模型，让它给每条打 0~1 的相关分，作为第 3 路召回信号。
- openai ：OpenAI 兼容 /embeddings 端点（Ollama / LM Studio / 任何兼容服务，CPU 可跑、可不出网）。
- local  ：进程内 fastembed（ONNX，CPU 可跑）。依赖用户自行 `pip install fastembed`。

约定与 llm.py 相同：本模块只负责「怎么调」，不写 prompt 之外的策略；
任何失败一律返回 None / 空 dict，调用方退回词面，绝不抛回宿主。
向量编码：float32 little-endian → base64，存 nodes.embedding；模型名/维度存
embedding_model / embedding_dim，换模型即视为全部失效、由 reembed 全量重嵌。
"""

from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import db, llm
from .db import DEFAULT_DB

__all__ = [
    "BACKENDS", "DEFAULT_LOCAL_MODEL", "EmbedError",
    "backend", "model_name", "host_embeddings_supported", "llm_scoring_enabled",
    "llm_trigger", "llm_candidates",
    "embed_texts", "semantic_scores", "cosine_top_k", "reembed", "status", "test",
    "encode_vector", "decode_vector", "set_embed_backend", "set_semantic_scorer",
    "reset_injections",
    "install_local",
]

BACKENDS = ("stub", "dsh", "openai", "local")
DEFAULT_LOCAL_MODEL = "BAAI/bge-small-zh-v1.5"
CORPUS_MODEL_KEY = "embed_corpus_model"
CORPUS_DIM_KEY = "embed_corpus_dim"
LAST_REEMBED_KEY = "last_reembed"
VECTOR_BACKENDS = ("openai", "local")


class EmbedError(RuntimeError):
    """向量端点调用失败（网络/格式/配置）。调用方应退回词面，不要崩溃。"""


# 进程内注入点（测试用）：fn(texts) -> list[list[float]] | None
_EMBED_INJECT = None
# 进程内注入点（测试用）：fn(query, [{"id","content"}]) -> {id: score} | None
_SCORE_INJECT = None
# fastembed 模型缓存（同一进程内只加载一次）
_LOCAL_MODEL = None
_LAST_ERROR = ""


def _set_error(message: str) -> None:
    global _LAST_ERROR
    _LAST_ERROR = str(message)


def set_embed_backend(fn) -> None:
    """测试注入：替换向量后端（None 恢复按环境变量）。"""
    global _EMBED_INJECT
    _EMBED_INJECT = fn


def set_semantic_scorer(fn) -> None:
    """测试注入：替换模型打分器（None 恢复按环境变量）。"""
    global _SCORE_INJECT
    _SCORE_INJECT = fn


def reset_injections() -> None:
    set_embed_backend(None)
    set_semantic_scorer(None)


def _now_iso() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


# ----------------------------------------------------------------- 配置读取
def backend() -> str:
    b = (os.environ.get("MEMAGENT_EMBED_BACKEND") or "stub").strip().lower()
    return b if b in BACKENDS else "stub"


def model_name(backend_id: str | None = None) -> str:
    """当前档位对应的模型名（供状态显示与向量元数据）。"""
    b = backend_id or backend()
    if b == "openai":
        return os.environ.get("MEMAGENT_EMBED_MODEL", "").strip()
    if b == "local":
        return (os.environ.get("MEMAGENT_EMBED_LOCAL_MODEL") or DEFAULT_LOCAL_MODEL).strip()
    if b == "dsh":
        return "dsh-current"
    return ""


def produces_vectors(backend_id: str | None = None) -> bool:
    """该档位是否产生真实向量（决定 reembed 是否工作）。"""
    b = backend_id or backend()
    return b in VECTOR_BACKENDS or (b == "dsh" and host_embeddings_supported())


def host_embeddings_supported() -> bool:
    """桥探测到宿主 llm 服务有 embedding 能力时由插件注入 =1。"""
    return os.environ.get("MEMAGENT_EMBED_HOST_EMBEDDINGS", "").strip() == "1"


def llm_scoring_enabled() -> bool:
    """dsh 档「用当前模型给候选记忆打分」开关。"""
    return os.environ.get("MEMAGENT_EMBED_LLM_SCORE", "").strip() == "1"


def llm_trigger() -> str:
    """模型打分时机：weak（词面命中不足时）/ always（每轮）。"""
    return "always" if os.environ.get("MEMAGENT_EMBED_LLM_TRIGGER", "").strip() == "always" else "weak"


def llm_candidates() -> int:
    try:
        n = int(os.environ.get("MEMAGENT_EMBED_LLM_CANDIDATES", "30"))
    except ValueError:
        n = 30
    return max(10, min(100, n))


def _timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("MEMAGENT_EMBED_TIMEOUT", "30") or 30))
    except ValueError:
        return 30.0


# ----------------------------------------------------------------- 向量编码
def encode_vector(vec) -> str:
    """float32 little-endian → base64（512 维 ≈ 2.7KB 文本，几千节点对 SQLite 可接受）。"""
    values = [float(x) for x in (vec or [])]
    return base64.b64encode(struct.pack("<%df" % len(values), *values)).decode("ascii")


def decode_vector(text) -> list[float]:
    try:
        raw = base64.b64decode(str(text or ""))
        n = len(raw) // 4
        return list(struct.unpack("<%df" % n, raw[: n * 4]))
    except (ValueError, TypeError, struct.error):
        return []


# ----------------------------------------------------------------- 后端实现
def _http_embeddings(texts: list[str]) -> list[list[float]]:
    """OpenAI 兼容 POST {base}/embeddings。桥地址以 /v1 结尾 → /v1/embeddings。"""
    base = os.environ.get("MEMAGENT_EMBED_BASE_URL", "").strip()
    key = os.environ.get("MEMAGENT_EMBED_API_KEY", "")
    model = model_name()
    if not base or not model:
        raise EmbedError("embedding 端点未配置（需要地址与模型名）")
    payload = {"model": model, "input": texts}
    req = urllib.request.Request(
        base.rstrip("/") + "/embeddings",
        data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    # 会话级路由（与 llm.py 同口径）：桥据此跟随对话当前模型
    for env_name, header in (("MEMAGENT_LLM_PROVIDER", "X-Dafeiyu-Provider"),
                             ("MEMAGENT_LLM_MODEL_ROUTE", "X-Dafeiyu-Model"),
                             ("MEMAGENT_LLM_EFFORT", "X-Dafeiyu-Effort")):
        val = os.environ.get(env_name, "").strip()
        if val:
            req.add_header(header, val)
    try:
        with urllib.request.urlopen(req, timeout=_timeout()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise EmbedError(f"embedding 端点调用失败: {e}") from e
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise EmbedError("embedding 端点返回格式异常（data 数组长度不符）")
    out: list[list[float]] = []
    for item in sorted(data, key=lambda d: int(d.get("index", 0)) if isinstance(d, dict) else 0):
        vec = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(vec, list) or not vec:
            raise EmbedError("embedding 端点返回格式异常（缺少 embedding）")
        out.append([float(x) for x in vec])
    return out


def _load_local_model(name: str):
    """加载 fastembed 模型（进程内缓存）。HF 直连失败（国内网络常见）自动改试 hf-mirror。"""
    global _LOCAL_MODEL
    if _LOCAL_MODEL is not None and getattr(_LOCAL_MODEL, "_dafeiyu_model", None) == name:
        return _LOCAL_MODEL
    try:
        from fastembed import TextEmbedding  # type: ignore
    except ImportError:
        raise EmbedError("fastembed 未安装（本机 pip 可执行：pip install fastembed）") from None
    try:
        model = TextEmbedding(model_name=name)
    except Exception as first_err:  # noqa: BLE001 —— 尝试镜像兜底
        mirror = (os.environ.get("MEMAGENT_HF_ENDPOINT") or "https://hf-mirror.com").strip()
        prev = os.environ.get("HF_ENDPOINT")
        os.environ["HF_ENDPOINT"] = mirror
        try:
            model = TextEmbedding(model_name=name)
        except Exception as second_err:  # noqa: BLE001
            if prev is None:
                os.environ.pop("HF_ENDPOINT", None)
            else:
                os.environ["HF_ENDPOINT"] = prev
            raise EmbedError(
                f"本地模型加载失败：{second_err}（已改试 {mirror}；首次需能访问 HF 或镜像）"
            ) from first_err
    model._dafeiyu_model = name  # type: ignore[attr-defined]
    _LOCAL_MODEL = model
    return model


def _local_embeddings(texts: list[str]) -> list[list[float]]:
    """进程内 fastembed；未安装/模型下载失败由调用方退回词面。"""
    name = model_name() or DEFAULT_LOCAL_MODEL
    model = _load_local_model(name)
    return [list(map(float, v)) for v in model.embed(texts)]


def embed_texts(texts, db_path=DEFAULT_DB) -> list[list[float]] | None:
    """批量向量。任何失败返回 None；stub / 不支持向量配置的 dsh 档也返回 None。"""
    texts = [str(t or "") for t in (texts or [])]
    if not texts:
        return []
    if _EMBED_INJECT is not None:
        return _EMBED_INJECT(texts)
    b = backend()
    try:
        if b == "openai":
            return _http_embeddings(texts)
        if b == "local":
            return _local_embeddings(texts)
        if b == "dsh":
            if host_embeddings_supported():
                return _http_embeddings(texts)
            _set_error("宿主模型服务未提供 embedding 接口（dsh 档为占位；可开启「模型打分」）")
            return None
        _set_error("语义检索已关闭（stub）")
    except EmbedError as e:
        _set_error(str(e))
    except Exception as e:  # noqa: BLE001 —— 任何后端异常都不能抛回 recall
        _set_error(f"{type(e).__name__}: {e}")
    return None


# ----------------------------------------------------------------- 模型打分（dsh 档可选）
def semantic_scores(query: str, candidates: list[dict],
                    db_path=DEFAULT_DB) -> dict[int, float] | None:
    """一次便宜模型调用：给候选记忆打 0~1 「与这句话有没有关系」分。

    候选 = 词面/价值两路挑出的节点（调用方负责去重与截断）。返回 {node_id: score}；
    模型无输出/格式错/调用失败 → None（本轮退回词面）。BudgetExceeded 原样抛出。
    """
    cands = []
    seen = set()
    for c in candidates or []:
        try:
            nid = int(c["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if nid in seen:
            continue
        seen.add(nid)
        cands.append((nid, str(c.get("content") or "").strip()))
    text = str(query or "").strip()
    if not cands or not text:
        return {}
    if _SCORE_INJECT is not None:
        return _SCORE_INJECT(text, [{"id": i, "content": c} for i, c in cands])
    listing = "\n".join(f"[{i}] {c[:120]}" for i, c in cands)
    prompt = (
        "用户刚说了一句话。下面是几条候选记忆（编号列出）。请判断每条记忆与用户这句话"
        "是否有关系——换了说法也算有关系（例如「睡不着」与「失眠」），完全无关给 0。\n"
        '只输出 JSON，不要解释：{"scores": [{"id": 编号, "relevance": 0到1的小数}, ...]}\n'
        "每条候选都必须恰好出现一次。\n"
        f"用户的话：{text}\n"
        f"候选记忆：\n{listing}"
    )
    try:
        raw = llm.cheap_call(prompt).strip()
    except llm.BudgetExceeded:
        raise  # daily 墙钟预算耗尽必须让 run_daily 失败，不能静默降级
    except llm.LLMError as e:
        _set_error(f"模型打分失败: {e}")
        return None
    if not raw:
        _set_error("模型打分无输出（离线桩或空响应）")
        return None
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
    except ValueError:
        _set_error("模型打分返回的不是合法 JSON")
        return None
    rows = data.get("scores") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        _set_error("模型打分返回缺少 scores 数组")
        return None
    valid = {nid for nid, _ in cands}
    out: dict[int, float] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            nid = int(r.get("id"))
            score = float(r.get("relevance", 0.0))
        except (TypeError, ValueError):
            continue
        if nid in valid:
            out[nid] = max(0.0, min(1.0, score))
    return out


# ----------------------------------------------------------------- 余弦检索
def cosine_top_k(conn, q_vec, k: int = 50) -> list[dict]:
    """对带向量的 active 节点做余弦相似，返回 Top-K [{id, score}]（纯 Python，几千节点可接受）。

    只返回 score > 0 的节点：余弦 ≤ 0 意味着「无关」，若把无关节点也按名次塞进语义通道，
    RRF 会给它们白加一份名次分，扭曲另外两路的结果（真实模型的"无关"基线通常 >0，
    以后可加 sem_min_cos 参数按模型微调；当前以 0 为硬下限）。
    """
    q = [float(x) for x in (q_vec or [])]
    qn = math.sqrt(sum(x * x for x in q)) or 1.0
    out: list[dict] = []
    rows = conn.execute(
        "SELECT id, embedding FROM nodes WHERE status='active' AND embedding IS NOT NULL")
    for r in rows:
        v = decode_vector(r["embedding"])
        if len(v) != len(q):
            continue  # 维度不一致（换过模型）→ 跳过，等 reembed 重嵌
        vn = math.sqrt(sum(x * x for x in v)) or 1.0
        s = sum(a * b for a, b in zip(v, q)) / (qn * vn)
        out.append({"id": int(r["id"]), "score": round(s, 4)})
    out.sort(key=lambda x: (-x["score"], x["id"]))
    return [x for x in out if x["score"] > 0][: max(0, int(k))]


# ----------------------------------------------------------------- 向量回填
def reembed(db_path=DEFAULT_DB, limit: int | None = None, batch_size: int = 16) -> dict:
    """批量回填/重嵌 active 节点的向量（daily 步骤或手动「重建向量」）。

    - 只对产生向量的档位工作；其余档位直接 skipped（已有向量不删除，再切回免重建）。
    - 待办 = embedding 为空，或 embedding_model 与当前档位/模型不一致（换模型 → 全量重嵌）。
    - 分批调用后端，整次只加载一次本地模型；任一批失败记 failed，不中断其余批次。
    """
    b = backend()
    if not produces_vectors(b):
        return {"skipped": True, "reason": f"backend={b} 不产生向量", "backend": b}
    current = f"{b}:{model_name(b)}"
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, content FROM nodes WHERE status='active' "
            "AND (embedding IS NULL OR embedding_model IS NULL OR embedding_model != ?) "
            "ORDER BY id", (current,)).fetchall()
        total_active = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active'").fetchone()[0]
    finally:
        conn.close()
    todo = [dict(r) for r in rows]
    if limit is not None:
        todo = todo[: max(0, int(limit))]
    embedded, failed, dim = 0, 0, 0
    for i in range(0, len(todo), max(1, int(batch_size))):
        chunk = todo[i:i + max(1, int(batch_size))]
        vecs = embed_texts([c["content"] for c in chunk], db_path=db_path)
        if not vecs or len(vecs) != len(chunk):
            failed += len(chunk)
            continue
        conn = db.connect(db_path)
        try:
            for c, v in zip(chunk, vecs):
                dim = len(v)
                conn.execute(
                    "UPDATE nodes SET embedding=?, embedding_model=?, embedding_dim=? WHERE id=?",
                    (encode_vector(v), current, dim, c["id"]))
            conn.commit()
        finally:
            conn.close()
        embedded += len(chunk)
    conn = db.connect(db_path)
    try:
        ts = _now_iso()
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (CORPUS_MODEL_KEY, current))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (CORPUS_DIM_KEY, str(dim or _corpus_dim(conn))))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (LAST_REEMBED_KEY, ts))
        pending = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active' "
            "AND (embedding IS NULL OR embedding_model IS NULL OR embedding_model != ?)",
            (current,)).fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    result = {"skipped": False, "backend": b, "model": current, "embedded": embedded,
              "failed": failed, "pending": pending, "active": total_active,
              "dim": dim or 0, "at": ts}
    if failed:
        result["error"] = _LAST_ERROR
    return result


def _corpus_dim(conn) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (CORPUS_DIM_KEY,)).fetchone()
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


# ----------------------------------------------------------------- 状态 / 自检
def _deps() -> dict:
    out = {}
    for mod in ("fastembed", "numpy", "onnxruntime"):
        try:
            __import__(mod)
            out[mod] = True
        except Exception:  # noqa: BLE001 —— 缺依赖是常态，不是错误
            out[mod] = False
    return out


def _has_module(name: str) -> bool:
    """依赖是否可导入（find_spec 不真正加载模块，快且不触发副作用）。"""
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def status(db_path=DEFAULT_DB) -> dict:
    """只读状态（插件页「语义检索」卡与 status 命令用）。库未初始化时计数归零。"""
    b = backend()
    conn = db.connect(db_path)
    try:
        try:
            vectored = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE status='active' AND embedding IS NOT NULL"
            ).fetchone()[0]
            active = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE status='active'").fetchone()[0]
            meta = {r["key"]: r["value"] for r in conn.execute(
                "SELECT key, value FROM meta WHERE key IN (?,?,?)",
                (CORPUS_MODEL_KEY, CORPUS_DIM_KEY, LAST_REEMBED_KEY))}
        except sqlite3.OperationalError:
            vectored = active = 0
            meta = {}
    finally:
        conn.close()
    return {
        "backend": b,
        "model": model_name(b),
        "produces_vectors": produces_vectors(b),
        "host_embeddings": host_embeddings_supported(),
        "llm_scoring": llm_scoring_enabled(),
        "llm_trigger": llm_trigger(),
        "llm_candidates": llm_candidates(),
        "dim": int(meta.get(CORPUS_DIM_KEY) or 0),
        "vectored": vectored,
        "active": active,
        "corpus_model": meta.get(CORPUS_MODEL_KEY) or "",
        "last_reembed": meta.get(LAST_REEMBED_KEY),
        "deps": _deps(),
        "error": _LAST_ERROR,
    }


def test(db_path=DEFAULT_DB) -> dict:
    """各档最小自检：向量档做一次 1 条文本的 embedding；dsh 档做一次模型打分；stub 直接报告关闭。"""
    b = backend()
    t0 = time.monotonic()
    if produces_vectors(b):
        vecs = embed_texts(["大肥鱼语义检索自检"], db_path=db_path)
        ms = round((time.monotonic() - t0) * 1000)
        if vecs and vecs[0]:
            return {"ok": True, "backend": b, "model": model_name(b),
                    "dim": len(vecs[0]), "ms": ms}
        return {"ok": False, "backend": b, "model": model_name(b), "ms": ms,
                "error": _LAST_ERROR or "端点无返回"}
    if b == "dsh":
        if not llm_scoring_enabled():
            return {"ok": False, "backend": b, "ms": 0,
                    "error": "宿主模型服务未提供 embedding 接口，且「模型打分」未开启（这档当前为占位）"}
        scores = semantic_scores(
            "我最近失眠",
            [{"id": 0, "content": "他说最近睡不着，凌晨三点还醒着"},
             {"id": 1, "content": "周末去爬山，天气很好"}],
            db_path=db_path)
        ms = round((time.monotonic() - t0) * 1000)
        if scores is None:
            return {"ok": False, "backend": b, "mode": "llm_scoring", "ms": ms,
                    "error": _LAST_ERROR or "模型无输出"}
        return {"ok": True, "backend": b, "mode": "llm_scoring", "ms": ms,
                "scores": {str(k): v for k, v in scores.items()}}
    return {"ok": False, "backend": "stub", "ms": 0, "error": "语义检索已关闭"}


# ----------------------------------------------------------------- 一键配置本地模型
def install_local(dep: str = "fastembed") -> dict:
    """一键配置「本地模型」档的第一步：确保依赖可导入（缺则 pip 安装）。

    插件页的「一键配置」按钮会先调这里，成功后把档位切到 local 并跑一次 embed test
    （首次 test 会触发模型下载）。失败不抛异常：返回 {ok:false, steps, error}，
    由 UI 展示每一步与替代路线（改用「扫描本机」连接 Ollama 等本地服务）。
    pip 先按当前环境默认源安装，失败再换清华镜像重试一次（国内网络常见需要）。
    """
    steps: list[dict] = []
    if _has_module(dep):
        steps.append({"name": "依赖检查", "ok": True, "detail": f"{dep} 已安装"})
        return {"ok": True, "steps": steps, "deps": _deps()}
    steps.append({"name": "依赖检查", "ok": True, "detail": f"{dep} 未安装，开始安装（可能需要几分钟）"})
    attempts = [
        ("默认源", []),
        ("清华镜像", ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple",
                      "--trusted-host", "pypi.tuna.tsinghua.edu.cn"]),
    ]
    last_err = ""
    for label, extra in attempts:
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
               "--no-input", *extra, dep]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=240)
        except subprocess.TimeoutExpired:
            last_err = "pip 安装超时（240s）"
            steps.append({"name": f"pip install（{label}）", "ok": False, "detail": last_err})
            continue
        except OSError as e:
            last_err = f"无法启动 pip: {e}"
            steps.append({"name": f"pip install（{label}）", "ok": False, "detail": last_err})
            continue
        tail = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()[-500:]
        if r.returncode == 0:
            steps.append({"name": f"pip install（{label}）", "ok": True, "detail": tail[-160:]})
            break
        last_err = tail[-300:] or f"pip 退出码 {r.returncode}"
        steps.append({"name": f"pip install（{label}）", "ok": False, "detail": last_err})
    ok = _has_module(dep)
    deps = _deps()
    if ok:
        steps.append({"name": "依赖检查", "ok": True, "detail": f"{dep} 可导入"})
    return {"ok": ok, "steps": steps, "deps": deps,
            "error": "" if ok else (last_err or f"安装后仍无法导入 {dep}")}
