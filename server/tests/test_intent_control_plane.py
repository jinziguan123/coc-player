"""意图控制权归位（Phase 1）：检定提案软硬分级、自由文本不再被劫持、规划器输入隔离。

1. 快模型给出的 advisory 检定 → 主 KP 直接叙述不调检定时，工具循环不再强行补挂；
2. 场景明文机制 / 隐藏线索门控（mandated）→ 主 KP 漏发时仍降温并确定性补挂；
3. 聊天框复合句不被 CHECK_REQUEST_PROMPT 劫持（见 test_chat_service 同主题用例），
   这里验证归一规则本身；
4. current_turn 与 last_kp_narration 隔离进 planner payload。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from app.ai import turn_planner
from app.ai.agents.kp_agent import _CHECK_TURN_TEMPERATURE
from app.ai.turn_planner import CheckPlan, TurnPlan, normalize_check_authority
from app.services import chat_service
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from tests.test_kp_tool_loop import _FakeToolLLM, _seed, _text


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _module(events=None):
    return SimpleNamespace(scenes=[{"id": "scene_a", "events": events or []}])


def _session():
    return SimpleNamespace(current_scene_id="scene_a", world_state={})


# ── 确定性 authority 校准 ──────────────────────────────────────────────────


def test_free_planner_check_downgraded_to_advisory():
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", authority="mandated"))
    normalize_check_authority(plan, _module(), _session())
    assert plan.check.authority == "advisory"


def test_scene_mechanism_check_is_mandated():
    module = _module([{"kind": "dice_check", "skill": "侦查", "trigger": "搜查书桌时"}])
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查"))
    normalize_check_authority(plan, module, _session())
    assert plan.check.authority == "mandated"


def test_hidden_clue_gate_is_mandated():
    plan = TurnPlan(
        requires_check=True, check=CheckPlan(skill="侦查"),
        clue_policy={"action_matches_clue": True, "candidate_clue_ids": ["c1"]},
    )
    normalize_check_authority(plan, _module(), _session())
    assert plan.check.authority == "mandated"


def test_custom_notation_is_mandated():
    plan = TurnPlan(check=CheckPlan(notation="1d2"))
    normalize_check_authority(plan, _module(), _session())
    assert plan.requires_check and plan.check.authority == "mandated"


def test_passage_gate_check_is_mandated():
    plan = TurnPlan(
        requires_check=True, check=CheckPlan(skill="攀爬"),
        scene_policy={"moves": [{"actors": ["甲"], "target": "scene_b", "check_skill": "攀爬"}]},
    )
    normalize_check_authority(plan, _module(), _session())
    assert plan.check.authority == "mandated"


def test_player_named_check_folds_into_plan_check():
    """聊天框点名申请的技能并入 plan.check（不再劫持整轮），并作硬约束。"""
    plan = TurnPlan(player_check_request="心理学", npc_policy={"speakers": ["管家"]})
    normalize_check_authority(plan, _module(), _session())
    assert plan.requires_check and plan.check.skill == "心理学"
    assert plan.check.authority == "mandated"
    assert plan.npc_policy.speakers == ["管家"]


def test_player_named_check_does_not_override_combat():
    plan = TurnPlan(player_check_request="格斗", combat={"should_start": True, "enemies": ["怪"]})
    normalize_check_authority(plan, _module(), _session())
    assert not plan.requires_check


def test_model_written_authority_is_ignored_on_real_path():
    """模型自己声称 mandated 不作数，按规则重判。"""
    plan = turn_planner._validate_dropping_bad_fields({
        "requires_check": True, "check": {"skill": "追踪", "authority": "mandated"},
    })
    normalize_check_authority(plan, _module(), _session())
    assert plan.check.authority == "advisory"


def test_intent_frame_backfills_player_intent():
    plan = TurnPlan(intent={"mode": "action", "goal": "照亮脚下的地面"})
    assert plan.player_intent == "照亮脚下的地面"
    legacy = TurnPlan(player_intent="看清脚印朝向")
    assert legacy.intent.goal == "看清脚印朝向"
    # 非法 mode 退回 mixed，不让整份计划校验失败
    assert TurnPlan(intent={"mode": "瞎写"}).intent.mode == "mixed"


def test_intent_condition_plan_flows_into_check():
    plan = TurnPlan(
        intent={"mode": "conditional_plan", "condition_plan": "掷出1 -> 走大路；掷出2 -> 走小路"},
        check={"notation": "1d2"},
    )
    assert plan.check.condition_plan.startswith("掷出1")


# ── 注入消息的软硬分流 ────────────────────────────────────────────────────


def test_advisory_plan_message_has_no_hard_marker():
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", authority="advisory"))
    content = turn_planner.build_turn_plan_message(plan)["content"]
    assert turn_planner.REQUIRES_CHECK_MARKER not in content
    assert "检定参考建议（可由你按上下文覆写）" in content
    assert "[DICE_CHECK:" not in content


def test_mandated_plan_message_keeps_hard_marker():
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", authority="mandated"))
    content = turn_planner.build_turn_plan_message(plan)["content"]
    assert turn_planner.REQUIRES_CHECK_MARKER in content


# ── 工具循环：advisory 不补挂、mandated 照旧兜底 ───────────────────────────


def _loop(db, plan, script):
    session_id, session, module, hero = _seed(db)
    llm = _FakeToolLLM([script])
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=["", "", [], [], []],
    )
    result = ["", "", [], [], []]

    async def _go():
        return [
            c async for c in chat_service._run_kp_agent_loop(
                llm, [{"role": "system", "content": "KP"}], result, execute, plan=plan,
            )
        ]

    return llm, asyncio.run(_go())


def test_advisory_check_not_forced_when_kp_narrates_directly(db_factory):
    db = db_factory()
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", authority="advisory"))
    llm, chunks = _loop(db, plan, [_text("手电的光圈落在脚下，泥地上只有你们自己的鞋印。")])
    assert llm.calls[0]["temperature"] == 0.85          # 不降温
    assert not any(c.type == "check_request" for c in chunks)  # 不强行补挂


def test_mandated_check_still_forced(db_factory):
    db = db_factory()
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", authority="mandated"))
    llm, chunks = _loop(db, plan, [_text("你俯身叩击书桌侧板。")])
    assert llm.calls[0]["temperature"] == _CHECK_TURN_TEMPERATURE
    assert any(c.type == "check_request" for c in chunks)


def test_named_check_respects_kp_explicit_waiver(db_factory):
    """玩家点名申请、KP 明说「这无需检定」→ 尊重 KP 的裁定权，不补挂。"""
    db = db_factory()
    plan = TurnPlan(player_check_request="侦查")
    normalize_check_authority(plan, _module(), _session())
    _llm, chunks = _loop(db, plan, [_text("这无需检定——借着手电的光，你一眼便看清地上只有泥。")])
    assert not any(c.type == "check_request" for c in chunks)


# ── 规划器输入隔离 ────────────────────────────────────────────────────────


def test_planner_payload_isolates_current_turn_and_last_narration(db_factory):
    from app.models import Character, GameSession, Module
    from app.services import session_service

    db = db_factory()
    session_id, _session_obj, _module_obj, hero = _seed(db)
    long_narration = "岔路口：左边是宽阔的大路，右边是长满荆棘的小路。" + "风声。" * 50
    session_service.add_event(db, session_id, "action", "上一轮的话", actor_id=hero.id, actor_name=hero.name)
    session_service.add_event(db, session_id, "narration", long_narration, actor_name="KP")
    for i in range(9):
        session_service.add_event(db, session_id, "system", f"噪声{i}", actor_name="系统")
    session_service.add_event(
        db, session_id, "action", "看直觉了，我申请过一个 1d2，丢到 1 走大路，否则走小路",
        actor_id=hero.id, actor_name=hero.name,
    )
    game_session = db.get(GameSession, session_id)
    module = db.get(Module, game_session.module_id)
    player = db.get(Character, hero.id)
    events = session_service.get_session_events(db, session_id)

    messages = turn_planner.build_turn_plan_messages(game_session, module, player, events)
    user = messages[1]["content"]
    payload = json.loads(user[user.index('{"module"'):user.rindex("}") + 1])
    assert [e["content"] for e in payload["current_turn"]] == [
        "看直觉了，我申请过一个 1d2，丢到 1 走大路，否则走小路",
    ]
    assert payload["last_kp_narration"] == long_narration
    # 旁白已被 8 条窗口挤出 recent_events，但 last_kp_narration 仍完整保留
    assert all(e["content"] != long_narration for e in payload["recent_events"])
    assert "第一个键必须是 intent" in messages[0]["content"]
