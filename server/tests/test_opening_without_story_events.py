"""开场判断：事件流里只有 system 事件（导语、抵达提示、生成中断提示）时仍算开场。

回归背景：开场白生成失败后点「重新生成」，事件流只剩 3 条 system 事件。旧逻辑用
``not events`` 判开场 → 走「拼历史」分支 → system 事件全被过滤 → 发给模型的只有 system
消息，Gemini 返回 400（contents is not specified）；每次失败再落一条中断提示，永远回不到开场。
"""

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import context as ctx
from app.ai.provider import FALLBACK_USER_TURN, ensure_conversation_turn
from app.models import EventLog
from app.models.base import Base
from app.services import chat_service, session_service
from tests._kp_context_corpus import _char, _mates, _module, _session
from tests.test_chat_service import _patch_runtime, _seed_session
from tests.text_commands import loop_from_stream_fake


def _system_events() -> list[EventLog]:
    texts = ["在陌生的山中醒来。", "—— 抵达 醒来的地方 ——", "（重新生成中断，请重试）"]
    return [
        EventLog(session_id="sess-1", sequence_num=i + 1, event_type="system",
                 actor_name="系统", content=t)
        for i, t in enumerate(texts)
    ]


def _kwargs(events):
    return dict(session=_session(), module=_module(), player_char=_char("陈守一"),
                events=events, teammates=_mates())


def test_只有系统事件时不算剧情已开始():
    assert not ctx.has_story_events([])
    assert not ctx.has_story_events(_system_events())
    ooc = EventLog(session_id="sess-1", sequence_num=9, event_type="ooc", content="稍等")
    assert not ctx.has_story_events([*_system_events(), ooc])
    dice = EventLog(session_id="sess-1", sequence_num=9, event_type="dice", content="1d100=42")
    assert ctx.has_story_events([*_system_events(), dice])


def test_只有系统事件时按开场装配且带用户回合():
    msgs = ctx.build_kp_context(**_kwargs(_system_events()))
    assert any(m["role"] != "system" for m in msgs), "必须至少有一条非 system 消息"
    # 与真正的开场（空事件流）装配完全一致
    assert msgs == ctx.build_kp_context(**_kwargs([]))
    assert ctx.KP_OPENING_PROMPT in "".join(
        str(m["content"]) for m in msgs if m["role"] == "user"
    )


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_开场失败后重新生成按开场跑(db_factory, monkeypatch):
    _patch_runtime(monkeypatch, db_factory)
    planner_calls: list = []
    seen: list[list[dict]] = []

    async def fake_run_turn_planner(llm, messages):
        planner_calls.append(messages)
        return chat_service.turn_planner.TurnPlan()

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        seen.append(list(messages))
        result[0] = "山风把雾吹散了一角。"
        result[1] = result[0]
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_run_turn_planner)
    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)
    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    for text in ("在陌生的山中醒来。", "—— 抵达 醒来的地方 ——", "（重新生成中断，请重试）"):
        session_service.add_event(db, session_id, "system", text, actor_name="系统")

    asyncio.run(chat_service.run_regenerate_generation(session_id))

    assert seen, "KP 叙事应被调用"
    assert any(m["role"] != "system" for m in seen[0]), "发给模型的消息不能全是 system"
    assert not planner_calls, "开场不跑回合 planner"


def test_纯system请求补一条用户回合():
    only_sys = [{"role": "system", "content": "你是 KP"}]
    out = ensure_conversation_turn(only_sys)
    assert out[-1] == {"role": "user", "content": FALLBACK_USER_TURN}
    assert only_sys == [{"role": "system", "content": "你是 KP"}], "不改调用方列表"
    normal = [*only_sys, {"role": "user", "content": "我推门"}]
    assert ensure_conversation_turn(normal) is normal
