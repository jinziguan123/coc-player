"""真歧义澄清闭环（Phase 3）：clarify_intent 工具挂确认卡、收束本轮、澄清不耗回合。"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import tools as kp_tools
from app.ai.turn_planner import TurnPlan
from app.models import GameSession
from app.models.base import Base
from app.services import (
    chat_service,
    kp_tool_loop,
    session_service,
    turn_effects,
    turn_orchestrator,
    turn_pipeline,
)
from tests.test_kp_tool_loop import _call, _FakeToolLLM, _seed, _text


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'clarify.db'}", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


QUESTION = "眼前有两扇门，你是想先推开左边的铁门，还是右边的木门？"


def _run(db, script):
    session_id, session, module, hero = _seed(db)
    llm = _FakeToolLLM([script, [_text("不该走到这一步。")]])
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=["", "", [], [], []],
    )
    result = ["", "", [], [], []]

    async def _go():
        return [
            c async for c in chat_service._run_kp_agent_loop(
                llm, [{"role": "system", "content": "KP"}], result, execute, plan=None,
            )
        ]

    return session_id, llm, asyncio.run(_go())


def _clarify_chunks(chunks):
    return [c for c in chunks if (c.metadata or {}).get("kind") == "clarify_intent"]


def test_clarify_tool_suspends_turn_with_card(db_factory):
    db = db_factory()
    session_id, llm, chunks = _run(db, [
        _call("clarify_intent", {"question": QUESTION, "options": ["推开铁门", "推开木门"], "scope": "target"}),
    ])
    assert len(llm.calls) == 1                         # 挂卡后不再继续生成
    cards = _clarify_chunks(chunks)
    assert len(cards) == 1
    meta = cards[0].metadata
    assert meta["question"] == QUESTION and meta["options"] == ["推开铁门", "推开木门"]
    assert meta["scope"] == "target"
    gs = db.get(GameSession, session_id)
    assert (gs.turn_state or {}).get(turn_effects.CLARIFY_PENDING_KEY)
    # 落库事件可重放（重连后卡片仍在）
    events = session_service.get_session_events(db, session_id)
    assert any((e.metadata_ or {}).get("clarify_intent") for e in events)


def test_text_directive_equivalent_to_native_call(db_factory):
    """文本降级 [CLARIFY_INTENT: ...] 与原生工具调用等价。"""
    db = db_factory()
    _sid, _llm, chunks = _run(db, [
        _text(f"[CLARIFY_INTENT: question={QUESTION.replace('，', '；')}, options=推开铁门|推开木门]"),
    ])
    cards = _clarify_chunks(chunks)
    assert len(cards) == 1
    assert cards[0].metadata["options"] == ["推开铁门", "推开木门"]


def test_options_capped_and_question_required():
    norm, err = kp_tools.validate_tool_arguments(
        kp_tools.TOOLS_BY_NAME["clarify_intent"].parameters,
        {"question": "q", "options": "a|b|c|d|e"},
    )
    assert err is None and norm["options"] == ["a", "b", "c", "d", "e"]
    assert turn_effects.MAX_CLARIFY_OPTIONS == 4
    calls = kp_tool_loop._tool_calls_from_text("[CLARIFY_INTENT: 你是想开哪扇门？]")
    assert calls and calls[0].arguments == {"question": "你是想开哪扇门？"}


def test_clarify_skips_all_post_effects(db_factory, monkeypatch):
    """澄清挂起：敌攻 / SAN / 物品 / 剧情标志等后置副作用一律不跑。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    pre_gen_seq = session_service.get_next_sequence_num(db, session_id) - 1
    turn_effects._exec_clarify_intent(db, session_id, session, module, {"question": QUESTION}, hero)
    plan = TurnPlan(
        combat={"should_start": True, "enemies": ["怪物"]},
        sanity={"trigger": True, "source": "腐尸"},
        items_gained=[{"name": "钥匙"}],
    )
    called: list[str] = []

    async def _spy(*a, **kw):
        called.append("effect")
        if False:
            yield None

    for name in (
        "_ensure_planned_combat", "_ensure_narrated_combat", "_ensure_planned_sanity",
        "_ensure_planned_items", "_ensure_planned_scene", "_ensure_scene_entry_checks",
    ):
        monkeypatch.setattr(turn_orchestrator, name, _spy)
    monkeypatch.setattr(turn_orchestrator.room_hub, "broadcast", lambda sid, c: None)
    asyncio.run(turn_orchestrator._run_post_effects(
        db, session_id, session, module, hero, [], None,
        allowed=turn_pipeline.TurnSpec.for_entry("regular").effects, plan=plan,
        pre_gen_seq=pre_gen_seq, combat_before=False,
    ))
    assert called == []


def test_clarify_pending_consumed_once_so_madness_does_not_tick_twice(db_factory):
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    turn_effects._exec_clarify_intent(db, session_id, session, module, {"question": QUESTION}, hero)
    gs = db.get(GameSession, session_id)
    assert turn_effects.consume_clarify_pending(db, gs) is True
    assert turn_effects.consume_clarify_pending(db, gs) is False


def test_spoiler_question_is_blocked(db_factory, monkeypatch):
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    monkeypatch.setattr(
        turn_effects.npc_identity, "sanitize_player_check_text", lambda *a, **kw: "",
    )
    chunks, note = turn_effects._exec_clarify_intent(
        db, session_id, session, module, {"question": "你要去找藏在地窖里的食尸鬼吗？"}, hero,
    )
    assert chunks == [] and "尚未得知" in note
