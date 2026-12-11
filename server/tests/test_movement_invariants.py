"""移动守卫收权（Phase 4）：语气判读不再锁死主 KP，物理与权限不变量照旧 100% 生效。

- 商量 / 条件句 / 走近 / 去向不明这类「按措辞判读」的裁定：主 KP 带 evidence（玩家原话或已兑现
  的分支）调用 scene_change 即放行；不带仍拒绝并提示补证据；
- 受阻、不连通、检定失败、待检定：带了证据也不放行；
- 位置意图硬闸只对「说话 / 提问 / 商量」生效，行动轮里碰巧提到某个已知地名不再一律清空 scene_change。
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai.turn_planner import MovePlan
from app.models.base import Base
from app.services import movement, turn_effects, turn_orchestrator
from tests.test_natural_movement import _plan, _seed


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'inv.db'}", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _kp_scene_change(t, target: str, *, evidence: str = "", movers: str = ""):
    return asyncio.run(turn_effects.exec_tool_scene_change(
        t.db, t.sid, t.session, t.module, target, movers, t.alvin, t.others(), evidence=evidence,
    ))


def _adjudicate(t, move: MovePlan):
    return movement.adjudicate_plan(t.db, t.sid, t.session, t.module, t.alvin, t.others(), _plan(move))


def test_compound_sentence_soft_verdict_released_by_kp_evidence(db_factory):
    """「如果那边没人我就钻进去」被判成条件句：KP 看清条件已满足后，带原话即可放行。"""
    t = _seed(db_factory())
    t.say(t.alvin, "如果墙洞那边没人，我就从墙洞钻进去")
    _adjudicate(t, MovePlan(actors=["阿尔文"], exit="墙洞", target="scene_2"))
    status = movement.turn_records(t.session)[0]["status"]
    assert status in ("conditional", "discuss", "approach")

    _chunks, sid, note = _kp_scene_change(t, "scene_2", movers="阿尔文")
    assert sid is None and "evidence" in note           # 不带证据：拒绝并提示补证据
    assert t.loc(t.alvin) == "scene_1"

    _chunks, sid, _note = _kp_scene_change(
        t, "scene_2", movers="阿尔文", evidence="墙洞那边没人，条件已满足：「我就从墙洞钻进去」",
    )
    assert sid == "scene_2" and t.loc(t.alvin) == "scene_2"


def test_blocked_passage_refused_even_with_evidence(db_factory):
    t = _seed(db_factory(), start="scene_2")
    t.say(t.alvin, "我推开石板，从东侧拱门挤进墓室")
    _adjudicate(t, MovePlan(actors=["阿尔文"], exit="东侧拱门", target="scene_4",
                            blocked="巨大石板挡住了拱门，徒手推不动"))
    _chunks, sid, note = _kp_scene_change(t, "scene_4", movers="阿尔文", evidence="我从东侧拱门挤进墓室")
    assert sid is None and "未切换场景" in note
    assert t.loc(t.alvin) == "scene_2"


def test_unreachable_refused_even_with_evidence(db_factory):
    t = _seed(db_factory())
    t.say(t.alvin, "我直接穿过去进入藏宝室")
    _adjudicate(t, MovePlan(actors=["阿尔文"], target="scene_5"))
    _chunks, sid, _note = _kp_scene_change(t, "scene_5", movers="阿尔文", evidence="我直接穿过去进入藏宝室")
    assert sid is None and t.loc(t.alvin) == "scene_1"


def test_pending_gate_check_refused_even_with_evidence(db_factory):
    t = _seed(db_factory())
    t.say(t.alvin, "我从墙洞爬进去")
    _adjudicate(t, MovePlan(actors=["阿尔文"], exit="墙洞", target="scene_2", check_skill="攀爬"))
    _chunks, sid, note = _kp_scene_change(t, "scene_2", movers="阿尔文", evidence="我从墙洞爬进去")
    assert sid is None and "攀爬" in note
    assert t.loc(t.alvin) == "scene_1"


def test_evidence_never_drags_silent_human_player(db_factory):
    """默认跟随照旧不替沉默的真人玩家决定，带了证据也一样。"""
    t = _seed(db_factory(), human_hassan=True)
    t.say(t.alvin, "我们之后可能从墙洞进去看看")
    _adjudicate(t, MovePlan(actors=["阿尔文"], exit="墙洞", target="scene_2"))
    _chunks, sid, _note = _kp_scene_change(t, "scene_2", evidence="阿尔文说从墙洞进去")
    assert sid == "scene_2"
    assert t.loc(t.alvin) == "scene_2"
    assert t.loc(t.hassan) == "scene_1"


def test_location_guard_only_for_talk_turns(db_factory):
    t = _seed(db_factory())
    t.say(t.alvin, "我们回头可能去前室，但我现在先摸摸墙上的壁画")
    events = turn_orchestrator.session_service.get_session_events(t.db, t.sid)

    action_plan = _plan(intent={"mode": "action", "goal": "摸墙上的壁画"})
    action_plan.scene_policy.scene_change = "scene_2"
    guard = turn_orchestrator._location_intent_guard(
        t.db, t.sid, t.session, t.module, t.alvin, events, action_plan,
    )
    assert guard == "" and action_plan.scene_policy.scene_change == "scene_2"

    talk_plan = _plan(intent={"mode": "dialogue", "goal": "和队友商量去前室"})
    talk_plan.scene_policy.scene_change = "scene_2"
    guard = turn_orchestrator._location_intent_guard(
        t.db, t.sid, t.session, t.module, t.alvin, events, talk_plan,
    )
    assert "位置硬约束" in guard and talk_plan.scene_policy.scene_change is None
