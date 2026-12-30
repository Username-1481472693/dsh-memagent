"""阶段二：模型调用适配器（按规格做分级）。

分级：
- cheap_call(prompt) -> str  : 筛选、打标签、候选识别、临时意图保留判断（便宜模型）
- strong_call(prompt) -> str : 根叙事修订、真伪判定、主动开场白/目标生成（强模型）

接线（默认方案 A：agent 自带适配器）：
- 默认 backend="stub"：离线确定性桩，返回空串，供无网/测试环境；调用方需容忍空串。
- 设 MEMAGENT_LLM_BACKEND=openai（或 http）并提供 MEMAGENT_LLM_BASE_URL /
  MEMAGENT_LLM_API_KEY / MEMAGENT_LLM_MODEL 时，走 OpenAI 兼容 /chat/completions。
- 测试可用 set_cheap_backend / set_strong_backend 在进程内注入假后端。

注意：本模块只负责“怎么调”，不负责“prompt 怎么写”（由 hooks / consolidate 生成）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

__all__ = [
    "LLMError", "BudgetExceeded", "cheap_call", "strong_call",
    "set_cheap_backend", "set_strong_backend", "reset_backends",
    "set_deadline",
]


class LLMError(RuntimeError):
    """模型调用失败（网络/格式/配置）。调用方应降级处理，不要崩溃。"""


class BudgetExceeded(LLMError):
    """0.1.2：整个 daily 的墙钟预算已用完。

    与普通 LLMError 不同：**不能被各步静默降级**——必须一路抛到 run_daily，
    让本次 daily 以失败告终（未消费 turn 保留、今天不再自动重试），
    而不是在预算耗尽后用空结果把 turn 标记成「已整理」。
    """


_cheap_backend = None
_strong_backend = None
# 0.1.2：整个 daily 的墙钟截止时间（monotonic 秒）。设置后任何一次模型调用
# 都按「剩余时间」收紧超时；剩余不足 _MIN_CALL_BUDGET 时直接 LLMError，
# 让各步按既有降级路径快速走完（返回默认值），而不是每步各等满 120 秒。
_DEADLINE = None
_MIN_CALL_BUDGET = 2.0


def set_deadline(seconds: float | None) -> None:
    """设置/清除全局模型调用截止（秒）；None 表示不限制。"""
    global _DEADLINE
    if seconds is None:
        _DEADLINE = None
    else:
        _DEADLINE = time.monotonic() + max(0.0, float(seconds))


def _remaining() -> float | None:
    if _DEADLINE is None:
        return None
    return _DEADLINE - time.monotonic()


def _http_chat(base_url: str, api_key: str, model: str, prompt: str,
               temperature: float = 0.0, timeout: float = 30.0) -> str:
    remaining = _remaining()
    if remaining is not None:
        if remaining < _MIN_CALL_BUDGET:
            raise BudgetExceeded("模型调用预算已用完（daily 截止时间到）")
        timeout = min(timeout, remaining)
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": [{"role": "user", "content": prompt}],
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    # 会话级路由：插件把当前会话的 provider/model/effort 放进环境变量，
    # 这里转成桥认识的请求头，让每次记忆调用都跟着对话当前选择走。
    route_provider = os.environ.get("MEMAGENT_LLM_PROVIDER", "").strip()
    route_model = os.environ.get("MEMAGENT_LLM_MODEL_ROUTE", "").strip()
    route_effort = os.environ.get("MEMAGENT_LLM_EFFORT", "").strip()
    if route_provider:
        req.add_header("X-Dafeiyu-Provider", route_provider)
    if route_model:
        req.add_header("X-Dafeiyu-Model", route_model)
    if route_effort:
        req.add_header("X-Dafeiyu-Effort", route_effort)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError,
            UnicodeDecodeError) as e:
        # OSError 覆盖 socket.timeout / 连接重置等 urllib 不包装的错误：
        # 任何网络/解析失败都归一化为 LLMError，调用方才能统一降级不崩溃。
        raise LLMError(f"模型调用失败: {e}") from e
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"模型响应格式异常: {e}") from e
    return (content or "").strip()


def _make_backend(tier: str):
    backend = os.environ.get("MEMAGENT_LLM_BACKEND", "stub").strip().lower()
    if backend in ("", "stub", "offline"):
        def _stub(prompt: str) -> str:
            return ""
        return _stub

    base = os.environ.get("MEMAGENT_LLM_BASE_URL", "").strip()
    if not base:
        raise LLMError("backend 非 stub 但未配置 MEMAGENT_LLM_BASE_URL")
    key = os.environ.get("MEMAGENT_LLM_API_KEY", "")
    model = (os.environ.get(f"MEMAGENT_LLM_{tier.upper()}_MODEL")
             or os.environ.get("MEMAGENT_LLM_MODEL", "gpt-4o-mini"))
    try:
        timeout = float(os.environ.get("MEMAGENT_LLM_TIMEOUT", "120") or 120)
    except ValueError:
        timeout = 120.0

    def _call(prompt: str) -> str:
        return _http_chat(base, key, model, prompt, timeout=timeout)

    return _call


def cheap_call(prompt: str) -> str:
    global _cheap_backend
    if _cheap_backend is None:
        _cheap_backend = _make_backend("cheap")
    return _cheap_backend(prompt)


def strong_call(prompt: str) -> str:
    global _strong_backend
    if _strong_backend is None:
        _strong_backend = _make_backend("strong")
    return _strong_backend(prompt)


def set_cheap_backend(fn) -> None:
    global _cheap_backend
    _cheap_backend = fn


def set_strong_backend(fn) -> None:
    global _strong_backend
    _strong_backend = fn


def reset_backends() -> None:
    """恢复为按环境变量懒构造（测试收尾用）。"""
    global _cheap_backend, _strong_backend
    _cheap_backend = None
    _strong_backend = None
