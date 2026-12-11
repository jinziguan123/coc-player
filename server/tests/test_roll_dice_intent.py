"""自定义随机决定骰（roll_dice / [ROLL_DICE]）与玩家意图识别回归测试。

复现线上实录：玩家在岔路口输入
「这个时候就看直觉了，我申请过一个1d2的骰子，丢到1的话就往大路走，否则就往小路走」。
此前系统没有 roll_dice 工具，planner 把它错映射成「幸运」检定，KP 还把上一轮的岔路描述
原样复读了一遍后弹出「请进行一次「幸运」检定」。

本测试覆盖：
1. 骰式规范化与非法骰式拦截；
2. TurnPlan 对 check.notation / 误填 check.skill="1d2" / player_check_request="1d2" 的确定性归一；
3. planner 提示词与注入计划硬约束（禁止偷换成幸运、禁止复读前文）；
4. 工具执行器：dice_check 拒绝骰式、roll_dice 人/KP/暗投/去重/防剧透/文本指令解析；
5. run_chat_generation 不把自定义骰劫持进 CHECK_REQUEST_PROMPT，并压制 >60 字前文复读旁白；
6. run_roll_generation 结算 generic_roll（1d2），发 pool 骰明细、跳过幸运消费、释放 conditional 移动拦截并回灌兑现分支续写指令。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import turn_planner
from app.ai.agents.kp_agent import _required_check_directive
from app.ai.provider import LLMProvider, StreamDelta, ToolCall
from app.ai.turn_planner import CheckPlan, TurnPlan
from app.models import Base, Character, GameSession, Module  # noqa: F401
from app.services import (
    chat_service,
    dice_runtime,
    kp_tool_loop,
    movement,
    session_service,
    turn_effects,
    turn_orchestrator,
)


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'roll_dice.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed(db):
    module = Module(
        title="闇暗山",
        rule_system="coc",
        scenes=[
            {
                "id": "scene_fork",
                "title": "林间岔路口",
                "description": "路在这里分成了两条：一条发白的大路往下，一条杂草掩映的小路往左。",
                "connections": ["scene_main_road", "scene_side_path"],
            },
            {
                "id": "scene_main_road",
                "title": "下坡大路",
                "description": "踩得发白的土道顺着坡势往下延伸。",
                "connections": ["scene_fork"],
            },
            {
                "id": "scene_side_path",
                "title": "灌木小路",
                "description": "窄得只剩一线的枯叶小道钻进灌木里。",
                "connections": ["scene_fork"],
            },
        ],
        npcs=[
            {
                "id": "npc_stalker",
                "name": "田间潜随者",
                "description": "暗处的怪物",
                "initial_location": "scene_main_road",
            },
        ],
        clues=[],
        events=[],
        world_setting={"player_brief": "你在山道岔口前停步。"},
    )
    hero = Character(
        name="沃什·帕杉德",
        rule_system="coc",
        is_player=True,
        base_attributes={"POW": 70, "LUCK": 55},
        skills={"侦查": 50, "追踪": 55},
        system_data={"hitPoints": {"current": 12, "max": 12}, "sanity": {"current": 68, "max": 99}},
    )
    db.add_all([module, hero])
    db.commit()
    session = session_service.create_session(
        db,
        module.id,
        [{"character_id": hero.id, "role": "human", "is_primary": True}],
        creator_token="host-token",
    )
    session.status = "active"
    session.current_scene_id = "scene_fork"
    db.commit()
    return module, hero, session


class _FakeToolLLM(LLMProvider):
    def __init__(self, scripts: list[list[StreamDelta]]):
        self.scripts = scripts
        self.calls: list[dict] = []

    def supports_tools(self) -> bool:
        return True

    async def complete(self, messages, temperature=0.7, max_tokens=None, response_format=None):
        return ""

    async def stream(self, messages, temperature=0.7, max_tokens=None):
        yield ""

    async def stream_chat(self, messages, tools=None, temperature=0.7, max_tokens=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        script = self.scripts[min(len(self.calls) - 1, len(self.scripts) - 1)]
        for delta in script:
            yield delta


def test_normalize_dice_notation():
    assert dice_runtime.normalize_dice_notation("1d2") == "1d2"
    assert dice_runtime.normalize_dice_notation("1D2") == "1d2"
    assert dice_runtime.normalize_dice_notation("d6") == "1d6"
    assert dice_runtime.normalize_dice_notation(" 2D6 + 1 ") == "2d6+1"
    assert dice_runtime.normalize_dice_notation("1d3-1") == "1d3-1"
    assert dice_runtime.normalize_dice_notation("幸运") is None
    assert dice_runtime.normalize_dice_notation("1d1") is None
    assert dice_runtime.normalize_dice_notation("25d6") is None
    assert dice_runtime.normalize_dice_notation("1d2000") is None


def test_turn_plan_normalizes_custom_dice_and_never_routes_to_luck():
    # 正向：check.notation 填 1d2
    plan = TurnPlan(
        requires_check=False,  # 即使 planner 忘置 requires_check，有 notation 也会自动补齐
        player_check_request="幸运",
        check=CheckPlan(notation="1D2", skill="幸运", reason="1 往大路走，2 往小路走"),
    )
    assert plan.requires_check is True
    assert plan.check.notation == "1d2"
    assert plan.check.skill == ""
    assert plan.player_check_request == ""

    # 容错 1：planner 误把 1d2 填进了 check.skill
    plan2 = TurnPlan(requires_check=True, check=CheckPlan(skill="1d2", reason="1 大路 2 小路"))
    assert plan2.check.notation == "1d2"
    assert plan2.check.skill == ""
    assert plan2.requires_check is True

    # 容错 2：planner 误把 1d2 填进了 player_check_request
    plan3 = TurnPlan(player_check_request="1d2")
    assert plan3.check.notation == "1d2"
    assert plan3.player_check_request == ""
    assert plan3.requires_check is True

    msg = turn_planner.build_turn_plan_message(plan)
    content = msg["content"]
    assert "[ROLL_DICE: notation=1d2, reason=1 往大路走，2 往小路走]" in content
    assert "绝不要复读上一轮已经描写过的环境" in content
    assert "绝不要**偷换成 `dice_check(skill=\"幸运\")`" in content
    # KPAgent 也能从注入消息中提取 [ROLL_DICE: ...] 指令
    assert _required_check_directive([msg]) == "[ROLL_DICE: notation=1d2, reason=1 往大路走，2 往小路走]"


def test_planner_prompt_distinguishes_custom_dice_and_casual_phrasing(db_factory):
    db = db_factory()
    module, hero, session = _seed(db)
    events = session_service.get_session_events(db, session.id)
    messages = turn_planner.build_turn_plan_messages(session, module, hero, events)
    prompt = messages[1]["content"]
    assert "自定义随机决定骰" in prompt
    assert "check.notation" in prompt
    assert "口语/语气词 ≠ 申请检定" in prompt
    assert "没点名技能就按其意图选最贴切的" not in prompt


def test_roll_dice_text_parsing_and_plan_fallback():
    calls = kp_tool_loop._tool_calls_from_text("[ROLL_DICE: notation=1d2, reason=1 往大路走，2 往小路走]")
    assert len(calls) == 1
    assert calls[0].name == "roll_dice"
    assert calls[0].arguments == {"notation": "1d2", "reason": "1 往大路走，2 往小路走"}

    bare = kp_tool_loop._tool_calls_from_text("[ROLL_DICE: 1d2]")
    assert len(bare) == 1 and bare[0].arguments == {"notation": "1d2"}

    plan = TurnPlan(check=CheckPlan(notation="1d2", reason="1 往大路走，2 往小路走"))
    fallback = kp_tool_loop._plan_check_call(plan)
    assert fallback.name == "roll_dice"
    assert fallback.arguments == {"notation": "1d2", "reason": "1 往大路走，2 往小路走"}


def test_tool_executor_roll_dice_human_kp_blind_and_dice_check_guard(db_factory):
    db = db_factory()
    module, hero, session = _seed(db)
    ex = kp_tool_loop._build_kp_tool_executor(
        db, session.id, session, module, hero, [], llm=None, result=["", "", [], [], []],
    )

    # 1. dice_check 误填骰式 1d2 → 明确引导改用 roll_dice，绝不按技能值 0 结成必败 d100
    bad_out = asyncio.run(ex(ToolCall(id="c0", name="dice_check", arguments={"skill": "1d2", "reason": "选路"})))
    assert "roll_dice" in bad_out.result_text
    assert not bad_out.suspend

    # 2. roll_dice 真人明骰 → 挂 pending（kind=generic_roll）、清洗剧透、去重
    out1 = asyncio.run(ex(ToolCall(
        id="c1",
        name="roll_dice",
        arguments={"notation": "1d2", "reason": "1 往大路走，2 往小路走"},
    )))
    assert out1.suspend is True
    assert len(out1.chunks) == 1
    assert out1.chunks[0].content == "请 沃什·帕杉德 掷骰「1d2」"
    assert out1.chunks[0].metadata["kind"] == "generic_roll"
    assert out1.chunks[0].metadata["notation"] == "1d2"
    assert out1.chunks[0].metadata["reason"] == "1 往大路走，2 往小路走"

    # 同角色同骰式去重：不再重复挂第二张卡
    out_dup = asyncio.run(ex(ToolCall(
        id="c2",
        name="roll_dice",
        arguments={"notation": "1d2", "reason": "1 往大路走，2 往小路走"},
    )))
    assert out_dup.suspend is True
    assert out_dup.chunks == []

    # 3. KP 立即明骰 → 不挂起、产出 pool 明细并回灌续写提示
    out_kp = asyncio.run(ex(ToolCall(
        id="c3",
        name="roll_dice",
        arguments={"notation": "1d3", "reason": "决定哪扇门先响", "char": "KP"},
    )))
    assert out_kp.suspend is False
    assert len(out_kp.chunks) == 1
    meta_kp = out_kp.chunks[0].metadata
    assert meta_kp["generic_roll"] is True
    assert meta_kp["dice"]["kind"] == "pool"
    assert meta_kp["dice"]["notation"] == "1d3"
    assert meta_kp["dice"]["dice"][0]["sides"] == 3
    assert "没有**普通成功/困难成功/失败" in out_kp.result_text

    # 4. 暗投 → 不挂起、公开事件不含点数
    out_blind = asyncio.run(ex(ToolCall(
        id="c4",
        name="roll_dice",
        arguments={"notation": "1d6", "reason": "暗中随机", "visibility": "blind"},
    )))
    assert out_blind.suspend is False
    assert out_blind.chunks[0].metadata.get("blind") is True
    assert "dice" not in out_blind.chunks[0].metadata
    assert "仅你（KP）可见" in out_blind.result_text

    # 5. reason 带未揭示怪物名 → 防剧透守卫清洗掉
    session_service.pop_pending_check(db, session.id, out1.chunks[0].metadata["id"])
    out_spoiler = asyncio.run(ex(ToolCall(
        id="c5",
        name="roll_dice",
        arguments={"notation": "1d2", "reason": "决定会不会撞上田间潜随者"},
    )))
    assert out_spoiler.chunks[0].metadata["reason"] == ""


def test_run_chat_generation_custom_roll_not_hijacked_and_drops_bloated_repetition(
    db_factory, monkeypatch,
):
    """玩家申请 1d2 选路：不走 CHECK_REQUEST_PROMPT；KP 若仍复读 >60 字岔路描写，
    hold_for_check 会丢弃复读旁白并干净放出 1d2 投骰卡。"""
    db = db_factory()
    module, hero, session = _seed(db)
    session_service.add_event(
        db,
        session.id,
        "action",
        "这个时候就看直觉了，我申请过一个1d2的骰子，丢到1的话就往大路走，否则就往小路走",
        actor_id=hero.id,
        actor_name=hero.name,
    )

    bloated = (
        "两条路在昏暗中摊开。踩得发白的那条往下铺开去，左边那条被枯叶和草压成一线，"
        "钻进稀疏的灌木里。风从两个方向同时吹上来，一边是干硬土道的气味，一边是潮湿腐叶的气味。"
    )
    fake_llm = _FakeToolLLM([[
        StreamDelta(kind="text", text=bloated),
        StreamDelta(
            kind="tool_call",
            tool_call=ToolCall(
                id="call_d2",
                name="roll_dice",
                arguments={"notation": "1d2", "reason": "1 往大路走，2 往小路走"},
            ),
        ),
    ]])

    broadcasts: list = []

    async def fake_planner(llm, messages):
        return TurnPlan(
            turn_kind="move",
            player_intent="申请掷 1d2 决定走大路还是小路",
            requires_check=True,
            check=CheckPlan(notation="1d2", reason="1 往大路走，2 往小路走"),
        )

    async def fake_noop(*args, **kwargs):
        return None

    async def fail_kp_turn(*args, **kwargs):
        raise AssertionError("自定义骰不应被劫持到 CHECK_REQUEST_PROMPT/_run_kp_turn")

    monkeypatch.setattr("app.database.SessionLocal", db_factory)
    monkeypatch.setattr(turn_orchestrator, "get_llm", lambda: fake_llm)
    monkeypatch.setattr(turn_orchestrator, "get_fast_llm", lambda: fake_llm)
    monkeypatch.setattr(kp_tool_loop, "_tool_loop_active", lambda llm: True)
    monkeypatch.setattr(turn_orchestrator.turn_planner, "run_turn_planner", fake_planner)
    monkeypatch.setattr(turn_orchestrator, "_drain_housekeeping", fake_noop)
    monkeypatch.setattr(turn_orchestrator, "_spawn_housekeeping", lambda sid: None)
    monkeypatch.setattr(turn_orchestrator, "_validate_and_patch_narration", fake_noop)
    monkeypatch.setattr(turn_orchestrator, "_run_kp_turn", fail_kp_turn)
    monkeypatch.setattr(turn_orchestrator.room_hub, "broadcast", lambda sid, c: broadcasts.append(c))

    asyncio.run(turn_orchestrator.run_chat_generation(session.id))

    evs = session_service.get_session_events(db_factory(), session.id)
    assert not [e for e in evs if e.event_type == "narration"]
    assert not [c for c in broadcasts if getattr(c, "type", None) == "narration"]
    reqs = [e for e in evs if (e.metadata_ or {}).get("check_request")]
    assert len(reqs) == 1
    assert reqs[0].content == "请 沃什·帕杉德 掷骰「1d2」"
    assert reqs[0].metadata_["kind"] == "generic_roll"
    assert reqs[0].metadata_["reason"] == "1 往大路走，2 往小路走"


def test_run_roll_generation_settles_generic_roll_and_releases_conditional_move(
    db_factory, monkeypatch,
):
    """玩家点击 1d2 投骰卡后：掷出 1d2、广播 pool 明细、不弹幸运、释放 conditional 移动拦截，
    并带兑现条件分支的续写提示调用 _run_kp_turn。"""
    db = db_factory()
    module, hero, session = _seed(db)

    # 先模拟本轮掷骰前留下的 conditional 移动拦截
    from app.application.movement_state import MoveRecord

    session.turn_state = {
        movement.MOVES_KEY: [
            MoveRecord.new(
                anchor=1,
                status="conditional",
                mover_ids=(hero.id,),
                mover_names=(hero.name,),
                origin="scene_fork",
                target="scene_main_road",
                exit="大路",
            ).to_record(),
        ],
    }
    db.commit()

    # 验证掷骰前 tool_guard 确实会以 conditional 拦下 scene_change
    refusal_before, _ = movement.tool_guard(session, "scene_main_road", [hero])
    assert "条件尚未满足" in refusal_before

    # 挂一张 1d2 待投卡
    chunks, _descs, pending, err = asyncio.run(turn_effects._exec_roll_dice(
        db, session.id, session, module,
        {"notation": "1d2", "reason": "1 往大路走，2 往小路走"},
        hero, [],
    ))
    assert pending is True and not err
    check_id = chunks[0].metadata["id"]

    broadcasts: list = []
    captured: dict = {}

    async def fake_run_kp_turn(
        db_inner, sid, gs, mod, pc, others, prompt, **kwargs,
    ):
        captured["prompt"] = prompt
        captured["focus_member"] = kwargs.get("focus_member")
        # 续写期间调 exec_tool_scene_change 去大路：conditional 拦截已被释放，必须放行！
        sc_chunks, new_sid, note = await turn_effects.exec_tool_scene_change(
            db_inner, sid, gs, mod, "scene_main_road", pc.name, pc, others,
        )
        captured["new_sid"] = new_sid
        captured["note"] = note

    async def fake_noop(*args, **kwargs):
        return None

    monkeypatch.setattr("app.database.SessionLocal", db_factory)
    monkeypatch.setattr(turn_orchestrator, "_drain_housekeeping", fake_noop)
    monkeypatch.setattr(turn_orchestrator, "_run_kp_turn", fake_run_kp_turn)
    monkeypatch.setattr(turn_orchestrator.room_hub, "broadcast", lambda sid, c: broadcasts.append(c))

    # 固定 1d2 掷出 1
    from app.rules.dice import DiceRollResult
    from app.services import rule_options_service

    real_ruleset = rule_options_service.ruleset(db, session)

    class _FixedDice:
        def roll(self, notation: str) -> DiceRollResult:
            return DiceRollResult(notation=notation, rolls=[1], modifier=0, total=1)

    class _WrappedRuleset:
        def __getattr__(self, name):
            if name == "dice":
                return _FixedDice()
            return getattr(real_ruleset, name)

    monkeypatch.setattr(rule_options_service, "ruleset", lambda *a, **kw: _WrappedRuleset())

    asyncio.run(turn_orchestrator.run_roll_generation(session.id, check_id))

    # 待投卡已被消费
    assert session_service.get_pending_check(db_factory(), session.id, check_id) is None
    # 广播了 dice 事件（pool 明细含 sides=2, value=1）且无 luck_offer
    dice_chunks = [c for c in broadcasts if getattr(c, "type", None) == "dice"]
    assert len(dice_chunks) == 1
    assert "沃什·帕杉德｜掷骰 1d2（1 往大路走，2 往小路走）：[1] = 1" == dice_chunks[0].content
    assert dice_chunks[0].metadata["dice"] == {
        "kind": "pool",
        "notation": "1d2",
        "dice": [{"sides": 2, "value": 1}],
        "modifier": 0,
        "total": 1,
    }
    assert not [c for c in broadcasts if getattr(c, "type", None) == "luck_offer"]
    # 续写提示词要求直接兑现分支、不反问、不复读，且 scene_change 成功切换到大路
    assert "立刻兑现玩家的对应决定" in captured["prompt"]
    assert "沃什·帕杉德 掷骰 1d2（1 往大路走，2 往小路走）：[1] = 1" in captured["prompt"]
    assert captured["new_sid"] == "scene_main_road"
    assert chat_service is not None
