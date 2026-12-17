"""流式 usage 一次请求只记一次账。

回归背景：Gemini 的 OpenAI 兼容端在多个流式块里都带 usage。此前「见到就累加」把 planner 的
一次调用记成 34 次 / 入 38 万 token，计入回合预算后 KP 叙事第一次请求就被 BudgetExceeded 拦下。
"""

import asyncio
import json

import pytest

from app.ai import call_budget, usage_tracker
from app.ai.providers.openai_compat import OpenAICompatProvider
from tests.test_stream_stall import _Client, _Resp

_USAGE = {"prompt_tokens": 11000, "completion_tokens": 400, "total_tokens": 11400}


def _chunk(piece: str | None, usage: dict | None) -> str:
    body: dict = {"choices": [{"delta": {"content": piece}}] if piece else []}
    if usage:
        body["usage"] = usage
    return "data: " + json.dumps(body)


def _gemini_style_lines() -> list[str]:
    """每块都带同一份 usage（Gemini 兼容端的形态），外加一块收尾。"""
    return [_chunk(p, _USAGE) for p in ("山", "风", "起")] + [_chunk(None, _USAGE), "data: [DONE]"]


def _provider(lines: list[str]) -> OpenAICompatProvider:
    p = OpenAICompatProvider(model="m", base_url="http://x", api_key="k")
    p._client = _Client(_Resp(lines))
    return p


async def _with_budget(fn):
    usage_tracker._acc.set(usage_tracker._zero())
    with call_budget.scope(max_calls=10, max_tokens=10**9, seconds=60) as budget:
        text = await fn()
        return text, usage_tracker.snapshot(), budget.tokens


async def _drain_stream_chat(p):
    return "".join([d.text async for d in p.stream_chat([{"role": "user", "content": "x"}])
                    if d.kind == "text"])


async def _drain_stream(p):
    return "".join([t async for t in p.stream([{"role": "user", "content": "x"}])])


@pytest.mark.parametrize("call", [
    lambda p: p.complete([{"role": "user", "content": "x"}]),
    _drain_stream_chat,
    _drain_stream,
    lambda p: p.complete_vision("看图", []),
], ids=["complete", "stream_chat", "stream", "complete_vision"])
def test_每块都带usage时只记一次(call):
    p = _provider(_gemini_style_lines())
    text, snap, budget_tokens = asyncio.run(_with_budget(lambda: call(p)))
    assert text == "山风起"
    assert snap["calls"] == 1
    assert snap["prompt_tokens"] == 11000
    assert budget_tokens == 11400, "计入回合预算的也只能是一次的量"
    assert p.last_usage == _USAGE


def test_只在收尾块带usage时照常记账():
    lines = [_chunk("好", None), _chunk(None, _USAGE), "data: [DONE]"]
    p = _provider(lines)
    _, snap, budget_tokens = asyncio.run(_with_budget(lambda: _drain_stream_chat(p)))
    assert snap["calls"] == 1 and budget_tokens == 11400


def test_累计型usage取最后一份():
    grow = [{"prompt_tokens": 100, "completion_tokens": n, "total_tokens": 100 + n} for n in (1, 2, 3)]
    lines = [_chunk(p, u) for p, u in zip("一二三", grow)] + ["data: [DONE]"]
    p = _provider(lines)
    _, snap, _ = asyncio.run(_with_budget(lambda: _drain_stream_chat(p)))
    assert snap["calls"] == 1 and snap["completion_tokens"] == 3
