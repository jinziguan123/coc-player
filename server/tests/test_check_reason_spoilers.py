"""投骰卡「因：…」与奖惩理由防剧透守卫回归测试。

复现线上实录：KP 旁白谨慎地写了「背后传来重物被拖过泥地的摩擦声」，调用 [BEAT] 触发
事件检定后，系统把事件标题「伏行之影」直接填进了 reason，投骰卡当场印出「因：伏行之影」剧透。
同时覆盖未揭示 NPC/怪物真名、神话身份、未发现线索名、剧情事件标题/结局名、内部 ID，
以及公开事件/客人会话接口剥离 beat/source 等私有结算字段。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai.provider import ToolCall
from app.api.sessions import _session_read
from app.models import Base, Character, GameSession, Module  # noqa: F401
from app.services import kp_tool_loop, session_service, turn_effects


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'spoilers.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed(db):
    module = Module(
        title="闇暗山",
        rule_system="coc",
        scenes=[
            {"id": "scene_trail", "title": "林间山道", "description": "潮湿山道"},
        ],
        npcs=[
            {
                "id": "npc_stalker",
                "name": "田间潜随者（莎布·尼古拉丝化身）",
                "description": "扭曲的触手怪物",
                "initial_location": "scene_trail",
            },
            {
                "id": "npc_kasumi",
                "name": "香澄澪",
                "description": "穿旧校服的沉默青年",
                "initial_location": "scene_trail",
            },
        ],
        clues=[
            {
                "id": "clue_drawer",
                "name": "书桌暗格",
                "description": "藏在书桌侧板的暗格",
                "location": "scene_trail",
            },
            {
                "id": "clue_book",
                "name": "绘本《摘瘤爷爷》",
                "description": "旧绘本",
                "location": "scene_trail",
            },
        ],
        events=[
            {
                "id": "ev_shadow",
                "title": "伏行之影",
                "at": "scene_trail",
                "when": {"text": "沿泥路继续下坡时", "expr": None},
                "effects": [
                    {
                        "type": "check",
                        "skill": "聆听",
                        "difficulty": "normal",
                        "on_success": [{"type": "narration", "text": "听出拖行声来自右后方"}],
                        "on_failure": [{"type": "damage", "dice": "1d3"}],
                    },
                ],
            },
        ],
        endings=[
            {"id": "end_a", "name": "结局A：山顶祭坛献祭", "when": {"text": "祭品就位"}},
        ],
        world_setting={"player_brief": "你在雨后的山道上醒来。"},
    )
    hero = Character(
        name="沃什·帕杉德",
        rule_system="coc",
        is_player=True,
        base_attributes={"POW": 70, "INT": 50},
        skills={"聆听": 55, "侦查": 50, "追踪": 55},
        system_data={"sanity": {"current": 68, "max": 99}},
    )
    db.add_all([module, hero])
    db.commit()
    session = session_service.create_session(
        db, module.id,
        [{"character_id": hero.id, "role": "human", "is_primary": True}],
        creator_token="host-token",
    )
    session.status = "active"
    session.current_scene_id = "scene_trail"
    db.commit()
    return module, hero, session


def _latest_check_request(db, session_id: str):
    events = [
        ev for ev in session_service.get_session_events(db, session_id)
        if (ev.metadata_ or {}).get("check_request")
    ]
    assert events
    return events[-1]


def test_beat_check_never_leaks_event_title_or_private_branches(db_factory):
    """[BEAT] 触发事件检定时，绝不把作者事件标题「伏行之影」或 eid 填进投骰卡 reason，
    也不把 beat 分支 / source 下发进公开事件元数据或非 KP 视图。"""
    db = db_factory()
    module, hero, session = _seed(db)
    result = ["背后传来什么重物被拖过泥地的摩擦声，越贴越近。", "", [], [], []]
    execute = kp_tool_loop._build_kp_tool_executor(
        db, session.id, session, module, hero, [], None, result,
    )

    outcome = asyncio.run(execute(ToolCall(id="c1", name="beat", arguments={"id": "ev_shadow"})))
    assert outcome.suspend is True
    req = _latest_check_request(db, session.id)
    meta = req.metadata_
    assert meta["reason"] == ""
    assert "伏行之影" not in str(meta)
    assert "beat" not in meta and "source" not in meta
    assert all("伏行之影" not in str(c.as_wire()) and "on_success" not in str(c.as_wire()) for c in outcome.chunks)

    # 后端结算用的完整 pending 仍保留 beat，非 KP 视图下发时自动剥离私有字段
    db.refresh(session)
    server_pending = next(iter((session.turn_state or {})["pending_checks"].values()))
    assert server_pending["beat"]["event_id"] == "ev_shadow"
    guest_view = _session_read(session, keeper=False)
    guest_pending = next(iter(guest_view["turn_state"]["pending_checks"].values()))
    assert "beat" not in guest_pending and "source" not in guest_pending


def test_beat_accepts_safe_reason_and_blocks_spoiler_reason(db_factory):
    """KP 在 beat 上显式提供玩家视角 reason 时照常展示；夹带事件标题则被防剧透守卫隐藏。"""
    db = db_factory()
    module, hero, session = _seed(db)
    result = ["背后传来重物蹭过湿土的声响。", "", [], [], []]
    execute = kp_tool_loop._build_kp_tool_executor(
        db, session.id, session, module, hero, [], None, result,
    )

    asyncio.run(execute(ToolCall(
        id="c1", name="beat",
        arguments={"id": "ev_shadow", "reason": "背后泥地里传来越来越近的拖拽声"},
    )))
    assert _latest_check_request(db, session.id).metadata_["reason"] == "背后泥地里传来越来越近的拖拽声"

    # 清掉 pending 后再试带剧透标题的 reason
    session.turn_state = {}
    db.commit()
    asyncio.run(execute(ToolCall(
        id="c2", name="beat",
        arguments={"id": "ev_shadow", "reason": "分辨伏行之影的方向"},
    )))
    assert _latest_check_request(db, session.id).metadata_["reason"] == ""


@pytest.mark.parametrize("bad_reason", [
    "伏行之影",
    "分辨伏行之影的方位",
    "察觉田间潜随者逼近",
    "直面莎布·尼古拉丝化身",
    "判断香澄澪是否在说谎",
    "寻找书桌暗格",
    "翻找摘瘤爷爷",
    "阻止山顶祭坛献祭",
    "触发 ev_shadow",
    "检索 clue_drawer",
    "scene:scene_trail:san:0",
])
def test_dice_check_suppresses_spoiler_reason_and_modifier_reason(db_factory, bad_reason):
    db = db_factory()
    module, hero, session = _seed(db)

    asyncio.run(turn_effects._exec_dice_check(
        db, session.id, session, module,
        {
            "skill": "聆听",
            "reason": bad_reason,
            "penalty": "1",
            "modifier_reason": bad_reason,
        },
        hero, [],
    ))
    req = _latest_check_request(db, session.id)
    assert req.metadata_["reason"] == ""
    assert req.metadata_["modifier_reason"] == ""
    assert bad_reason not in req.content
    assert "惩罚骰 ×1" in req.content  # 数量保留，仅剥掉带剧透的理由


def test_check_reason_allows_safe_or_already_revealed_terms(db_factory):
    """玩家此刻已感知/已揭示的内容不被误杀（包括本轮刚流出的 extra_prose 与玩家自身输入）。"""
    db = db_factory()
    module, hero, session = _seed(db)

    # 1. 纯玩家视角感官缘由照常保留
    asyncio.run(turn_effects._exec_dice_check(
        db, session.id, session, module,
        {
            "skill": "侦查",
            "reason": "灌木深处那阵窸窣声太轻，你想借着手电分辨位置",
            "bonus": "1",
            "modifier_reason": "手电筒照明充足",
        },
        hero, [],
    ))
    req = _latest_check_request(db, session.id)
    assert req.metadata_["reason"] == "灌木深处那阵窸窣声太轻，你想借着手电分辨位置"
    assert req.metadata_["modifier_reason"] == "手电筒照明充足"

    # 2. 本轮刚在旁白里点破名字（extra_prose），同轮检定可合法引用
    session.turn_state = {}
    db.commit()
    asyncio.run(turn_effects._exec_dice_check(
        db, session.id, session, module,
        {"skill": "聆听", "reason": "辨认香澄澪压低的脚步声"},
        hero, [], extra_prose="穿旧校服的青年自报家门：「我叫香澄澪。」",
    ))
    assert _latest_check_request(db, session.id).metadata_["reason"] == "辨认香澄澪压低的脚步声"

    # 3. 玩家自己提过的对象（action）不算剧透
    session.turn_state = {}
    db.commit()
    session_service.add_event(
        db, session.id, "action", "我敲击侧板寻找书桌暗格",
        actor_id=hero.id, actor_name=hero.name,
    )
    asyncio.run(turn_effects._exec_dice_check(
        db, session.id, session, module,
        {"skill": "侦查", "reason": "敲击木板判断书桌暗格的位置"},
        hero, [],
    ))
    assert _latest_check_request(db, session.id).metadata_["reason"] == "敲击木板判断书桌暗格的位置"


def test_san_check_suppresses_unrevealed_monster_in_fallback_source(db_factory):
    """理智检定退回 source 当 reason 时，若 source 含未揭示怪物真名/神话身份则必须隐藏。"""
    db = db_factory()
    module, hero, session = _seed(db)

    asyncio.run(turn_effects._exec_san_check(
        db, session.id, session,
        {"success_loss": "1", "failure_loss": "1d6", "chars": hero.name, "source": "田间潜随者（莎布·尼古拉丝化身）"},
        hero, [],
    ))
    req = _latest_check_request(db, session.id)
    assert req.metadata_["reason"] == ""
    assert "source" not in req.metadata_ and "san_key" not in req.metadata_

    # 仅揭示外号「田间潜随者」后，含神话身份仍拦、仅含外号放行
    session.turn_state = {}
    db.commit()
    session_service.add_event(
        db, session.id, "narration", "旧笔记称这怪物为田间潜随者。", actor_name="KP",
    )
    asyncio.run(turn_effects._exec_san_check(
        db, session.id, session,
        {"success_loss": "1", "failure_loss": "1d6", "chars": hero.name, "source": "田间潜随者现身"},
        hero, [],
    ))
    assert _latest_check_request(db, session.id).metadata_["reason"] == "田间潜随者现身"
