"""KP agent loop（tool use 新路径）的单测：不调真实 LLM。

覆盖：工具执行与结果回注顺序、步数上限强制收束、rule/module 查阅配额、
裁定轮兜底补掷（等价 KPAgent 补指令）、开关分流新旧路径、未知工具名不崩、
文本指令兜底（模型没走工具而写了方括号指令）。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import tools as kp_tools
from app.ai.agents.kp_agent import _CHECK_TURN_TEMPERATURE
from app.ai.provider import LLMProvider, StreamDelta, ToolCall
from app.ai.turn_planner import CheckPlan, CombatPlan, TurnPlan
from app.models.base import Base
from app.models.character import Character
from app.models.event_log import EventLog  # noqa: F401 — 注册建表
from app.models.module import Module
from app.models.session import GameSession
from app.models.session_participant import SessionParticipant  # noqa: F401 — 注册建表
from app.services import chat_service, combat_service, npc_identity, session_service
from app.ai import profile_store


# ── 测试基建 ──────────────────────────────────────────────────────────────


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed(db) -> tuple[str, GameSession, Module, Character]:
    module = Module(
        title="测试模组", rule_system="coc", npcs=[],
        scenes=[{"id": "scene_a", "name": "书房"}, {"id": "scene_b", "name": "地下室"}],
    )
    hero = Character(name="伊芙琳", rule_system="coc", is_player=True,
                     skills={"侦查": 60, "心理学": 70})
    db.add_all([module, hero])
    db.flush()
    session = GameSession(
        module_id=module.id, player_character_id=hero.id, status="active",
        current_scene_id="scene_a", world_state={},
    )
    db.add(session)
    db.commit()
    return session.id, session, module, hero


class _FakeToolLLM(LLMProvider):
    """按预设脚本回放 StreamDelta 序列的 Provider；记录每次调用的入参。"""

    def __init__(self, scripts: list[list[StreamDelta]]):
        self.scripts = scripts
        self.calls: list[dict] = []          # stream_chat 的调用记录
        self.stream_calls: list[list[dict]] = []  # 旧路径 stream 的调用记录

    def supports_tools(self) -> bool:
        return True

    async def complete(self, messages, temperature=0.7, max_tokens=None, response_format=None):
        return ""

    async def stream(self, messages, temperature=0.7, max_tokens=None):
        self.stream_calls.append(messages)
        yield "旧路径叙事。"

    async def stream_chat(self, messages, tools=None, temperature=0.7, max_tokens=None):
        self.calls.append({
            "messages": [dict(m) for m in messages],
            "tools": tools,
            "temperature": temperature,
        })
        script = self.scripts[min(len(self.calls) - 1, len(self.scripts) - 1)]
        for delta in script:
            yield delta


def _text(t: str) -> StreamDelta:
    return StreamDelta(kind="text", text=t)


def _reasoning(t: str) -> StreamDelta:
    return StreamDelta(kind="reasoning", text=t)


def _call(name: str, args: dict, cid: str = "call_1") -> StreamDelta:
    return StreamDelta(kind="tool_call", tool_call=ToolCall(id=cid, name=name, arguments=args))


class _RecordingExecutor:
    """记录收到的 ToolCall 并按剧本返回 ToolOutcome 的假执行器。"""

    def __init__(self, outcomes: dict[str, kp_tools.ToolOutcome] | None = None):
        self.received: list[ToolCall] = []
        self.outcomes = outcomes or {}

    async def __call__(self, call: ToolCall) -> kp_tools.ToolOutcome:
        self.received.append(call)
        return self.outcomes.get(call.name, kp_tools.ToolOutcome("ok"))


async def _drain(agen) -> list:
    """把异步生成器收成列表（本文件另有同名不同签名的 _collect_loop，勿混用）。"""
    return [c async for c in agen]


async def _run_loop(llm, executor, plan=None, max_steps=None, messages=None) -> tuple[list, list[str]]:
    result = ["", "", [], [], []]
    chunks = [
        c async for c in chat_service._run_kp_agent_loop(
            llm, messages or [{"role": "system", "content": "KP"}], result, executor,
            plan=plan, max_steps=max_steps or chat_service.MAX_TOOL_LOOP_STEPS,
        )
    ]
    return result, chunks


# ── 工具执行与回注顺序 ────────────────────────────────────────────────────


def test_tool_result_feedback_order():
    """tool_call 到达 → 执行器执行 → 结果以 role=tool 回注 → 继续生成；
    文本与工具结果的顺序、聚合叙事都要对。"""
    llm = _FakeToolLLM([
        [_text("你俯身敲击。"), _call("set_flag", {"flag": "f1"})],
        [_text("尘埃落定。")],
    ])
    executor = _RecordingExecutor({
        "set_flag": kp_tools.ToolOutcome(
            "ok", chunks=[chat_service._make_chunk("system", "剧情推进：f1")],
        ),
    })
    result, chunks = asyncio.run(_run_loop(llm, executor))

    # 执行器收到且只收到这一次调用
    assert [c.name for c in executor.received] == ["set_flag"]
    assert executor.received[0].arguments == {"flag": "f1"}
    # 第二次生成的上下文里：assistant(tool_calls) 在前、tool 结果紧随其后
    second_messages = llm.calls[1]["messages"]
    assistant = next(m for m in second_messages if m.get("tool_calls"))
    idx = second_messages.index(assistant)
    assert assistant["tool_calls"][0]["function"]["name"] == "set_flag"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"flag": "f1"}
    tool_msg = second_messages[idx + 1]
    assert tool_msg["role"] == "tool" and tool_msg["content"] == "ok"
    assert tool_msg["tool_call_id"] == "call_1"
    # 两步文本聚合进同一 result（validator/落库直接复用旧路径收尾）
    assert result[0] == "你俯身敲击。尘埃落定。"
    # 广播顺序：step1 旁白 → 工具的 system chunk → 等待说明 → step2 旁白
    # （housekeeping 是给玩家看的「正在做什么」，下一轮正文一到前端就会清掉它）
    kinds = [c.type for c in chunks]
    assert kinds == ["narration", "system", "housekeeping", "narration"]


def test_reasoning_content_is_preserved_for_tool_continuation():
    """DeepSeek 思考内容不展示，但必须原样拼回带 tool_calls 的 assistant 消息。"""
    llm = _FakeToolLLM([
        [
            _reasoning("先判断是否需要检定。"),
            _reasoning("需要进行灵感检定。"),
            _call("dice_check", {"skill": "灵感"}),
        ],
        [_text("地图上的涂改痕迹逐渐清晰。")],
    ])
    executor = _RecordingExecutor({
        "dice_check": kp_tools.ToolOutcome("灵感检定成功。"),
    })

    result, chunks = asyncio.run(_run_loop(llm, executor))

    assistant = next(m for m in llm.calls[1]["messages"] if m.get("tool_calls"))
    assert assistant["reasoning_content"] == "先判断是否需要检定。需要进行灵感检定。"
    assert "先判断" not in result[0]
    assert "先判断" not in "".join(c.content for c in chunks)
    assert result[0] == "地图上的涂改痕迹逐渐清晰。"


def test_loop_natural_end_single_step():
    """无工具调用时一步自然收束：llm 只被调一次，无回注消息。"""
    llm = _FakeToolLLM([[_text("门厅里灰尘浮动。")]])
    executor = _RecordingExecutor()
    result, _ = asyncio.run(_run_loop(llm, executor))
    assert len(llm.calls) == 1
    assert executor.received == []
    assert result[0] == "门厅里灰尘浮动。"


# ── 步数上限 ─────────────────────────────────────────────────────────────


def test_step_cap_forces_wrap_up():
    """上限内工具照常执行；超限由系统暂停，不再请求模型编造完成叙述。

    暂停说明是系统事件而非 KP 旁白：不并入 result（不落进叙事、不被终检润色改写）。
    """
    from app.ai import call_budget

    cap = chat_service.MAX_TOOL_LOOP_STEPS
    assert cap == 20
    scripts = [[_text("已处理一项。"), _call("set_flag", {"flag": f"f{i}"}, cid=f"c{i}")]
               for i in range(cap)]
    scripts.append([_text("所有任务都完成了。")])
    llm = _FakeToolLLM(scripts)
    executor = _RecordingExecutor()
    result, chunks = asyncio.run(_run_loop(llm, executor, max_steps=cap))

    assert len(executor.received) == cap
    assert len(llm.calls) == cap                     # 超限后没有额外的模型请求
    assert "已处理一项" in result[0]                 # 已生成内容保留
    assert "所有任务都完成了" not in result[0]
    assert call_budget.TOOL_LOOP_PAUSE_NOTICE not in result[0]
    pauses = [c for c in chunks if c.type == "system" and (c.metadata or {}).get("kind") == "tool_loop_paused"]
    assert [c.content for c in pauses] == [call_budget.TOOL_LOOP_PAUSE_NOTICE]


def test_步数耗尽的暂停说明落成系统事件并排在已生成旁白之后(db_factory, monkeypatch):
    """真实编排：工具循环步数耗尽 → 已执行的工具效果与旁白保留，暂停说明单独落库，不混进 KP 旁白。"""
    from app.ai import call_budget

    monkeypatch.setattr(chat_service, "MAX_TOOL_LOOP_STEPS", 2)
    monkeypatch.setattr(chat_service.kp_tool_loop, "MAX_TOOL_LOOP_STEPS", 2)
    llm = _FakeToolLLM([
        [_text("你翻开第一本册子。"), _call("set_mood", {"mood": "horror"}, cid="m1")],
        [_text("又翻开一本。"), _call("set_mood", {"mood": "sorrow"}, cid="m2")],
        [_text("这一句不该出现。")],
    ])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(True))
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我翻书", actor_id=hero.id, actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)
    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events))

    assert len(llm.calls) == 2
    saved = session_service.get_session_events(db_factory(), session_id)
    narr = [e.content for e in saved if e.event_type == "narration"]
    assert narr and "又翻开一本" in narr[-1] and "不该出现" not in narr[-1]
    assert call_budget.TOOL_LOOP_PAUSE_NOTICE not in "".join(narr)
    kinds = [(e.event_type, (e.metadata_ or {}).get("kind")) for e in saved if e.sequence_num]
    assert ("system", "tool_loop_paused") in kinds
    # 交错顺序：暂停说明在本轮旁白之后
    last_narr = max(i for i, (t, _k) in enumerate(kinds) if t == "narration")
    pause_at = kinds.index(("system", "tool_loop_paused"))
    assert pause_at > last_narr


def test_回合调用预算硬上限仍生效_超限不再追加请求():
    """预算由运行框架管：模型不知道上限，但第 N+1 次请求在 Provider 调用前被拒，已执行的工具效果保留。"""
    from app.ai import call_budget

    class _BudgetedLLM(_FakeToolLLM):
        async def stream_chat(self, messages, tools=None, temperature=0.7, max_tokens=None):
            call_budget.reserve()   # 与真实 Provider 相同：每次请求前预占
            async for delta in super().stream_chat(messages, tools, temperature, max_tokens):
                yield delta

    llm = _BudgetedLLM([[_call("set_flag", {"flag": f"f{i}"}, cid=f"c{i}")] for i in range(5)])
    executor = _RecordingExecutor()

    async def run():
        with call_budget.scope(max_calls=2, max_tokens=10**6, seconds=60):
            return await _run_loop(llm, executor)

    import pytest as _pytest
    with _pytest.raises(call_budget.BudgetExceeded):
        asyncio.run(run())
    assert len(llm.calls) == 2 and len(executor.received) == 2


def test_预算耗尽时各入口落库统一的暂停说明(db_factory, monkeypatch):
    """总预算耗尽不是「请重试」：重新生成等旁路入口也落库准确的暂停说明（重连后可见）。"""
    from app.ai import call_budget

    llm = _FakeToolLLM([[_text("x")]])
    _patch_runtime(monkeypatch, db_factory, llm)

    async def exhausted(*a, **k):
        raise call_budget.BudgetExceeded("预算耗尽")

    monkeypatch.setattr(chat_service, "_run_generation", exhausted)
    db = db_factory()
    session_id, _session, _module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我翻书", actor_id=hero.id, actor_name="伊芙琳")
    asyncio.run(chat_service.run_regenerate_generation(session_id))
    notes = [e.content for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "system"]
    assert call_budget.BUDGET_PAUSE_NOTICE in notes
    assert "（重新生成中断，请重试）" not in notes


def test_KP实际上下文与工具说明不提前宣告配额_强调必要执行(db_factory):
    from app.ai.context import build_kp_context

    db = db_factory()
    _sid, session, module, hero = _seed(db)
    messages = build_kp_context(session, module, hero, [], rules_lookup_enabled=True,
                                module_lookup_enabled=True)
    llm = _FakeToolLLM([[_text("等待行动。")]])
    asyncio.run(_run_loop(llm, _RecordingExecutor(), messages=messages))
    actual = "\n".join(str(m.get("content") or "") for m in llm.calls[0]["messages"])
    assert "不要为了节省调用而省略必要查询或操作" in actual
    assert "叙述不能代替执行" in actual
    assert "最多 2 次" not in actual
    for schema in llm.calls[0]["tools"]:
        if schema["function"]["name"] in {"rule_lookup", "module_lookup"}:
            assert "最多" not in schema["function"]["description"]


def test_工具拒绝结果如实回注_不要求模型编造缺失资料():
    refusal = "本次未取得新资料，不得编造内容或声称查阅成功。"
    llm = _FakeToolLLM([[_call("module_lookup", {"query": "缺失线索"})], [_text("尚不能确定。")]])
    executor = _RecordingExecutor({"module_lookup": kp_tools.ToolOutcome(refusal)})
    result, _ = asyncio.run(_run_loop(llm, executor))
    assert any(m.get("role") == "tool" and m.get("content") == refusal for m in llm.calls[1]["messages"])
    assert "尚不能确定" in result[0]


# ── 查阅配额（真实执行器）─────────────────────────────────────────────────


def test_lookup_quota_shared_between_rule_and_module(db_factory):
    """rule_lookup 与 module_lookup 合计每轮最多 2 次，超限执行器返回拒绝文本。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=["", "", [], [], []],
    )

    async def _go():
        r1 = await execute(ToolCall(id="a", name="rule_lookup", arguments={"query": "擒抱"}))
        r2 = await execute(ToolCall(id="b", name="module_lookup", arguments={"query": "书房"}))
        r3 = await execute(ToolCall(id="c", name="rule_lookup", arguments={"query": "追逐"}))
        return r1, r2, r3

    r1, r2, r3 = asyncio.run(_go())
    assert "查阅规则书" in r1.result_text          # 正常回灌（空库走降级文案）
    assert "模组原文" in r2.result_text
    assert "配额已用完" in r3.result_text          # 第 3 次被拒
    assert not r3.chunks                          # 拒绝时不再出「翻阅」提示


# ── 裁定轮兜底补掷 ────────────────────────────────────────────────────────


def test_requires_check_fallback_rolls_deterministically(db_factory):
    """裁定轮（requires_check）降温 0.2；模型既没调工具也没写指令 →
    确定性补掷计划指定的检定（真人明骰 → 挂「待玩家投骰」并就此收束）。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查", difficulty="normal"))
    llm = _FakeToolLLM([[_text("你俯身叩击书桌侧板。")]])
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

    chunks = asyncio.run(_go())

    assert llm.calls[0]["temperature"] == _CHECK_TURN_TEMPERATURE  # 裁定轮降温
    assert len(llm.calls) == 1                    # 补掷挂起后不再继续生成
    assert any(c.type == "check_request" for c in chunks)  # 已广播「待玩家投骰」
    pending = (db.get(GameSession, session_id).turn_state or {}).get("pending_checks") or {}
    assert pending and list(pending.values())[0]["skill"] == "侦查"


def test_requires_check_model_calls_tool_no_double_roll(db_factory):
    """模型自己调了 dice_check：不再兜底补掷（只挂一次待投骰）。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    plan = TurnPlan(requires_check=True, check=CheckPlan(skill="侦查"))
    llm = _FakeToolLLM([
        [_text("你凑近细看。"), _call("dice_check", {"skill": "侦查", "difficulty": "normal"})],
    ])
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

    chunks = asyncio.run(_go())
    assert len(llm.calls) == 1
    assert sum(1 for c in chunks if c.type == "check_request") == 1
    pending = (db.get(GameSession, session_id).turn_state or {}).get("pending_checks") or {}
    assert len(pending) == 1


def test_planned_combat_fallback_starts_once_when_model_omits_tool(db_factory):
    """规划器已裁定开战时，即使 KP 只写叙事不调工具，也必须进入战斗轮且不能重复创建。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    hero.base_attributes = {"DEX": 80, "CON": 50, "SIZ": 50}
    hero.system_data = {"hitPoints": {"current": 10, "max": 10}}
    module.npcs = [{
        "id": "listener",
        "name": "循声者",
        "attributes": {"DEX": 20, "CON": 50, "SIZ": 50},
        "skills": {"格斗(斗殴)": 40, "闪避": 20},
        "weapon": "利爪",
    }]
    db.commit()
    plan = TurnPlan(
        turn_kind="combat",
        player_intent="冲上去攻击循声者",
        combat=CombatPlan(
            should_start=True,
            enemies=["循声者"],
            trigger="伊芙琳主动攻击循声者",
        ),
    )
    llm = _FakeToolLLM([[_text("利爪怪物迎面扑来。")]])

    async def _ensure():
        return [
            chunk async for chunk in chat_service._ensure_planned_combat(
                db, session_id, session, module, hero, [], llm, plan,
            )
        ]

    first = asyncio.run(_ensure())
    state = combat_service.get_combat(db.get(GameSession, session_id))
    assert state and state["active"] is True
    # name 是对外称呼（玩家还没认出时会被遮）；这里测的是战斗有没有起来
    assert any(p.get("true_name") == "循声者" for p in state["initiative"])
    assert any(chunk.type == "combat_start" for chunk in first)

    second = asyncio.run(_ensure())
    assert second == []


# ── 文本指令兜底 ──────────────────────────────────────────────────────────


def test_text_command_fallback_executes_via_registry():
    """模型没走工具、把指令写成文本（[SET_FLAG hint_x]）→ 解析成合成 ToolCall
    交同一执行器；指令文本不泄漏进旁白。"""
    llm = _FakeToolLLM([
        [_text("她说完那句话。\n\n[SET_FLAG hint_x]")],
        [_text("空气骤然安静。")],
    ])
    executor = _RecordingExecutor()
    result, _ = asyncio.run(_run_loop(llm, executor))
    assert [c.name for c in executor.received] == ["set_flag"]
    assert executor.received[0].arguments == {"flag": "hint_x"}
    assert "SET_FLAG" not in result[0] and "hint_x" not in result[0]
    assert "空气骤然安静" in result[0]


# ── 未知工具名 ────────────────────────────────────────────────────────────


def test_unknown_tool_returns_error_result_no_crash(db_factory):
    """未知工具名：执行器回「无此工具」结果，loop 正常继续、不崩。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=["", "", [], [], []],
    )
    llm = _FakeToolLLM([
        [_call("bogus_tool", {"x": 1})],
        [_text("叙述继续。")],
    ])
    result = ["", "", [], [], []]

    async def _go():
        return [
            c async for c in chat_service._run_kp_agent_loop(
                llm, [{"role": "system", "content": "KP"}], result, execute,
            )
        ]

    asyncio.run(_go())
    tool_msgs = [m for m in llm.calls[1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs and "无此工具" in tool_msgs[0]["content"]
    assert result[0] == "叙述继续。"


# ── 开关分流 ─────────────────────────────────────────────────────────────


class _Profile:
    def __init__(self, use_tool_calls: bool):
        self.use_tool_calls = use_tool_calls


def _patch_runtime(monkeypatch, db_factory, llm):
    import app.database as database
    from app.services.room_hub import room_hub

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(chat_service, "get_llm", lambda: llm)
    monkeypatch.setattr(chat_service, "get_fast_llm", lambda: llm)
    monkeypatch.setattr(room_hub, "broadcast", lambda *a, **k: None)


def test_switch_off_uses_legacy_path(db_factory, monkeypatch):
    """工具调用开关关闭：不调原生 stream_chat。默认经文本指令适配层（内层仍是 stream），
    叙事结果与旧路径一致。"""

    llm = _FakeToolLLM([[_text("不该被用到。")]])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(False))

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我环顾四周", actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)

    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events))

    assert llm.calls == []            # stream_chat（loop 路径）未被调用
    assert llm.stream_calls           # 旧路径 stream 被调用
    narrs = [e for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert narrs and narrs[-1].content == "旧路径叙事。"


def test_switch_on_uses_agent_loop(db_factory, monkeypatch):
    """开关开启且 Provider 支持工具：走 agent loop（stream_chat + 工具清单 + 工具模式提示）。"""

    llm = _FakeToolLLM([[_text("loop 路径叙事。")]])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(True))

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我环顾四周", actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)

    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events))

    assert llm.stream_calls == []     # 旧路径未被调用
    assert len(llm.calls) == 1        # loop 路径一步自然收束
    tool_names = {t["function"]["name"] for t in llm.calls[0]["tools"]}
    assert "dice_check" in tool_names
    # 未挂规则书 / 原文索引未就绪：对应查阅工具不提供（镜像旧路径不广告）
    assert "rule_lookup" not in tool_names and "module_lookup" not in tool_names
    sys_texts = [m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system"]
    assert any("工具调用模式" in t for t in sys_texts)
    narrs = [e for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert narrs and narrs[-1].content == "loop 路径叙事。"


def test_say_tool_interleaves_dialogue_in_persist_order(db_factory):
    """say() 工具：台词经 result 交错标记记录（不在 loop 中直接落库），_persist_narration
    收尾时按偏移与旁白交错落库——resync 顺序为 旁白→台词→旁白，而非台词抢到旁白之前。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=result,
    )
    llm = _FakeToolLLM([
        [_text("门开了。"), _call("say", {"who": "管家", "text": "欢迎光临。"})],
        [_text("他转身离去。")],
    ])
    chunks = asyncio.run(_collect_loop(llm, result, execute))

    # 台词记入交错标记与 extracted（供世界记忆），偏移＝首段旁白长度；loop 内未直接落库
    assert result[3] == [(len("门开了。"), "管家", "欢迎光临。")]
    assert ("管家", "欢迎光临。") in result[2]
    assert session_service.get_session_events(db, session_id) == []

    # 落库后事件顺序正确交错
    chat_service._persist_narration(db, session_id, result)
    evs = [(e.event_type, e.content)
           for e in session_service.get_session_events(db, session_id)]
    assert evs == [
        ("narration", "门开了。"),
        ("dialogue", "欢迎光临。"),
        ("narration", "他转身离去。"),
    ]
    # 广播里含 dialogue 气泡（实时也能看到）
    kinds = [c.type for c in chunks]
    assert "dialogue" in kinds


def _seed_say(db_factory):
    """一间店、一个店主：say() 相关用例的公共起手。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    module.npcs = [{"id": "npc_knott", "name": "史蒂芬·诺特先生"}]
    db.commit()
    return db, session_id, session, module, hero


def test_say_tool_refuses_to_voice_player_or_teammate(db_factory):
    """守卫：say() 归到玩家/队友名下时驳回、不出气泡；对在场 NPC 正常出气泡。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    ally = Character(name="亨利·卡特", rule_system="coc", is_player=False)
    module.npcs = [{"id": "npc_knott", "name": "史蒂芬·诺特先生"}]
    db.add(ally)
    db.commit()
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [ally], llm=None, result=result,
    )

    async def _go():
        rp = await execute(ToolCall(id="1", name="say",
                                    arguments={"who": "伊芙琳·哈特", "text": "我们走吧。"}))
        ra = await execute(ToolCall(id="2", name="say",
                                    arguments={"who": "亨利", "text": "跟上。"}))
        rn = await execute(ToolCall(id="3", name="say",
                                    arguments={"who": "史蒂芬·诺特先生", "text": "欢迎光临。"}))
        return rp, ra, rn

    rp, ra, rn = asyncio.run(_go())
    assert "拒绝" in rp.result_text and not rp.chunks       # 玩家：驳回、无气泡
    assert "拒绝" in ra.result_text and not ra.chunks       # 队友（名字片段）：驳回
    # NPC：正常出气泡。玩家还没听人报过名字，气泡上是对外称呼——
    # 陌生人开口时你本来就不知道他叫什么（见 npc_identity）
    assert rn.chunks and result[3] == [(0, npc_identity.UNKNOWN_LABEL, "欢迎光临。")]


def test_say_tool_rejects_named_npc_in_production(db_factory):
    """生产 LLM 路径下，有名 NPC 必须走 npc_act，不允许 KP 用 say 代言。"""
    db = db_factory()
    session_id, session, module, hero = _seed_say(db_factory) if False else (None, None, None, None)
    # 独立起手，避免复用 fixture 误建两份
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    module.npcs = [{"id": "npc_knott", "name": "史蒂芬·诺特先生"}]
    db.commit()
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=object(), result=result,
    )
    outcome = asyncio.run(execute(ToolCall(
        id="1", name="say", arguments={"who": "史蒂芬·诺特先生", "text": "欢迎光临。"},
    )))
    assert "npc_act" in outcome.result_text
    assert not outcome.chunks


def test_say_tool_uses_real_name_once_players_have_heard_it(db_factory):
    """KP 在叙事里点过名之后，气泡就该改口叫真名。"""
    db, session_id, session, module, hero = _seed_say(db_factory)
    session_service.add_event(
        db, session_id, "narration", "柜台后的史蒂芬·诺特先生放下账本。", actor_name="KP",
    )
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=result,
    )
    asyncio.run(execute(ToolCall(
        id="1", name="say", arguments={"who": "史蒂芬·诺特先生", "text": "欢迎光临。"},
    )))
    assert result[3] == [(0, "史蒂芬·诺特先生", "欢迎光临。")]


def test_say_tool_self_introduction_switches_name_immediately(db_factory):
    """自报家门那一刻就改口，否则会是「不明存在：我叫史蒂芬·诺特」。"""
    db, session_id, session, module, hero = _seed_say(db_factory)
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=result,
    )
    asyncio.run(execute(ToolCall(
        id="1", name="say",
        arguments={"who": "史蒂芬·诺特先生", "text": "我是史蒂芬·诺特先生，这家店的主人。"},
    )))
    assert result[3][0][1] == "史蒂芬·诺特先生"


def test_say_tool_counts_this_turn_narration(db_factory):
    """本轮旁白刚点过名，气泡就该改口——旁白要到回合收尾才落库，masker 读的是库里的
    快照，不把 result[0] 算进判据就会出现「旁白写着诺特先生、气泡叫他陌生男性」。"""
    db, session_id, session, module, hero = _seed_say(db_factory)
    result = ["柜台后的史蒂芬·诺特先生放下账本。", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=result,
    )
    asyncio.run(execute(ToolCall(
        id="1", name="say", arguments={"who": "史蒂芬·诺特先生", "text": "欢迎光临。"},
    )))
    assert result[3][0][1] == "史蒂芬·诺特先生"


def test_say_tool_counts_earlier_line_this_turn(db_factory):
    """别人先喊过他的名字，轮到他开口时也该是真名。"""
    db, session_id, session, module, hero = _seed_say(db_factory)
    result = ["", "", [], [], []]
    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], llm=None, result=result,
    )

    async def _go():
        await execute(ToolCall(id="1", name="say", arguments={
            "who": "报童", "text": "史蒂芬·诺特先生，您的报纸。",
        }))
        await execute(ToolCall(id="2", name="say", arguments={
            "who": "史蒂芬·诺特先生", "text": "搁那儿吧。",
        }))

    asyncio.run(_go())
    assert result[3][1][1] == "史蒂芬·诺特先生"


def test_reorder_turn_events_interleaves_by_broadcast_offset(db_factory):
    """收尾重排：loop 内先落库的工具事件(小序号) + 旁白后落库(大序号)，按广播偏移重排后，
    resync 顺序恢复为「旁白→骰子→旁白」的交错，而非「骰子→旁白→旁白」。"""
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    # 模拟落库时机：骰子先落（loop 内）、两段旁白后落（收尾）
    e_dice = session_service.add_event(db, session_id, "dice", "聆听：失败", actor_name="系统")
    e_n1 = session_service.add_event(db, session_id, "narration", "门厅一片死寂。", actor_name="KP")
    e_n2 = session_service.add_event(db, session_id, "narration", "什么都没听见。", actor_name="KP")
    base_seq = min(e_dice.sequence_num, e_n1.sequence_num, e_n2.sequence_num) - 1
    # 广播偏移：旁白1(0) → 骰子(len 旁白1) → 旁白2(len 旁白1)；同偏移下骰子先于旁白2（loop 先追加）
    off = len("门厅一片死寂。")
    event_order = [(off, e_dice.id), (0, e_n1.id), (off, e_n2.id)]
    chat_service._reorder_turn_events(db, session_id, event_order, base_seq)

    ordered = [(e.event_type, e.content)
               for e in session_service.get_session_events(db, session_id)]
    assert ordered == [
        ("narration", "门厅一片死寂。"),
        ("dice", "聆听：失败"),
        ("narration", "什么都没听见。"),
    ]


def test_tool_loop_group_check_suspends_after_narration_for_human_roll(
    db_factory, monkeypatch,
):
    """公开群检遇到真人时，先保留已生成旁白，再发待投请求并暂停后续叙事。"""

    llm = _FakeToolLLM([
        [_text("门厅一片死寂。"), _call("dice_check", {"skill": "聆听", "chars": "在场"})],
        [_text("什么都没听见。")],
    ])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(True))

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我仔细听", actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)

    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events))

    saved = session_service.get_session_events(db_factory(), session_id)
    assert [e.event_type for e in saved if e.event_type == "narration"] == ["narration"]
    requests = [
        e for e in saved
        if e.event_type == "system" and (e.metadata_ or {}).get("kind") == "group_check"
    ]
    assert len(requests) == 1
    assert requests[0].metadata_["skill"] == "聆听"
    assert len(llm.calls) == 1


async def _collect_loop(llm, result, execute) -> list[str]:
    return [
        c async for c in chat_service._run_kp_agent_loop(
            llm, [{"role": "system", "content": "KP"}], result, execute,
        )
    ]


# ── 注册表完整性 ──────────────────────────────────────────────────────────


def test_registry_covers_all_regex_commands():
    """注册表收编全部终止型指令 + say（结构化对话工具）；GROUP 仍是纯文本标注不入表。"""
    tags = {spec.tag for spec in kp_tools.REGISTRY}
    assert tags == {
        "DICE_CHECK", "ROLL_DICE", "OPPOSED_CHECK", "SAN_CHECK", "HP_CHANGE", "NPC_ACT",
        "SCENE_CHANGE", "RULE_LOOKUP", "MODULE_LOOKUP", "RECALL_HISTORY",
        "SET_FLAG", "CLEAR_FLAG", "BEAT",
        "HANDOUT", "SAY", "START_COMBAT", "START_CHASE", "TRAVEL_SUGGEST",
        "BLOCK_PATH", "UNBLOCK_PATH", "MARK_SEEN", "SET_MOOD", "CLARIFY_INTENT",
    }
    assert "GROUP" not in tags
    required = {spec.name: spec.parameters["required"] for spec in kp_tools.REGISTRY}
    # reason 必填：投骰卡上的「因何而检」是玩家投骰前唯一能看到的说明，不能靠 KP 自觉
    assert required["dice_check"] == ["skill", "reason"]
    assert required["roll_dice"] == ["notation", "reason"]
    assert required["say"] == ["who", "text"]
    assert required["npc_act"] == ["npc_id", "trigger"]
    assert required["rule_lookup"] == ["query"]
    assert required["module_lookup"] == ["query"]
    assert required["set_flag"] == ["flag"]
    assert required["beat"] == ["id"]
    assert required["handout"] == ["id"]
    assert required["clarify_intent"] == ["question"]
    # OpenAI schema 形态 + exclude 裁剪
    schemas = kp_tools.openai_tool_schemas(exclude={"rule_lookup"})
    names = [s["function"]["name"] for s in schemas]
    assert "rule_lookup" not in names and "dice_check" in names
    assert all(s["type"] == "function" for s in schemas)


def test_executor_dispatch_covers_registry():
    """loop 工具执行器的分发表须与注册表严格同步：加了工具却没接 handler → 此测试失败提醒。"""
    from app.services.chat_service import _build_kp_tool_executor
    ex = _build_kp_tool_executor(None, "s", None, None, None, None, None, ["", "", [], [], []])
    assert ex._handled_tools == set(kp_tools.TOOLS_BY_NAME)


# ── 等待期文案 ──────────────────────────────────────────────────────────
# 调过工具就必须再跑一轮（哪怕只为确认「没有更多工具」），那一轮往往几乎不产文本：
# 屏幕上只剩一个不动的脉冲点。循环在每次工具执行后补一条 housekeeping 说明在做什么。


def _housekeeping_notes(chunks: list) -> list[str]:
    return [c.content for c in chunks if c.type == "housekeeping"]


def test_emits_wait_note_after_tool_step():
    """执行完工具、要再跑一轮时给出说明，且按工具类型措辞。"""
    llm = _FakeToolLLM([
        [_text("你俯身查看。"), _call("dice_check", {"skill": "侦查"})],
        [_text("尘埃落定。")],
    ])
    _result, chunks = asyncio.run(_run_loop(llm, _RecordingExecutor()))

    notes = _housekeeping_notes(chunks)
    assert len(notes) == 1
    assert "结算这次检定" in notes[0]


def test_wait_note_falls_back_for_unmapped_tools():
    """没有专门措辞的工具（say/npc_act 等）用通用说法，而不是漏掉说明。"""
    llm = _FakeToolLLM([
        [_call("say", {"npc": "乘务员", "text": "别过去"})],
        [_text("他往后缩了缩。")],
    ])
    _result, chunks = asyncio.run(_run_loop(llm, _RecordingExecutor()))

    notes = _housekeeping_notes(chunks)
    assert len(notes) == 1 and "守秘人正在继续" in notes[0]


def test_no_wait_note_when_loop_ends_naturally():
    """一次工具都没调 → 本轮就此结束，不该凭空冒出一句「正在…」。"""
    llm = _FakeToolLLM([[_text("车厢安静下来。")]])
    _result, chunks = asyncio.run(_run_loop(llm, _RecordingExecutor()))

    assert _housekeeping_notes(chunks) == []


def test_no_wait_note_when_suspended():
    """挂起（如已挂待玩家投骰）→ 本轮收束，不再有下一轮，也就不需要说明。"""
    llm = _FakeToolLLM([
        [_text("请投骰。"), _call("dice_check", {"skill": "幸运"})],
    ])
    executor = _RecordingExecutor({
        "dice_check": kp_tools.ToolOutcome("pending", suspend=True),
    })
    _result, chunks = asyncio.run(_run_loop(llm, executor))

    assert _housekeeping_notes(chunks) == []


# ── 「要不要去某地」的卡片押后到本轮末尾 ────────────────────────────────────


def _card(kind: str = "travel_suggest", content: str = "要前往【老房子】吗？"):
    return chat_service._make_chunk(
        "system", content, metadata={"kind": kind, "scene_id": "s2"}, event_id="ev-card",
    )


def _chunk_kinds(chunks) -> list[str]:
    """把广播序列压成可读形状：文本记 'text'，卡片记其 kind。"""
    out = []
    for c in chunks:
        if isinstance(c, str):
            out.append("text")
        else:
            out.append(((getattr(c, "metadata", None) or {}).get("kind")) or getattr(c, "type", "?"))
    return out


def test_前往建议卡押后到本轮末尾():
    """模型常写到段落中间就调 travel_suggest（提示词要求放末尾也不听），卡片于是插进旁白里
    把话截断。押后之后，它必须落在本轮最后一段文字之后。"""
    llm = _FakeToolLLM([
        [_text("诺特摊开信封。"), _call("travel_suggest", {"scene_id": "s2"})],
        [_text("他抬头看你。")],
    ])
    executor = _RecordingExecutor({
        "travel_suggest": kp_tools.ToolOutcome("已挂卡", chunks=[_card()]),
    })
    result, chunks = asyncio.run(_run_loop(llm, executor))

    kinds = _chunk_kinds(chunks)
    assert "travel_suggest" in kinds
    assert kinds.index("travel_suggest") == len(kinds) - 1     # 排在所有广播之后
    assert result[0].endswith("他抬头看你。")                   # 押后不影响叙事聚合


def test_押后的卡不进重排清单():
    """不记 event_order → reorder_turn_events 会把它追加到本轮最后，
    落库顺序因此与屏幕顺序一致，不必另写一套排序。"""
    llm = _FakeToolLLM([
        [_text("一段旁白。"), _call("travel_suggest", {"scene_id": "s2"})],
        [_text("又一段。")],
    ])
    executor = _RecordingExecutor({
        "travel_suggest": kp_tools.ToolOutcome("已挂卡", chunks=[_card()]),
    })
    order: list = []
    result = ["", "", [], [], []]
    asyncio.run(_drain(chat_service._run_kp_agent_loop(
        llm, [{"role": "system", "content": "KP"}], result, executor, event_order=order,
    )))
    assert [eid for _off, eid in order] == []      # 卡片没进清单


def test_挂起时押后的卡照样放出来():
    """本轮因待投骰而挂起 → 也要把卡片放出去，否则它就永远不出现了。"""
    llm = _FakeToolLLM([
        [_text("你俯身细看。"), _call("travel_suggest", {"scene_id": "s2"}), _call("dice_check", {"skill": "侦查"})],
    ])
    executor = _RecordingExecutor({
        "travel_suggest": kp_tools.ToolOutcome("已挂卡", chunks=[_card()]),
        "dice_check": kp_tools.ToolOutcome("pending", suspend=True),
    })
    _result, chunks = asyncio.run(_run_loop(llm, executor))

    kinds = _chunk_kinds(chunks)
    assert kinds[-1] == "travel_suggest"


def test_其它工具卡不受影响():
    """只押后行动提示卡；骰子、检定请求这类要留在叙事的对应位置。"""
    dice = chat_service._make_chunk("dice", "侦查 55", metadata={"kind": "dice"}, event_id="ev-d")
    llm = _FakeToolLLM([
        [_text("前半。"), _call("set_flag", {"flag": "f1"})],
        [_text("后半。")],
    ])
    executor = _RecordingExecutor({"set_flag": kp_tools.ToolOutcome("ok", chunks=[dice])})
    order: list = []
    result = ["", "", [], [], []]
    chunks = asyncio.run(_drain(chat_service._run_kp_agent_loop(
        llm, [{"role": "system", "content": "KP"}], result, executor, event_order=order,
    )))
    assert [eid for _off, eid in order] == ["ev-d"]            # 照常进重排清单
    assert _chunk_kinds(chunks).index("dice") < len(chunks) - 1  # 不在末尾


def test_思考签名随工具结果原样回传():
    """Gemini 要求回传工具结果时带回 thought_signature，丢了下一轮就被拒（400）。
    本地合成的调用没有该字段，也不该凭空造一个。"""
    sig = {"google": {"thought_signature": "EpoHCpcH…"}}
    llm = _FakeToolLLM([
        [_text("诺特开口。"), StreamDelta(kind="tool_call", tool_call=ToolCall(
            id="c1", name="say", arguments={"who": "诺特", "text": "去街上看看"}, extra_content=sig))],
        [_text("他站起身。")],
    ])
    executor = _RecordingExecutor()
    asyncio.run(_run_loop(llm, executor))

    # 第二次请求里回传的 assistant 消息
    sent = llm.calls[1]["messages"]
    assistant = next(m for m in sent if m.get("role") == "assistant" and m.get("tool_calls"))
    assert assistant["tool_calls"][0]["extra_content"] == sig


def test_本地合成的调用不带该字段():
    """文本指令兜底造出来的调用不是模型真的调的，不该伪造签名。"""
    llm = _FakeToolLLM([
        [_text("[SET_FLAG: f1]")],
        [_text("尘埃落定。")],
    ])
    executor = _RecordingExecutor()
    asyncio.run(_run_loop(llm, executor))

    assistant = next(
        m for m in llm.calls[1]["messages"] if m.get("role") == "assistant" and m.get("tool_calls")
    )
    assert "extra_content" not in assistant["tool_calls"][0]


def test_正文SAY气泡与say工具同一口径遮名(db_factory):
    """同一个 NPC，调 say() 的气泡遮名、正文 [SAY] 的气泡却署真名——两条出口要一致。

    第一步 say() 让香澄自报家门，第二步正文 [SAY] 里她再开口：此时 say() 那句还只在
    result 里攒着没落库，也得算进「玩家认识她了」。怪物没被点过名，照常遮住。
    """
    db = db_factory()
    sid, session, module, hero = _seed(db)
    module.npcs = [
        {"id": "npc_student", "name": "香澄澪", "description": "学生服青年"},
        {"id": "npc_field", "name": "田间潜随者（莎布·尼古拉丝化身）", "description": "山顶的神"},
    ]
    db.commit()
    llm = _FakeToolLLM([
        [_call("say", {"who": "香澄澪", "text": "我叫香澄澪。"})],
        [_text("[SAY: who=香澄澪]跟我来。[/SAY]"
               "[SAY: who=田间潜随者（莎布·尼古拉丝化身）]回来……[/SAY]")],
    ])
    result = ["", "", [], [], []]
    # 这条用例验的是「遮名口径一致」，不是 say 的生产守卫；执行器传 llm=None 走确定性
    # 旧出口，避免与「有名 NPC 必须 npc_act」的生产守卫混在一起。
    execute = chat_service._build_kp_tool_executor(
        db, sid, session, module, hero, [], None, result,
    )
    chunks = asyncio.run(_drain(chat_service._run_kp_agent_loop(
        llm, [{"role": "system", "content": "KP"}], result, execute,
        masker_factory=lambda: npc_identity.build_masker(db, sid, module),
    )))
    names = [c.actor_name for c in chunks if c.type in ("dialogue", "npc_dialogue")]
    assert names == ["香澄澪", "香澄澪", npc_identity.UNKNOWN_LABEL]
    assert [who for _o, who, _t in result[3]] == names


# ── 旁路回合（_run_kp_turn：投骰续写 / 申请检定 / 战斗余波 / 前往）开关分流 ──────────


def _kp_turn_runtime(monkeypatch, db_factory, llm, use_tool_calls: bool) -> list:
    """旁路回合的运行期桩：记下广播、收尾不起后台任务。返回广播清单。"""
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(use_tool_calls))
    sent: list = []
    from app.services.room_hub import room_hub
    monkeypatch.setattr(room_hub, "broadcast", lambda room, chunk: sent.append(chunk))

    async def _noop_finish(db, sid, llm):
        return None
    monkeypatch.setattr(chat_service, "_finish_generation", _noop_finish)
    return sent


def _check_requests(db_factory, session_id, skill):
    return [
        e for e in session_service.get_session_events(db_factory(), session_id)
        if e.event_type == "system" and (e.metadata_ or {}).get("skill") == skill
    ]


def test_kp_turn_switch_on_uses_agent_loop(db_factory, monkeypatch):
    """检定续写等旁路与主路径同口径：开关开启 → 走 agent loop（带工具清单 + 工具模式提示）。"""
    llm = _FakeToolLLM([[_text("门后只有灰尘。")]])
    _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我推开门", actor_name="伊芙琳")

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "侦查：成功。请续写", split_aware=True,
    ))

    assert llm.stream_calls == [] and len(llm.calls) == 1
    tool_names = {t["function"]["name"] for t in llm.calls[0]["tools"]}
    assert "dice_check" in tool_names
    assert "rule_lookup" not in tool_names and "module_lookup" not in tool_names
    assert any("工具调用模式" in m["content"] for m in llm.calls[0]["messages"] if m["role"] == "system")
    assert llm.calls[0]["messages"][-2]["content"] == "侦查：成功。请续写"   # 续写提示仍是本轮输入
    narrs = [e for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert [n.content for n in narrs] == ["门后只有灰尘。"]


def test_kp_turn_switch_off_keeps_legacy_path(db_factory, monkeypatch):
    llm = _FakeToolLLM([[_text("不该被用到。")]])
    _kp_turn_runtime(monkeypatch, db_factory, llm, False)
    db = db_factory()
    session_id, session, module, hero = _seed(db)

    asyncio.run(chat_service._run_kp_turn(db, session_id, session, module, hero, [], "续写"))

    assert llm.calls == [] and llm.stream_calls
    narrs = [e for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert narrs and narrs[-1].content == "旧路径叙事。"


def test_kp_turn_loop_executes_tools_instead_of_regex(db_factory, monkeypatch):
    """loop 路径的指令在循环内执行：dice_check 挂出待投请求后收束，不再二次处理文本。"""
    llm = _FakeToolLLM([
        [_text("地板下传来刮擦声。"), _call("dice_check", {"skill": "聆听", "chars": "伊芙琳"})],
        [_text("不该走到这一步。")],
    ])
    _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)

    asyncio.run(chat_service._run_kp_turn(db, session_id, session, module, hero, [], "续写"))

    assert len(llm.calls) == 1                       # 挂起：真人投骰前不再续写
    assert len(_check_requests(db_factory, session_id, "聆听")) == 1


def test_kp_turn_requested_check_via_tool_no_double_fallback(db_factory, monkeypatch):
    """申请检定 + 模型调了 dice_check：只挂一张，确定性兜底识别为已挂、不再补。"""
    llm = _FakeToolLLM([[_call("dice_check", {"skill": "侦查", "difficulty": "hard", "chars": "伊芙琳"})]])
    sent = _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "申请侦查",
        requested_check=(hero, "侦查"), focus_member=hero.name, split_aware=True,
    ))

    reqs = _check_requests(db_factory, session_id, "侦查")
    assert len(reqs) == 1 and reqs[0].metadata_.get("difficulty") == "hard"
    assert any(getattr(c, "id", None) == reqs[0].id for c in sent)   # 攒着的检定卡最终放出


def test_kp_turn_requested_check_drops_long_narration_keeps_tool_card(db_factory, monkeypatch):
    """申请检定轮写了长揣测旁白又调了工具：旁白不广播不落库，检定卡照常广播。"""
    long = "伊芙琳的目光扫过书架。灰尘在光里浮着，一本书的书脊明显比旁边的新，像是最近有人取下又放回去过。" * 2
    llm = _FakeToolLLM([[_text(long), _call("dice_check", {"skill": "侦查", "chars": "伊芙琳"})]])
    sent = _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "申请侦查",
        requested_check=(hero, "侦查"), focus_member=hero.name, split_aware=True,
    ))

    evs = session_service.get_session_events(db_factory(), session_id)
    assert not [e for e in evs if e.event_type == "narration"]
    assert not [c for c in sent if getattr(c, "type", None) == "narration"]
    reqs = _check_requests(db_factory, session_id, "侦查")
    assert len(reqs) == 1
    assert any(getattr(c, "id", None) == reqs[0].id for c in sent)


def test_kp_turn_requested_check_fallback_when_model_only_narrates(db_factory, monkeypatch):
    """申请检定轮模型只写一句引子、没发检定：确定性兜底补挂（与旧路径同一守卫）。"""
    llm = _FakeToolLLM([[_text("书架静静立着。")]])
    _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "申请侦查",
        requested_check=(hero, "侦查"), focus_member=hero.name, split_aware=True,
    ))

    assert len(_check_requests(db_factory, session_id, "侦查")) == 1
    narrs = [e for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert [n.content for n in narrs] == ["书架静静立着。"]


def test_kp_turn_requested_blind_check_fallback_continues_narration(db_factory, monkeypatch):
    """申请心理学（强制暗投）但 KP 漏调 dice_check 并写了长旁白：
    1) 未掷骰前的长揣测旁白被丢弃；
    2) 后置兜底补掷暗投并广播暗投卡；
    3) 暗投结果回灌 KP 续写，续写旁白正常广播并落库（不会停在暗投卡后无内容）。"""
    speculation = "风把草叶压下去，又松开。青年答完话，把手插回袖口，目光没有挪开。" * 2
    after_blind = "他答得太快，嘴角那点礼貌的弧度却僵了一瞬，显然对夜里的活动有所隐瞒，并没有把实话说全。" * 2
    llm = _FakeToolLLM([
        [_text(speculation)],
        [_text(after_blind)],
    ])
    sent = _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    hero.skills = {**(hero.skills or {}), "心理学": 60}
    db.commit()

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "申请心理学",
        requested_check=(hero, "心理学"), focus_member=hero.name, split_aware=True,
    ))

    assert len(llm.calls) == 2
    # 第二次调用（暗投续写）收到了暗投结果提示
    cont_user_msgs = [m["content"] for m in llm.calls[1]["messages"] if m.get("role") == "user"]
    assert cont_user_msgs and "暗投" in cont_user_msgs[-1] and "心理学" in cont_user_msgs[-1]

    evs = session_service.get_session_events(db_factory(), session_id)
    dice_evs = [e for e in evs if e.event_type == "dice" and (e.metadata_ or {}).get("blind")]
    assert len(dice_evs) == 1
    narrs = [e.content for e in evs if e.event_type == "narration"]
    assert narrs == [after_blind]

    # 广播顺序：先暗投卡，后续写旁白；未掷骰前的揣测不广播
    sent_types = [getattr(c, "type", None) for c in sent]
    assert "dice" in sent_types and "narration" in sent_types
    assert sent_types.index("dice") < sent_types.index("narration")
    sent_narr = "".join(getattr(c, "content", "") for c in sent if getattr(c, "type", None) == "narration")
    assert sent_narr == after_blind


def test_kp_turn_requested_blind_check_via_tool_keeps_post_roll_narration(db_factory, monkeypatch):
    """申请心理学（强制暗投）且 KP 主动在循环内调 dice_check 并续写长旁白：
    骰子在循环内已即时落定，hold_for_check 不应把暗投后的长旁白当成未定揣测丢弃，也不触发重复补掷。"""
    after_blind = "他说话时指节微微收紧，眼神从木牌方向很快收回，你能感觉到他正在刻意绕开真正的原因。" * 2
    llm = _FakeToolLLM([
        [_call("dice_check", {"skill": "心理学", "difficulty": "normal", "chars": "伊芙琳"})],
        [_text(after_blind)],
    ])
    sent = _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    hero.skills = {**(hero.skills or {}), "心理学": 60}
    db.commit()

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "申请心理学",
        requested_check=(hero, "心理学"), focus_member=hero.name, split_aware=True,
    ))

    assert len(llm.calls) == 2
    evs = session_service.get_session_events(db_factory(), session_id)
    dice_evs = [e for e in evs if e.event_type == "dice" and (e.metadata_ or {}).get("blind")]
    assert len(dice_evs) == 1
    narrs = [e.content for e in evs if e.event_type == "narration"]
    assert narrs == [after_blind]
    sent_narr = "".join(getattr(c, "content", "") for c in sent if getattr(c, "type", None) == "narration")
    assert sent_narr == after_blind


def test_kp_turn_loop_keeps_sanity_guard(db_factory, monkeypatch):
    """检定成功续写（sanity_guard）走 loop 时，叙事后补跑 planner → 确定性补发 SAN 仍生效。"""
    from app.ai.turn_planner import SanityPolicy

    llm = _FakeToolLLM([[_text("手电照亮了那具扭曲的尸体。")]])
    _kp_turn_runtime(monkeypatch, db_factory, llm, True)

    async def _fake_planner(_llm, _messages):
        return TurnPlan(sanity=SanityPolicy(
            trigger=True, source="扭曲的尸体", success_loss="0", failure_loss="1d6"))
    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", _fake_planner)

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    hero.system_data = {"sanity": {"current": 60, "max": 99}}
    db.commit()

    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "侦查：成功。请续写", sanity_guard=True,
    ))

    evs = session_service.get_session_events(db_factory(), session_id)
    assert any(e.event_type == "system" and (e.metadata_ or {}).get("kind") == "san_check" for e in evs)


def test_split_global_tool_is_deferred_to_coordinator(db_factory):
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    result = ["", "", [], [], []]
    intents = []
    from app.services.execution_scope import ExecutionScope

    execute = chat_service._build_kp_tool_executor(
        db, session_id, session, module, hero, [], None, result,
        scope=ExecutionScope(
            group_id="书房", scene_id="scene_a", actor_ids=(hero.id,),
            is_primary_group=True, split_mode=True,
        ),
        coordinator_intents=intents,
    )
    out = asyncio.run(execute(ToolCall(
        id="1", name="scene_change", arguments={"scene_id": "scene_b"},
    )))
    assert out.suspend is True
    assert intents and intents[0].kind == "scene_change"
    assert session.current_scene_id == "scene_a"


def test_split_narrations_tool_loop_runs_each_group(db_factory, monkeypatch):
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    groups = [
        {"label": "书房", "scene_id": "scene_a", "members": ["伊芙琳"]},
        {"label": "地下室", "scene_id": "scene_b", "members": ["伊芙琳"]},
    ]
    seen = []

    async def fake_loop(llm, messages, result, execute, **kw):
        seen.append(kw.get("group_label"))
        result[0] = f"{kw.get('group_label')}叙事。"
        if False:
            yield ""

    async def fake_validate(*a, **k):
        return None

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", fake_loop)
    monkeypatch.setattr(chat_service, "_validate_and_patch_narration", fake_validate)

    asyncio.run(chat_service._run_split_narrations_tool_loop(
        db, session_id, session, module, hero, [], [], object(), True,
        [], groups,
    ))
    assert seen == ["书房", "地下室"]


def test_kp_turn_split_mode_uses_tool_loop(db_factory, monkeypatch):
    """分头模式与主路径一致：逐组走工具循环（旧的合并文本路径已删除）。"""
    llm = _FakeToolLLM([[_text("不该被用到。")]])
    _kp_turn_runtime(monkeypatch, db_factory, llm, True)
    groups = [
        {"label": "书房", "scene_id": "scene_a", "members": ["伊芙琳"]},
        {"label": "地下室", "scene_id": "scene_b", "members": ["队友"]},
    ]
    monkeypatch.setattr(chat_service, "_location_groups", lambda *a, **k: groups)
    called = {}

    async def _fake_loop(*a, **k):
        called["tool_loop"] = True

    monkeypatch.setattr(chat_service, "_run_split_narrations_tool_loop", _fake_loop)

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    asyncio.run(chat_service._run_kp_turn(
        db, session_id, session, module, hero, [], "续写", split_aware=True,
    ))

    assert called.get("tool_loop") is True
    assert llm.calls == []

# ── DeepSeek 思考模式：本轮历史里的 assistant 消息折成 user ─────────────────────

from app.services.kp_tool_loop import TURN_FACTS_LABEL, fold_turn_history_for_tools  # noqa: E402


def test_fold_turn_history_moves_trailing_dice_into_user():
    """重新生成 / 投骰后续写：最后一条玩家消息之后的骰子结果不能以 assistant 身份留着。"""
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "旧叙述"},
        {"role": "user", "content": "[哈桑 行动] 辨认刻痕"},
        {"role": "assistant", "content": "哈桑｜考古学 检定：失败"},
        {"role": "assistant", "content": "阿尔文｜侦查 检定：成功"},
        {"role": "system", "content": "[当前局面·供 KP 参考]"},
    ]
    fold_turn_history_for_tools(msgs)
    assert [m["role"] for m in msgs] == ["system", "assistant", "user", "user", "system"]
    assert msgs[3]["content"] == f"{TURN_FACTS_LABEL}\n哈桑｜考古学 检定：失败\n阿尔文｜侦查 检定：成功"
    assert msgs[1]["content"] == "旧叙述"   # 上一轮以前的历史不动


def test_fold_turn_history_without_user_message():
    msgs = [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "开场旁白"}]
    fold_turn_history_for_tools(msgs)
    assert msgs[1] == {"role": "user", "content": f"{TURN_FACTS_LABEL}\n开场旁白"}


def test_fold_turn_history_keeps_loop_generated_assistant():
    """工具循环自己产生的 assistant（带 tool_calls / reasoning_content）原样保留。"""
    tool_msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}], "reasoning_content": "想"}
    msgs = [{"role": "user", "content": "我推门"}, tool_msg, {"role": "tool", "tool_call_id": "1", "content": "ok"}]
    before = [dict(m) for m in msgs]
    fold_turn_history_for_tools(msgs)
    assert msgs == before


@pytest.mark.parametrize("hang", [True, False])
def test_本轮已挂待投检定时后置守卫不再搬场景补卡(db_factory, monkeypatch, hang):
    """KP 已挂出结果未定的检定：计划门控的场景切换/SAN 与进场检定都留给投骰之后。"""
    from app.ai.turn_planner import TurnPlan

    steps = [_call("dice_check", {"skill": "侦查", "reason": "看清书桌"})] if hang else []
    llm = _FakeToolLLM([[_text("你俯身看向书桌。"), *steps], [_text("……")]])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(True))
    called = []

    def recorder(name):
        async def guard(*a, **k):
            called.append(name)
            if False:
                yield None
        return guard

    for name in ("_ensure_planned_scene", "_ensure_scene_entry_checks", "_ensure_planned_sanity"):
        from app.services import turn_orchestrator
        monkeypatch.setattr(turn_orchestrator, name, recorder(name))

    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我搜查书桌", actor_id=hero.id, actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)
    # 对照组不要求检定（要求检定时系统会按计划补挂，同样进入挂起）
    plan = TurnPlan(requires_check=True, check={"skill": "侦查"}) if hang else TurnPlan()
    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events, plan=plan))

    if hang:
        assert called == []
    else:
        assert called == ["_ensure_planned_scene", "_ensure_scene_entry_checks", "_ensure_planned_sanity"]


@pytest.mark.parametrize("risky", [True, False])
def test_do_not_reveal_回合展示的是终检后的版本(db_factory, monkeypatch, risky):
    """高风险回合缓冲到终检之后：玩家看到的与存档一致；普通回合保持流式（展示原文）。"""
    from app.ai import turn_validator
    from app.ai.turn_planner import TurnPlan
    from app.services.room_hub import room_hub

    llm = _FakeToolLLM([[_text("地窖里躺着老爷的尸体。")]])
    _patch_runtime(monkeypatch, db_factory, llm)
    monkeypatch.setattr(profile_store, "load_active_profile", lambda: _Profile(True))
    shown = []
    monkeypatch.setattr(room_hub, "broadcast", lambda room, chunk, **k: shown.append(chunk))

    async def fake_validate(llm_, plan, narration, report=None, **kw):
        if report is not None:
            report["status"] = "rewritten"
        return turn_validator.TurnValidation(
            violated=True, reason="泄露", corrected_narration="地窖里一片漆黑。",
        )

    monkeypatch.setattr(turn_validator, "validate_turn_narration", fake_validate)
    db = db_factory()
    session_id, session, module, hero = _seed(db)
    session_service.add_event(db, session_id, "action", "我下地窖", actor_id=hero.id, actor_name="伊芙琳")
    events = session_service.get_session_events(db, session_id)
    plan = TurnPlan(safety={"do_not_reveal": ["老爷已死"] if risky else []})
    asyncio.run(chat_service._run_generation(db, session_id, session, module, hero, events, plan=plan))

    shown_text = "".join(c.content or "" for c in shown if c.type == "narration")
    saved = [e.content for e in session_service.get_session_events(db_factory(), session_id)
             if e.event_type == "narration"]
    assert saved == ["地窖里一片漆黑。"]
    if risky:
        assert "尸体" not in shown_text and "漆黑" in shown_text
    else:
        assert "尸体" in shown_text   # 普通回合流式展示，终检只修订存档（既有限制）
