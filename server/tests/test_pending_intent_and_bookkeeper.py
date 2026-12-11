"""跨投骰的条件意图闭环（Phase 2.1）。

1. dice_check / roll_dice 携带 condition_plan → 私存于 pending，公开事件与 SSE 一律不含（防剧透 / UI 污染）；
   投骰续写 prompt 回灌该条件方案；
2. 技能检定带条件移动（「如果侦查没发现陷阱我就走进拱门」）→ 检定结算后 conditional 拦截释放；
3. 工具循环：主 KP 发检定没带条件方案时，从本轮意图帧透传。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai.provider import ToolCall
from app.ai.turn_planner import TurnPlan
from app.application.movement_state import MoveRecord
from app.models.base import Base
from app.services import (
    kp_tool_loop,
    movement,
    session_service,
    turn_effects,
    turn_orchestrator,
)
from tests.test_roll_dice_intent import _seed


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'intent.db'}", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)

CONDITION = "掷出1 -> 走大路；掷出2 -> 走小路"


def _no_private(chunks, db, session_id):
    for c in chunks:
        assert "condition_plan" not in (c.metadata or {})
    for ev in session_service.get_session_events(db, session_id):
        assert "condition_plan" not in (ev.metadata_ or {})


def test_roll_dice_condition_plan_private_and_fed_back(db_factory, monkeypatch):
    db = db_factory()
    module, hero, session = _seed(db)
    chunks, _descs, pending, err = asyncio.run(turn_effects._exec_roll_dice(
        db, session.id, session, module,
        {"notation": "1d2", "reason": "1 往大路走，2 往小路走", "condition_plan": CONDITION},
        hero, [],
    ))
    assert pending and not err
    check_id = chunks[0].metadata["id"]
    assert session_service.get_pending_check(db, session.id, check_id)["condition_plan"] == CONDITION
    _no_private(chunks, db, session.id)

    captured: dict = {}

    async def fake_run_kp_turn(db_inner, sid, gs, mod, pc, others, prompt, **kwargs):
        captured["prompt"] = prompt

    async def fake_noop(*a, **kw):
        return None

    broadcasts: list = []
    monkeypatch.setattr("app.database.SessionLocal", db_factory)
    monkeypatch.setattr(turn_orchestrator, "_drain_housekeeping", fake_noop)
    monkeypatch.setattr(turn_orchestrator, "_run_kp_turn", fake_run_kp_turn)
    monkeypatch.setattr(turn_orchestrator.room_hub, "broadcast", lambda sid, c: broadcasts.append(c))
    asyncio.run(turn_orchestrator.run_roll_generation(session.id, check_id))

    assert "【玩家本轮预先声明的条件方案】" in captured["prompt"]
    assert CONDITION in captured["prompt"]
    _no_private(broadcasts, db_factory(), session.id)


def test_dice_check_condition_plan_releases_conditional_move(db_factory, monkeypatch):
    db = db_factory()
    module, hero, session = _seed(db)
    session.turn_state = {
        movement.MOVES_KEY: [
            MoveRecord.new(
                anchor=1, status="conditional", mover_ids=(hero.id,), mover_names=(hero.name,),
                origin="scene_fork", target="scene_main_road", exit="大路",
            ).to_record(),
        ],
    }
    db.commit()
    condition = "侦查没发现陷阱 -> 走进大路"
    chunks, _descs, pending, _ok = asyncio.run(turn_effects._exec_dice_check(
        db, session.id, session, module,
        {"skill": "侦查", "reason": "看看路面", "condition_plan": condition}, hero, [],
    ))
    assert pending
    check_id = chunks[0].metadata["id"]
    check = session_service.get_pending_check(db, session.id, check_id)
    assert check["condition_plan"] == condition
    _no_private(chunks, db, session.id)

    captured: dict = {}

    async def fake_run_kp_turn(db_inner, sid, gs, mod, pc, others, prompt, **kwargs):
        captured["prompt"] = prompt
        captured["guard"], _ = movement.tool_guard(gs, "scene_main_road", [pc])

    monkeypatch.setattr(turn_orchestrator, "_run_kp_turn", fake_run_kp_turn)
    monkeypatch.setattr(turn_orchestrator.room_hub, "broadcast", lambda sid, c: None)
    result = SimpleNamespace(tier="regular", outcome="success", description="35/50")
    asyncio.run(turn_orchestrator._settle_rolled_check(
        db, session.id, session, module, hero, [],
        check=check, result=result, skill="侦查", difficulty="normal", source="", disp_name=hero.name,
    ))
    assert condition in captured["prompt"]
    assert "条件尚未满足" not in (captured["guard"] or "")


def test_tool_loop_attaches_condition_plan_from_intent():
    plan = TurnPlan(intent={"mode": "conditional_plan", "condition_plan": CONDITION}, check={"notation": "1d2"})
    tc = ToolCall(id="c1", name="roll_dice", arguments={"notation": "1d2", "reason": "选路"})
    kp_tool_loop._attach_condition_plan(tc, plan)
    assert tc.arguments["condition_plan"] == CONDITION
    # 主 KP 自己写了条件方案就不覆盖
    tc2 = ToolCall(id="c2", name="dice_check", arguments={"skill": "聆听", "condition_plan": "自定"})
    kp_tool_loop._attach_condition_plan(tc2, plan)
    assert tc2.arguments["condition_plan"] == "自定"
    # 与检定无关的工具不碰
    tc3 = ToolCall(id="c3", name="scene_change", arguments={"scene_id": "x"})
    kp_tool_loop._attach_condition_plan(tc3, plan)
    assert "condition_plan" not in tc3.arguments


def test_plan_fallback_call_carries_condition_plan():
    plan = TurnPlan(
        requires_check=True,
        check={"skill": "聆听", "condition_plan": "门后没动静 -> 直接推门进去"},
    )
    call = kp_tool_loop._plan_check_call(plan)
    assert call.arguments["condition_plan"] == "门后没动静 -> 直接推门进去"


# ── Phase 2.2：事前意图规划 / 事后结构化记账 ──────────────────────────────


def _split_on():
    from app import agent_settings

    agent_settings.update({"split_bookkeeper": True})


def _clue_seed(db):
    from app.models import Module

    module, hero, session = _seed(db)
    mod = db.get(Module, module.id)
    mod.clues = [
        {"id": "c_mark", "name": "树干刻痕", "description": "树皮上新刻的箭头", "location": "scene_fork"},
        {"id": "c_bone", "name": "碎骨", "description": "草丛里的碎骨", "location": "scene_fork"},
    ]
    mod.endings = [{"id": "end_escape", "name": "逃离山道", "when": "调查员走出山道"}]
    db.commit()
    return mod, hero, session


def test_pre_turn_prompt_drops_bookkeeping_sections(db_factory):
    from app.ai import turn_planner

    db = db_factory()
    module, hero, session = _clue_seed(db)
    session_service.add_event(db, session.id, "action", "我看看岔路", actor_id=hero.id, actor_name=hero.name)
    events = session_service.get_session_events(db, session.id)
    full = turn_planner.build_turn_plan_messages(session, module, hero, events, pre_turn_only=False)
    pre = turn_planner.build_turn_plan_messages(session, module, hero, events, pre_turn_only=True)
    assert "items_gained/items_lost：" in full[1]["content"]
    assert "items_gained/items_lost：" not in pre[1]["content"]
    assert "endings 是模组写明的结局分支" not in pre[1]["content"]
    assert '"endings"' not in pre[1]["content"] and '"plot_hooks"' not in pre[1]["content"]
    assert "<<BK>>" not in full[1]["content"] and "<<BK>>" not in pre[1]["content"]
    assert len(pre[1]["content"]) < len(full[1]["content"])
    assert "叙事前·意图与门控" in pre[0]["content"]


def test_strip_bookkeeping_consumes_stored_direction():
    from app.ai.turn_planner import TurnPlan, strip_bookkeeping

    plan = TurnPlan(
        items_gained=[{"name": "钥匙"}], ending={"reached_id": "e1"},
        scene_policy={"set_flags": ["f1"]}, direction={"pacing": "release"},
    )
    strip_bookkeeping(plan, {"next_direction": {"pacing": "tighten", "nudge": "让脚步声更近"}})
    assert plan.items_gained == [] and plan.ending.reached_id == ""
    assert plan.scene_policy.set_flags == []
    assert plan.direction.pacing == "tighten" and plan.direction.nudge == "让脚步声更近"


class _FakeBookkeeperLLM:
    def __init__(self, payload: dict):
        self.payload = payload
        self.messages = None

    async def complete(self, messages, temperature=0.7, max_tokens=None, response_format=None):
        import json as _json

        self.messages = messages
        return _json.dumps(self.payload, ensure_ascii=False)


def test_post_turn_bookkeeper_records_only_aired_facts(db_factory, monkeypatch):
    """记账器按实际播出的叙事登记：写到的线索入账、没写到的绝不提前标 known；物品与下一轮节奏落地。"""
    from app.ai.turn_planner import TurnPlan
    from app.models import GameSession

    _split_on()
    db = db_factory()
    module, hero, session = _clue_seed(db)
    session_service.add_event(db, session.id, "action", "我摸摸树干", actor_id=hero.id, actor_name=hero.name)
    pre_gen_seq = session_service.get_next_sequence_num(db, session.id) - 1
    session_service.add_event(
        db, session.id, "narration", "你的指腹摸到树皮上一道新刻的箭头，指向大路。", actor_name="KP",
    )
    fake = _FakeBookkeeperLLM({
        "revealed_clue_ids": ["c_mark"], "clue_reveal_level": "direct",
        "items_gained": [{"name": "小刀", "who": hero.name}],
        "next_direction": {"pacing": "tighten", "spotlight": [hero.name]},
    })
    monkeypatch.setattr(turn_orchestrator, "get_fast_llm", lambda: fake)
    plan = TurnPlan(clue_policy={"action_matches_clue": True, "candidate_clue_ids": ["c_mark", "c_bone"]})

    merged = asyncio.run(turn_orchestrator._post_turn_bookkeeping(
        db, session.id, session, module, hero, [], plan, pre_gen_seq,
    ))

    ws = db.get(GameSession, session.id).world_state or {}
    ledger = ws.get("clue_ledger") or {}
    assert ledger.get("c_mark", {}).get("status") == "known"
    assert "c_bone" not in ledger                 # KP 没写到的线索不提前入账
    assert [it.name for it in merged.items_gained] == ["小刀"]
    assert ws.get("next_direction", {}).get("pacing") == "tighten"
    # 记账器只看到本轮已播出的事实
    user = fake.messages[-1]["content"]
    assert "新刻的箭头" in user and "aired_this_turn" in user


def test_post_turn_bookkeeper_noop_when_disabled(db_factory, monkeypatch):
    from app.ai.turn_planner import TurnPlan

    db = db_factory()
    module, hero, session = _clue_seed(db)
    monkeypatch.setattr(turn_orchestrator, "get_fast_llm", lambda: (_ for _ in ()).throw(AssertionError))
    plan = TurnPlan()
    assert asyncio.run(turn_orchestrator._post_turn_bookkeeping(
        db, session.id, session, module, hero, [], plan, 0,
    )) is plan
