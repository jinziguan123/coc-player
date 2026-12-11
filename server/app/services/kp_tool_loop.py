"""KP 工具协议、原生 agent loop 与旧文本指令兼容运行时。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable

from sqlalchemy.orm import Session, sessionmaker

from app import agent_settings
from app.ai import call_budget, profile_store, turn_planner, usage_tracker
from app.ai import tools as kp_tools
from app.ai.agents.kp_agent import _CHECK_TURN_TEMPERATURE
from app.ai.prompts.kp_system import (
    KP_DICE_CONTINUATION_PROMPT,
    KP_GENERIC_ROLL_CONTINUATION_PROMPT,
    KP_MODULE_CONTINUATION_PROMPT,
    KP_RECALL_CONTINUATION_PROMPT,
    KP_RULE_CONTINUATION_PROMPT,
)
from app.ai.provider import THINKING_BLOCKS_KEY, ToolCall
from app.models.character import Character
from app.models.module import Module
from app.models.session import GameSession
from app.rules.kp_tools import KpToolContext, KpToolResult
from app.services import (
    agent_trace,
    beat_runtime,
    chat_event_writer,
    command_protocol,
    entity_state,
    dice_runtime,
    event_recall,
    illustration_service,
    kp_actions,
    module_flow,
    module_rag_service,
    narration_protocol,
    session_service,
    npc_identity,
    npc_runtime,
    plot_progress,
    rulebook_service,
    team_turn_service,
    turn_context,
    turn_effects,
)
from app.services.event_protocol import make_chunk as _make_chunk
from app.services.execution_scope import COORDINATED_TOOLS, CoordinatorIntent

from app.services.turn_pipeline import NarrationResult

logger = logging.getLogger(__name__)


def _npc_guard(db, session_id, game_session, module, llm, player_char):
    if llm is None:
        return None
    return npc_runtime.NpcDialogueGuard(
        npc_runtime.NpcRuntime(db, session_id, game_session, module, llm, player_char)
    )


DICE_CHECK_RE = command_protocol.DICE_CHECK_RE
ROLL_DICE_RE = command_protocol.ROLL_DICE_RE
OPPOSED_CHECK_RE = command_protocol.OPPOSED_CHECK_RE
SAN_CHECK_RE = command_protocol.SAN_CHECK_RE
HP_CHANGE_RE = command_protocol.HP_CHANGE_RE
NPC_ACT_RE = command_protocol.NPC_ACT_RE
SCENE_CHANGE_RE = command_protocol.SCENE_CHANGE_RE
TRAVEL_SUGGEST_RE = command_protocol.TRAVEL_SUGGEST_RE
BLOCK_PATH_RE = command_protocol.BLOCK_PATH_RE
UNBLOCK_PATH_RE = command_protocol.UNBLOCK_PATH_RE
RULE_LOOKUP_RE = command_protocol.RULE_LOOKUP_RE
MODULE_LOOKUP_RE = command_protocol.MODULE_LOOKUP_RE
RECALL_HISTORY_RE = command_protocol.RECALL_HISTORY_RE
SET_FLAG_RE = command_protocol.SET_FLAG_RE
CLEAR_FLAG_RE = command_protocol.CLEAR_FLAG_RE
SET_MOOD_RE = command_protocol.SET_MOOD_RE
HANDOUT_RE = command_protocol.HANDOUT_RE
MARK_SEEN_RE = command_protocol.MARK_SEEN_RE
GROUP_RE = command_protocol.GROUP_RE
MAX_RULE_LOOKUPS = command_protocol.MAX_RULE_LOOKUPS
MAX_DICE_CONTINUATIONS = command_protocol.MAX_DICE_CONTINUATIONS
_parse_tag_kv = command_protocol.parse_tag_kv
_filter_narration_stream = narration_protocol.filter_narration_stream
_is_party_speaker = narration_protocol._is_party_speaker
_record_chunk_event = chat_event_writer.record_chunk_event
_resolve_opposed = dice_runtime._resolve_opposed
_record_rag = turn_context._record_rag
_record_npc_say_memory = turn_context._record_npc_say_memory
_scene_name = turn_context._scene_name
_matcher_npcs = team_turn_service._matcher_npcs
_stream_narration_filtered = team_turn_service._stream_narration_filtered
_attach_npc_portrait = illustration_service._attach_npc_portrait
_attach_npc_portraits = illustration_service._attach_npc_portraits
_exec_npc_act = kp_actions._exec_npc_act
_exec_start_chase = kp_actions._exec_start_chase
_exec_start_combat = kp_actions._exec_start_combat
_exec_say = kp_actions._exec_say
_exec_san_check = turn_effects._exec_san_check
_exec_hp_change = turn_effects._exec_hp_change
_exec_dice_check = turn_effects._exec_dice_check
_exec_roll_dice = turn_effects._exec_roll_dice
_exec_clarify_intent = turn_effects._exec_clarify_intent
_exec_scene_change = turn_effects._exec_scene_change
_exec_flag = turn_effects._exec_flag
_exec_handout = turn_effects._exec_handout
_exec_mark_seen = turn_effects._exec_mark_seen
_travel_suggest_event = turn_effects.travel_suggest_event
_set_path_block = turn_effects.set_path_block


#: 这些展示卡要等本轮所有叙事都播完才露面。
#:
#: 「要不要去【某地】」是给玩家的**行动提示**，不是叙事的一部分。工具调用发生在流式过程中，
#: 模型常写到段落中间就把它调了（提示词写明「放在回复末尾」也不听），于是卡片插进旁白里，
#: 把一段话截成两半、NPC 的台词被挤到卡片后面（实测截图即此形态）。
#: 扣到末尾统一放：屏幕顺序与落库顺序都干净，也不必指望模型守规矩。
_DEFERRED_CARD_KINDS = frozenset({"travel_suggest"})


def _is_deferred_card(chunk) -> bool:
    return ((getattr(chunk, "metadata", None) or {}).get("kind")) in _DEFERRED_CARD_KINDS


def _can_offload_readonly_query(db: Session) -> bool:
    """判断当前 DB 会话是否适合在线程池用独立只读连接并行跑向量/精排检索。

    内存 SQLite（:memory:）或当前会话尚有未提交脏写入时，留在主线程共享连接执行，
    避免跨线程看不到事务内写入或触发内存库隔离。
    """
    try:
        bind = db.get_bind()
        url = getattr(bind, "url", None)
        database = getattr(url, "database", None) if url is not None else None
        if not database or database == ":memory:":
            return False
        if db.new or db.dirty or db.deleted:
            return False
        return True
    except Exception:
        return False


async def _run_readonly_db(db: Session, fn: Callable[[Session], object]):
    """在独立只读会话中将同步重活（向量检索 / ONNX 精排）卸载到工作线程，不卡事件循环。"""
    if not _can_offload_readonly_query(db):
        return fn(db)
    factory = sessionmaker(bind=db.get_bind())

    def _work():
        with factory() as rdb:
            return fn(rdb)

    return await asyncio.to_thread(_work)


def _rule_lookup_passages(
    db: Session, query: str, rule_system: str, game_session: GameSession | None = None,
) -> str:
    """检索规则书原文并拼成回灌片段；检索不到给降级文案（fail-open）。"""
    hits = rulebook_service.retrieve(db, query, rule_system, k=3)
    _record_rag(db, game_session, kind="rule", mode="active", query=query, hits=hits)
    if hits:
        return "\n\n".join(f"[第 {h['page']} 页] {h['text']}" for h in hits)
    return "（未在规则书中找到直接匹配的内容，请依据《裁定手册》与你的经验处理。）"


async def _rule_lookup_passages_async(
    db: Session, query: str, rule_system: str, game_session: GameSession | None = None,
) -> str:
    hits = await _run_readonly_db(db, lambda rdb: rulebook_service.retrieve(rdb, query, rule_system, k=3))
    _record_rag(db, game_session, kind="rule", mode="active", query=query, hits=hits)
    if hits:
        return "\n\n".join(f"[第 {h['page']} 页] {h['text']}" for h in hits)
    return "（未在规则书中找到直接匹配的内容，请依据《裁定手册》与你的经验处理。）"


def _recall_history_passages(
    db: Session, session_id: str, game_session: GameSession, query: str,
) -> str:
    """按语义把本局早前的事件原文找回来（fail-open：查不到给降级文案）。

    只在滚动摘要游标**之前**的事件里找：游标之后的事件本来就在上下文里逐字躺着，
    再检索一遍纯属浪费，还会把 KP 的注意力从眼前拉走。
    """
    cursor = (game_session.world_state or {}).get("story_summary_seq") or 0
    hits = event_recall.recall(
        db, session_id, query, k=3,
        scene_id=game_session.current_scene_id,
        before_seq=cursor or None,
    )
    return event_recall.format_recall(hits)


async def _recall_history_passages_async(
    db: Session, session_id: str, game_session: GameSession, query: str,
) -> str:
    cursor = (game_session.world_state or {}).get("story_summary_seq") or 0
    scene_id = game_session.current_scene_id
    hits = await _run_readonly_db(
        db,
        lambda rdb: event_recall.recall(
            rdb, session_id, query, k=3, scene_id=scene_id, before_seq=cursor or None,
        ),
    )
    return event_recall.format_recall(hits)


def _module_lookup_passages(
    db: Session, module: Module, game_session: GameSession, query: str,
) -> str:
    """检索模组原文并拼成回灌片段；检索不到/失败给降级文案（fail-open）。"""
    try:
        # KP 主动查阅：需要原文确切细节，开启了精排就用（多等几秒换更准的段落）
        hits = module_rag_service.retrieve(
            db, module.id, query, k=3, scene_id=game_session.current_scene_id, rerank=True,
        )
    except Exception:  # noqa: BLE001 — 检索失败降级为无命中
        logger.exception("模组原文检索失败（已降级）：module=%s", module.id)
        hits = []
    _record_rag(db, game_session, kind="module", mode="active", query=query, hits=hits)
    if hits:
        return "\n\n".join(
            f"[片段 {i}] {h['text']}" for i, h in enumerate(hits, start=1)
        )
    return "（未在模组原文中找到直接匹配的内容，请依据结构化模组资料与你的经验续写。）"


async def _module_lookup_passages_async(
    db: Session, module: Module, game_session: GameSession, query: str,
) -> str:
    scene_id = game_session.current_scene_id
    module_id = module.id
    try:
        hits = await _run_readonly_db(
            db,
            lambda rdb: module_rag_service.retrieve(
                rdb, module_id, query, k=3, scene_id=scene_id, rerank=True,
            ),
        )
    except Exception:  # noqa: BLE001 — 检索失败降级为无命中
        logger.exception("模组原文检索失败（已降级）：module=%s", module.id)
        hits = []
    _record_rag(db, game_session, kind="module", mode="active", query=query, hits=hits)
    if hits:
        return "\n\n".join(
            f"[片段 {i}] {h['text']}" for i, h in enumerate(hits, start=1)
        )
    return "（未在模组原文中找到直接匹配的内容，请依据结构化模组资料与你的经验续写。）"


# ── KP agent loop（tool use 新路径，use_tool_calls 开关控制）──────────────────

# 单轮 loop 的步数上限：超限由系统直接输出暂停说明，不再追加生成。只作防失控的保险丝
# （模型反复调 say/set_flag/npc_act 等无配额工具时兜住），正常回合远碰不到——掷骰续写链、
# 查阅后续写都在这条循环里自然收束，不另设专用深度上限。
MAX_TOOL_LOOP_STEPS = agent_settings.KP_TOOL_LOOP_STEPS_DEFAULT


def tool_loop_max_steps() -> int:
    """生效的工具循环步数上限：设置页显式改过就用它，否则用本模块常量（测试可 monkeypatch）。"""
    return agent_settings.current().overrides.get("kp_tool_loop_max_steps", MAX_TOOL_LOOP_STEPS)


def _tool_loop_active(llm) -> bool:
    """是否用**原生**工具调用：配置开关（use_tool_calls，默认开）且 Provider 支持工具。

    不满足（含无激活档/读取异常）时并不退回别的编排，而是由 ``loop_llm`` 包一层文本指令适配层，
    同样走工具循环。
    """
    try:
        profile = profile_store.load_active_profile()
    except Exception:
        return False
    if not profile or not getattr(profile, "use_tool_calls", True):
        return False
    try:
        return bool(llm.supports_tools())
    except Exception:
        return False


def _merge_step_result(result: list, step: list) -> None:
    """把一步生成的产物合并进整轮聚合 result（对话/分组偏移按已累计旁白长度平移）。"""
    base = len(result[0])
    result[0] += step[0]
    result[1] += step[1]
    if len(result) > 2 and len(step) > 2:
        result[2].extend(step[2])
    if len(result) > 3 and len(step) > 3:
        result[3].extend((off + base, spk, txt) for off, spk, txt in step[3])
    if len(result) > 4 and len(step) > 4:
        result[4].extend((off + base, label) for off, label in step[4])


# 裸值容错的单参数指令（[SET_FLAG hint_x] 这类漏写键名的旧习惯）→ 对应参数键
_SOLO_ARG_KEY = {
    "roll_dice": "notation",
    "beat": "id", "set_flag": "flag", "clear_flag": "flag", "handout": "id",
    "scene_change": "scene_id", "travel_suggest": "scene_id",
    "block_path": "scene_id", "unblock_path": "scene_id",
    "rule_lookup": "query", "module_lookup": "query", "recall_history": "query",
    "set_mood": "mood",
    "clarify_intent": "question",
}

_TEXT_TAG_RE = re.compile(r"\[([A-Z_]{3,})(?:[:：\s]([^\]]*))?\]")


def _tool_call_from_text(step_text: str) -> ToolCall | None:
    """loop 兜底：模型没走工具、而是把指令写成了文本（手写 prompt 的旧习惯）——
    把第一条终止型指令解析成等价的合成 ToolCall，交给同一执行器处理。

    只认注册表里的终止型指令（GROUP/SAY 是文本标注不算动作）。
    参数解析与旧正则同款宽容：键值对优先，单参数指令允许裸值。
    """
    calls = _tool_calls_from_text(step_text, limit=1)
    return calls[0] if calls else None


def _tool_calls_from_text(step_text: str, limit: int | None = None) -> list[ToolCall]:
    """把文本里的终止型指令按出现顺序全部解析成合成 ToolCall（文本指令适配层用）。"""
    calls: list[ToolCall] = []
    text = (step_text or "").replace("【", "[").replace("】", "]")
    for m in _TEXT_TAG_RE.finditer(text):
        tag, inner = m.group(1), (m.group(2) or "").strip()
        # SAY/GROUP 是文本标注、不是动作：内联 [SAY] 由台词过滤器直接抽成气泡，
        # 这里绝不能再合成一个 say() 工具调用，否则同一句台词会重复出气泡。
        if tag in ("SAY", "GROUP"):
            continue
        name = kp_tools.TAG_TO_TOOL.get(tag)
        if name is None:
            continue
        kv = _parse_tag_kv(inner)
        if not kv and inner:
            solo = _SOLO_ARG_KEY.get(name)
            if solo:
                kv = {solo: inner}
        calls.append(ToolCall(id=f"text_{uuid.uuid4().hex[:8]}", name=name, arguments=kv))
        if limit is not None and len(calls) >= limit:
            break
        spec = kp_tools.TOOLS_BY_NAME.get(name)
        if spec is not None and spec.kind == "lookup":
            # 查阅是终止性指令（文本指令的既有约定）：其后写的指令在查阅结果回来之前不作数，
            # 模型读完原文会在续写里重新决定要不要检定。
            break
    return calls


def loop_llm(llm):
    """工具循环要用的 Provider：原生支持工具调用（且未关闭）就用原生；否则包一层文本指令适配层
    （见 ``app.ai.text_tool_adapter``）——编排层只有工具循环这一条路径。"""
    if llm is None or _tool_loop_active(llm):
        return llm
    from app.ai.text_tool_adapter import TextToolAdapter
    return TextToolAdapter(llm, _tool_calls_from_text)


def tool_mode_messages(llm, extra) -> list[dict]:
    """原生工具调用才追加「工具调用模式」提示；文本适配层下模型照旧写方括号指令。"""
    if getattr(llm, "text_commands", False):
        return []
    return [kp_tools.tool_mode_message(extra)]


def hard_requires_check(plan) -> bool:
    """本轮是不是硬约束检定轮（降温 + 漏发兜底补挂）。"""
    return bool(
        plan is not None and plan.requires_check
        and getattr(plan.check, "authority", "mandated") == "mandated"
    )


def _kp_declined_named_check(plan, narration: str) -> bool:
    """玩家点名申请的检定，KP 明说「这无需检定」→ 尊重 KP 的裁定权，不补挂。

    只对玩家点名申请（``player_check_request``）生效：模组机制、线索门控、自定义骰没有
    免检的余地。与旧指令管线 ``planned_effects.requested_check_fallback_command`` 同一口径。"""
    if plan is None or not (plan.player_check_request or "").strip():
        return False
    if plan.check.notation.strip():
        return False
    return any(phrase in (narration or "") for phrase in turn_planner.NO_CHECK_PHRASES)


def _attach_condition_plan(tc: ToolCall, plan) -> None:
    """主 KP 发检定/掷骰时没带条件方案 → 从本轮意图帧透传，确保投骰落地后能回灌续写。"""
    if tc.name not in ("dice_check", "roll_dice") or plan is None:
        return
    condition = (getattr(plan.check, "condition_plan", "") or "").strip()
    if not condition:
        return
    args = tc.arguments if isinstance(tc.arguments, dict) else {}
    if not str(args.get("condition_plan") or "").strip():
        args["condition_plan"] = condition
        tc.arguments = args


def _plan_check_call(plan: turn_planner.TurnPlan) -> ToolCall:
    """裁定轮兜底：按计划的 check 字段拼出确定性补掷调用
    （与 turn_planner._check_directive 同一语义，等价 KPAgent 的补指令兜底）。"""
    check = plan.check
    notation = (check.notation or "").strip()
    if notation:
        args: dict = {
            "notation": notation,
            "reason": (check.reason or "").strip() or "按约定掷骰",
        }
        if check.visibility and check.visibility != "open":
            args["visibility"] = check.visibility
        if (check.condition_plan or "").strip():
            args["condition_plan"] = check.condition_plan.strip()
        return ToolCall(id=f"fallback_{uuid.uuid4().hex[:8]}", name="roll_dice", arguments=args)
    args = {"skill": check.skill or "侦查"}
    if check.difficulty:
        args["difficulty"] = check.difficulty
    if check.visibility and check.visibility != "open":
        args["visibility"] = check.visibility
    if check.chars:
        args["chars"] = check.chars
    if check.reason:
        args["reason"] = check.reason
    if (check.condition_plan or "").strip():
        args["condition_plan"] = check.condition_plan.strip()
    return ToolCall(id=f"fallback_{uuid.uuid4().hex[:8]}", name="dice_check", arguments=args)


# 工具名 → 这一步之后玩家该看到的等待说明。措辞按玩家视角写，不出现工具名/字段名。
_STEP_NOTES: dict[str, str] = {
    "dice_check": "守秘人正在结算这次检定…",
    "roll_dice": "守秘人正在掷骰…",
    "opposed_check": "守秘人正在结算这次对抗…",
    "san_check": "守秘人正在结算理智…",
    "hp_change": "守秘人正在结算伤势…",
    "start_combat": "战斗即将开始…",
    "start_chase": "追逐即将开始…",
    "scene_change": "守秘人正在带你们前往新的地方…",
    "travel_suggest": "守秘人正在指一条路…",
    "block_path": "守秘人正在确认这条路通不通…",
    "unblock_path": "守秘人正在确认这条路通不通…",
    "handout": "守秘人正在准备要给你们的东西…",
    "rule_lookup": "守秘人正在翻阅规则书…",
    "module_lookup": "守秘人正在翻阅剧本…",
    "recall_history": "守秘人正在回想早前的事…",
    "set_flag": "守秘人正在推进剧情…",
    "clarify_intent": "守秘人想先确认一下你的意思…",
    "clear_flag": "守秘人正在推进剧情…",
    # say / npc_act 不单列：它们之后紧接着往往就是正文，用通用措辞即可。
}
_STEP_NOTE_DEFAULT = "守秘人正在继续…"


def _step_note(tool_calls: list[ToolCall]) -> str:
    """本步执行了哪些工具 → 一句给玩家看的等待说明。

    多个工具时取第一个有专门措辞的；都没有则用通用兜底。
    """
    for tc in tool_calls:
        note = _STEP_NOTES.get(tc.name)
        if note:
            return note
    return _STEP_NOTE_DEFAULT


def _named_npc_names(module, game_session) -> set[str]:
    """有名 NPC 的名字/内部 id：这些人的台词必须交给 NpcRuntime，不允许 KP 用 say 代言。"""
    names: set[str] = set()
    for npc in (module.npcs or []):
        for key in ("id", "name"):
            value = str(npc.get(key) or "").strip()
            if value:
                names.add(value)
    improvised = (game_session.world_state or {}).get("improvised_npcs") or {}
    for name, entry in improvised.items():
        if isinstance(entry, dict) and (entry.get("card") or {}).get("id"):
            names.add(str(name).strip())
    return names


def _build_kp_tool_executor(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    player_char: Character, teammates: list[Character] | None, llm,
    result: list,
    pre_gen_seq: int | None = None,
    ruleset=None,
    dice_scope: list[Character] | None = None,
    scope=None,
    coordinator_intents: list | None = None,
):
    """构建 loop 路径的工具执行器：把注册表工具名分发到上面的共用执行函数（不复制逻辑）。

    闭包内维护每轮查阅配额（rule_lookup 与 module_lookup 合计 MAX_RULE_LOOKUPS 次，
    超限返回拒绝文本——与旧路径 lookup_depth 语义一致）。未知工具名回「无此工具」结果、
    任何执行异常 fail-open 返回错误说明，绝不断流。

    ``pre_gen_seq``（本轮生成前基线序号）给定时透传给理智检定：KP 没写 chars 就退回
    「本轮真正行动过的人」而非在场全体，与文本指令时代的口径一致。

    ``ruleset``（本局生效规则）给定时，其中启用的组件声明的 KP 工具（``ruleset.kp_tools``，
    见 app.rules.kp_tools）也可调用。内置工具名优先——插件加载时已拒绝重名，这里不会撞上。
    """
    lookup_used = 0
    plugin_tools = {
        t.name: t for t in (getattr(ruleset, "kp_tools", None) or ())
        if t.name not in kp_tools.TOOLS_BY_NAME
    }

    def _current_prose() -> str:
        """本轮截至当前已流出的旁白与台词（尚未落库，供防剧透守卫识别刚揭示过的内容）。"""
        parts = [str(result[0] or "")] if result else []
        if len(result) > 2 and result[2]:
            parts.extend(str(t) for _who, t in result[2] if t)
        return "\n".join(p for p in parts if p)

    # 每个工具一个 handler(name, kv)；分发表取代旧的长 if/elif 链。ToolSpec（tools.py）仍是
    # 参数 schema 的单一事实源；此处是「工具名 → 执行」的单一事实源（独立放置以避免与
    # tools.py 循环依赖，handler 需闭包访问 db/session/module 等运行期上下文）。
    async def _h_dice_check(name, kv):
        if not kv.get("skill"):
            return kp_tools.ToolOutcome("参数缺失：skill 为必填。请带上技能名重试，或直接继续叙述。")
        norm_notation = dice_runtime.normalize_dice_notation(kv.get("skill", ""))
        if norm_notation:
            return kp_tools.ToolOutcome(
                f"「{kv['skill']}」是自定义骰式，不是技能或属性名。"
                f"请改用 roll_dice(notation={norm_notation!r}, reason=...) 发起自定义掷骰，不要用 dice_check。"
            )
        chunks, descs, pending, _succeeded = await _exec_dice_check(
            db, session_id, game_session, module, kv, player_char, teammates,
            scope=dice_scope, extra_prose=_current_prose(),
        )
        if pending:
            return kp_tools.ToolOutcome(
                "已向该玩家发出检定请求，等待其亲自掷骰。本轮叙述就此收束，绝不预测结果。",
                chunks=chunks, suspend=True,
            )
        return kp_tools.ToolOutcome(
            KP_DICE_CONTINUATION_PROMPT.format(dice_results="\n".join(descs)), chunks=chunks,
        )

    async def _h_roll_dice(name, kv):
        if not kv.get("notation"):
            return kp_tools.ToolOutcome("参数缺失：notation 为必填（如 1d2、1d6）。请修正后重试。")
        chunks, descs, pending, err = await _exec_roll_dice(
            db, session_id, game_session, module, kv, player_char, teammates,
            extra_prose=_current_prose(),
        )
        if err:
            return kp_tools.ToolOutcome(err)
        if pending:
            return kp_tools.ToolOutcome(
                "已向该玩家发出掷骰请求，等待其亲自掷骰。本轮叙述就此收束，不要复述前文环境，也不要预测点数。",
                chunks=chunks, suspend=True,
            )
        return kp_tools.ToolOutcome(
            KP_GENERIC_ROLL_CONTINUATION_PROMPT.format(dice_results="\n".join(descs)), chunks=chunks,
        )

    async def _h_opposed_check(name, kv):
        descs: list[str] = []
        chunks = [
            c async for c in _resolve_opposed(
                db, session_id, kv, module, player_char, teammates, descs,
            )
        ]
        if not descs:
            return kp_tools.ToolOutcome("参数缺失：skill（或 a_skill/b_skill）为必填。", chunks=chunks)
        return kp_tools.ToolOutcome(
            KP_DICE_CONTINUATION_PROMPT.format(dice_results="\n".join(descs)), chunks=chunks,
        )

    async def _h_san_check(name, kv):
        chunks, descs, pending = await _exec_san_check(
            db, session_id, game_session, kv, player_char, teammates,
            scope=dice_scope, pre_gen_seq=pre_gen_seq, extra_prose=_current_prose(),
        )
        if pending:
            return kp_tools.ToolOutcome(
                "已向真人目睹者发出理智检定请求，等待其亲自掷骰。本轮叙述就此收束。",
                chunks=chunks,
                suspend=True,
            )
        if not descs:
            return kp_tools.ToolOutcome(
                "本次理智检定无需结算（目睹者均已对该恐怖源检定过）。", chunks=chunks,
            )
        return kp_tools.ToolOutcome(
            KP_DICE_CONTINUATION_PROMPT.format(dice_results="\n".join(descs)), chunks=chunks,
        )

    async def _h_lookup(name, kv):
        nonlocal lookup_used
        if lookup_used >= MAX_RULE_LOOKUPS:
            return kp_tools.ToolOutcome(
                "本轮查阅配额已用完，本次未取得新资料。不要重复此查询。"
                "只能依据已取得的资料处理；仍缺少必要事实时说明尚不能确定，不得编造内容或声称查阅成功。"
            )
        query = kv.get("query", "").strip()
        if not query:
            return kp_tools.ToolOutcome("参数缺失：query 为必填。")
        # 同步预占配额后再 await：并发只读查阅不会绕过每轮硬配额。
        lookup_used += 1
        if name == "rule_lookup":
            passages = await _rule_lookup_passages_async(db, query, module.rule_system, game_session)
            return kp_tools.ToolOutcome(
                KP_RULE_CONTINUATION_PROMPT.format(query=query, passages=passages),
                chunks=[_make_chunk("system", "守秘人翻阅规则书……")],
            )
        if name == "recall_history":
            passages = await _recall_history_passages_async(db, session_id, game_session, query)
            return kp_tools.ToolOutcome(
                KP_RECALL_CONTINUATION_PROMPT.format(query=query, passages=passages),
                chunks=[_make_chunk("system", "守秘人回想早前的事……")],
            )
        passages = await _module_lookup_passages_async(db, module, game_session, query)
        return kp_tools.ToolOutcome(
            KP_MODULE_CONTINUATION_PROMPT.format(query=query, passages=passages),
            chunks=[_make_chunk("system", "守秘人翻阅模组手稿……")],
        )

    async def _h_say(name, kv):
        who = kv.get("who", "").strip()
        text = kv.get("text", "").strip().strip("“”\"「」『』")
        if not who or not text:
            return kp_tools.ToolOutcome("参数缺失：who 与 text 均为必填。")
        # 守卫：绝不用 say() 替玩家/队友说话或行动（他们的台词由本人给出）。
        party = {player_char.name} | {t.name for t in (teammates or [])}
        if _is_party_speaker(who, party):
            return kp_tools.ToolOutcome(
                f"拒绝：{who} 是玩家或队友角色，你不能替他们说话或行动。"
                "玩家与队友的言行只能由他们本人给出；你只叙述 NPC 与环境，把选择权留给他们。"
            )
        # 有名 NPC 走 NpcRuntime：KP 的上下文里有 truth/线索/导演计划，直接代言
        # 很容易把这些只有 KP 知道的东西混进 NPC 嘴里。llm=None 的确定性测试环境
        # 保留旧 say 出口，生产调用一律拒绝并引导改用 npc_act。
        if llm is not None and who in _named_npc_names(module, game_session):
            return kp_tools.ToolOutcome(
                f"拒绝：{who} 是有名 NPC，不能用 say() 替其代言。请改用 "
                f"npc_act(npc_id=<{who} 的 id>, trigger=...)，由 NPC 人格代理"
                "基于自己的记忆与知识边界生成台词。"
            )
        chunks = _exec_say(
            result, module, who, text,
            masker=npc_identity.build_masker(db, session_id, module),
        )
        return kp_tools.ToolOutcome(
            "台词已作为气泡展示给玩家。若无需补充新的环境变化或关键动作，"
            "可直接简短收尾（1-2 句）或就此停笔把回合交给玩家；严禁复述台词或重复前文已写过的环境细节。",
            chunks=chunks,
        )

    async def _h_start_combat(name, kv):
        chunks = await _exec_start_combat(
            db, session_id, game_session, module, player_char, teammates, llm,
            kv.get("enemies", ""), kv.get("trigger", ""),
        )
        return kp_tools.ToolOutcome(
            "已切入结构化战斗轮，交由系统按先攻推进；本轮就此收束，战斗结束后系统会回灌结果摘要。",
            chunks=chunks, suspend=True,
        )

    async def _h_start_chase(name, kv):
        chunks = _exec_start_chase(
            db, session_id, module, player_char, kv.get("pursuer", ""), kv.get("trigger", ""),
        )
        return kp_tools.ToolOutcome(
            "已切入追逐（抽象距离轨），交由系统逐轮推进；本轮就此收束，追逐结束后系统会回灌结果。",
            chunks=chunks, suspend=True,
        )

    async def _h_npc_act(name, kv):
        npc_id = kv.get("npc_id", "").strip()
        trigger = kv.get("trigger", "").strip()
        if not npc_id or not trigger:
            return kp_tools.ToolOutcome("参数缺失：npc_id 与 trigger 均为必填。")
        chunks, response = await _exec_npc_act(
            db, session_id, game_session, module, llm, player_char, npc_id, trigger,
            target=kv.get("target", ""), verb=kv.get("verb", ""),
        )
        return kp_tools.ToolOutcome(
            f"该 NPC 已行动/开口（台词已直接展示给玩家）：{response}\n"
            "若当前无需补充新的环境变化或关键动作，可直接简短收尾（1-2 句）或就此停笔把回合交给玩家；"
            "严禁复述台词，也不要重复前文已经写过的景物与环境细节。",
            chunks=chunks,
        )

    async def _h_scene_change(name, kv):
        # 原生工具与文本指令（经适配层）都落到这里：同一套 movers 解析、移动裁定把关与执行语义。
        chunks, sid, note = await turn_effects.exec_tool_scene_change(
            db, session_id, game_session, module, kv.get("scene_id", "").strip(),
            kv.get("movers", ""), player_char, teammates, evidence=kv.get("evidence", ""),
        )
        if sid:
            base = note or f"ok：场景已切换至 {_scene_name(module, sid)}"
            return kp_tools.ToolOutcome(
                base + "（若前文已描写过此地格局，不要重头再写一遍，只写刚抵达后的新发现或变化。）",
                chunks=chunks,
            )
        return kp_tools.ToolOutcome(note or "场景引用无法解析或未变化（保持当前场景）。", chunks=chunks)

    async def _h_flag(name, kv):
        flag = kv.get("flag", "").strip()
        if not flag:
            return kp_tools.ToolOutcome("参数缺失：flag 为必填。")
        rejected = plot_progress.model_flag_rejection(
            module, entity_state.active_flags(game_session), flag, name == "set_flag",
        )
        if rejected:
            logger.warning("KP 标志操作未通过校验：%s", rejected)
            return kp_tools.ToolOutcome(rejected)
        chunks = _exec_flag(db, session_id, game_session, flag, name == "set_flag")
        return kp_tools.ToolOutcome("ok", chunks=chunks)

    async def _h_set_mood(name, kv):
        chunks, note = turn_effects.exec_set_mood(db, session_id, game_session, kv.get("mood", ""))
        return kp_tools.ToolOutcome(note, chunks=chunks)

    async def _h_beat(name, kv):
        eid = (kv.get("id") or "").strip()
        if not eid:
            return kp_tools.ToolOutcome("参数缺失：id 为必填。")
        events = module_flow.normalize_events(module.events, module.scenes)
        event = next((e for e in events if str(e.get("id")) == eid), None)
        if event is None:
            return kp_tools.ToolOutcome(f"没有 id 为 {eid} 的剧情事件；不要重试，按现有叙事继续。")
        effects = [e for e in (event.get("effects") or []) if isinstance(e, dict)]
        checks = [e for e in effects if e.get("type") == "check"]
        others = [e for e in effects if e.get("type") != "check"]
        seq = session_service.get_next_sequence_num(db, session_id) - 1
        note = beat_runtime.execute_effects(
            db, session_id, game_session, module, others,
            player_char, teammates, seq=seq,
            event_title=str(event.get("title") or eid),
        )
        if not checks:
            beat_runtime.mark_event_seen(db, game_session, event)
            return kp_tools.ToolOutcome(note or "ok")
        # 事件里的检定：交给既有 dice_check 执行器挂待投；成功/失败分支绑定在
        # pending check 的 beat 字段上，投骰落定时由 _settle_rolled_check 执行。
        check = checks[0]
        extra = {
            "beat": {
                "event_id": eid,
                "on_success": check.get("on_success") or [],
                "on_failure": check.get("on_failure") or [],
            },
        }
        # 绝不把事件 title 或 eid 填进玩家可见的 reason：剧情事件标题是作者视角的 KP 资料
        # （如「伏行之影」），直接印在投骰卡上会当场剧透。只用 KP 显式给的玩家视角 reason
        # 或事件 check 自带的 reason（均由 _exec_dice_check 防剧透守卫清洗），缺省留空。
        kv2 = {
            "skill": check.get("skill") or "技能",
            "difficulty": check.get("difficulty") or "normal",
            "reason": str(kv.get("reason") or check.get("reason") or "").strip(),
            "source": str(event.get("title") or ""),
        }
        chunks, descs, pending, succeeded = await turn_effects._exec_dice_check(
            db, session_id, game_session, module, kv2,
            player_char, teammates, scope=dice_scope, extra=extra,
            extra_prose=_current_prose(),
        )
        beat_runtime.mark_event_seen(db, game_session, event)
        prefix = (note + chr(10)) if note else ""
        if pending:
            return kp_tools.ToolOutcome(
                prefix + "已发起事件检定，等待玩家亲自掷骰；本轮叙述就此收束，绝不预测结果。",
                chunks=chunks, suspend=True,
            )
        # 自动掷（NPC 暗骰 / AI 队友）：拿到了成败，直接执行事件分支，不留给 KP 自由发挥。
        branch = (check.get("on_success") if succeeded else check.get("on_failure")) or []
        branch_note = ""
        if branch:
            branch_note = beat_runtime.execute_effects(
                db, session_id, game_session, module, branch,
                player_char, teammates, seq=seq,
                event_title=str(event.get("title") or eid),
            )
        if branch_note:
            prefix += branch_note + chr(10)
        return kp_tools.ToolOutcome(
            prefix + KP_DICE_CONTINUATION_PROMPT.format(dice_results=chr(10).join(descs)),
            chunks=chunks,
        )

    async def _h_hp_change(name, kv):
        chunks = await _exec_hp_change(
            db, session_id, player_char,
            kv.get("target", ""), kv.get("delta", ""), kv.get("reason", ""),
            module=module, teammates=teammates, source="kp_tool",
        )
        if chunks:
            return kp_tools.ToolOutcome("ok", chunks=chunks)
        return kp_tools.ToolOutcome("无需再次结算，或目标/整数伤害参数无效；不要改写理由重复提交。")

    async def _h_travel_suggest(name, kv):
        ref = (kv.get("scene_id") or "").strip()
        if not ref:
            return kp_tools.ToolOutcome("参数缺失：scene_id 为必填。")
        chunks, note = _travel_suggest_event(
            db, session_id, game_session, module, ref, kv.get("reason", ""),
        )
        return kp_tools.ToolOutcome(note, chunks=chunks)

    async def _h_block_path(name, kv):
        ref = (kv.get("scene_id") or "").strip()
        if not ref:
            return kp_tools.ToolOutcome("参数缺失：scene_id 为必填。")
        _chunks, note = _set_path_block(
            db, session_id, game_session, module, ref, kv.get("reason", ""),
            blocked=(name == "block_path"),
        )
        return kp_tools.ToolOutcome(note)

    async def _h_handout(name, kv):
        hid = kv.get("id", "").strip()
        if not hid:
            return kp_tools.ToolOutcome("参数缺失：id 为必填。")
        chunks, note = await _exec_handout(
            db, session_id, game_session, module, hid, player_char, teammates,
        )
        return kp_tools.ToolOutcome(note, chunks=chunks)

    async def _h_clarify_intent(name, kv):
        chunks, note = _exec_clarify_intent(
            db, session_id, game_session, module, kv, player_char,
            extra_prose=_current_prose(),
        )
        # 挂起：本轮就此收束；编排层见到确认卡会跳过全部后置副作用（澄清不耗回合）。
        return kp_tools.ToolOutcome(note, chunks=chunks, suspend=bool(chunks))

    async def _h_mark_seen(name, kv):
        # 纯记账，不出 chunk：玩家看不到台账，只会感到 KP 不再重复同一个发现桥段。
        note = _exec_mark_seen(
            db, session_id, game_session, module, kv, player_char, teammates,
        )
        return kp_tools.ToolOutcome(note)

    handlers = {
        "dice_check": _h_dice_check,
        "roll_dice": _h_roll_dice,
        "opposed_check": _h_opposed_check,
        "san_check": _h_san_check,
        "rule_lookup": _h_lookup,
        "module_lookup": _h_lookup,
        "recall_history": _h_lookup,
        "say": _h_say,
        "start_combat": _h_start_combat,
        "start_chase": _h_start_chase,
        "npc_act": _h_npc_act,
        "scene_change": _h_scene_change,
        "set_flag": _h_flag,
        "clear_flag": _h_flag,
        "hp_change": _h_hp_change,
        "travel_suggest": _h_travel_suggest,
        "block_path": _h_block_path,
        "unblock_path": _h_block_path,
        "handout": _h_handout,
        "mark_seen": _h_mark_seen,
        "set_mood": _h_set_mood,
        "beat": _h_beat,
        "clarify_intent": _h_clarify_intent,
    }

    async def _h_plugin(tool, arguments: dict) -> kp_tools.ToolOutcome:
        ctx = KpToolContext(
            db=db, session_id=session_id, game_session=game_session, module=module,
            player_char=player_char, teammates=tuple(teammates or ()), ruleset=ruleset,
        )
        out = tool.execute(ctx, dict(arguments))
        if inspect.isawaitable(out):
            out = await out
        if isinstance(out, KpToolResult):
            return kp_tools.ToolOutcome(str(out.text), suspend=bool(out.suspend))
        return kp_tools.ToolOutcome("ok" if out is None else str(out))

    async def execute(call: ToolCall) -> kp_tools.ToolOutcome:
        name = call.name
        plugin_tool = plugin_tools.get(name)
        if plugin_tool is not None:
            norm_args, arg_error = kp_tools.validate_tool_arguments(
                getattr(plugin_tool, "parameters", None), call.arguments, enforce_required=True,
            )
            if arg_error:
                return kp_tools.ToolOutcome(f"工具 {name} 参数无效：{arg_error}请修正后重试，或直接继续叙述。")
            try:
                return await _h_plugin(plugin_tool, norm_args)
            except Exception:
                logger.exception("插件工具执行失败: %s session=%s", name, session_id)
                return kp_tools.ToolOutcome(
                    f"工具 {name} 执行出错，请不要重试该工具，直接继续叙述。"
                )
        spec = kp_tools.TOOLS_BY_NAME.get(name)
        if spec is None:
            return kp_tools.ToolOutcome(
                f"无此工具：{name}。只可调用系统提供的工具；若无需工具，直接继续叙述。"
            )
        norm_args, arg_error = kp_tools.validate_tool_arguments(spec.parameters, call.arguments)
        if arg_error:
            return kp_tools.ToolOutcome(f"工具 {name} 参数无效：{arg_error}请修正后重试，或直接继续叙述。")
        kv = {
            # 列表参数（clarify_intent.options）以 | 拼成字符串，与文本指令形态同构
            k: "|".join(str(x) for x in v) if isinstance(v, list) else str(v).strip()
            for k, v in norm_args.items() if v is not None
        }
        handler = handlers.get(name)
        if handler is None:
            return kp_tools.ToolOutcome(
                f"工具 {name} 暂无 loop 行为（内部错误），请直接继续叙述。"
            )
        # 分头场景：会改全局状态的工具不在组内直接执行，交给回合协调器统一裁定。
        if scope is not None and scope.split_mode and name in COORDINATED_TOOLS:
            if coordinator_intents is None:
                return kp_tools.ToolOutcome(
                    f"工具 {name} 需要回合协调器，但当前组没有协调器通道；本轮不要切场景/开战。"
                )
            coordinator_intents.append(CoordinatorIntent(
                kind=name, scope=scope, args=dict(kv),
            ))
            return kp_tools.ToolOutcome(
                f"已把 {name} 提交给回合协调器，等待统一裁定；本轮这一组不要再执行场景/战斗切换。",
                suspend=True,
            )
        try:
            return await handler(name, kv)
        except Exception:
            logger.exception("工具执行失败: %s session=%s", name, session_id)
            return kp_tools.ToolOutcome(
                f"工具 {name} 执行出错，请不要重试该工具，直接继续叙述。"
            )

    execute._handled_tools = frozenset(handlers)   # 供测试校验：分发表须覆盖注册表全部工具
    return execute


#: 折进 user 消息时，本轮已结算事实前的标签。
TURN_FACTS_LABEL = "[本轮已发生（系统已结算，请据此续写，不要复述）]"


def fold_turn_history_for_tools(messages: list[dict]) -> None:
    """把「最后一条 user 之后、由历史事件转成的 assistant 消息」改写成一条 user 消息（就地）。

    DeepSeek 思考模式在带 tools 的请求里，要求本轮（最后一条 user 之后）的每条 assistant
    消息都回传 reasoning_content，否则 400。可这些消息不是模型本轮写的，而是已经落库的
    事件——典型是骰子结果：重新生成会保留本轮已掷的骰子，玩家投骰后的续写更是必然带着它，
    事件转消息时骰子归 assistant，于是恰好落在最后一条 user 之后、又没有思考内容可带。

    它们本来就是「本轮已发生的事实」，以 user 身份交给 KP 在语义上也更准：KP 是要接着
    这些事实往下写，而不是把它们当成自己刚说过的话。工具循环自己产生的 assistant 消息
    带着 tool_calls / reasoning_content，不受影响。
    """
    last_user = max(
        (i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1,
    )
    trailing = [
        i for i in range(last_user + 1, len(messages))
        if messages[i].get("role") == "assistant"
        and not messages[i].get("tool_calls")
        and "reasoning_content" not in messages[i]
    ]
    if not trailing:
        return
    facts = "\n".join(
        str(messages[i].get("content") or "").strip() for i in trailing
    ).strip()
    first = trailing[0]
    for i in reversed(trailing[1:]):
        del messages[i]
    messages[first] = {"role": "user", "content": f"{TURN_FACTS_LABEL}\n{facts}"}


async def _run_kp_agent_loop(
    llm, messages: list[dict], result: list, execute_tool, *,
    tools: list[dict] | None = None,
    npcs: list[dict] | None = None,
    group_label: str | None = None,
    plan: turn_planner.TurnPlan | None = None,
    max_steps: int | None = None,
    party_names: set[str] | None = None,
    shown_dialogues: list[str] | None = None,
    event_order: list | None = None,
    masker_factory: Callable[[], npc_identity.NameMasker] | None = None,
    usage_probe: dict | None = None,
    npc_guard=None,
    pause_sink: Callable[[str], str | None] | None = None,
    checkpoint_sink: Callable[[dict], None] | None = None,
    initial_used_tools: list[str] | None = None,
) -> AsyncIterator[str]:
    """KP agent loop：与 _stream_narration_filtered 并列的新路径（use_tool_calls 开启时用）。

    stream_chat 流式生成：文本增量过同一套台词过滤后实时广播；tool_call 到达 →
    执行器执行 → 结果作为 role="tool" 消息回注 → 继续循环。DICE_CHECK/RULE_LOOKUP/
    MODULE_LOOKUP 由此天然取代旧路径的「续写 prompt」模式。

    - 步数上限 max_steps（默认 MAX_TOOL_LOOP_STEPS）：超限由系统直接输出暂停说明，不追加模型请求；
      ``pause_sink(text) -> event_id`` 给定时把暂停说明落成系统事件（编排层传入），否则只广播；
      ``checkpoint_sink(checkpoint)`` 给定时在步数耗尽或预算耗尽处落盘断点，供后续从第 k 步续跑；
    - 裁定轮（plan.requires_check）：采样降温 _CHECK_TURN_TEMPERATURE，且若模型始终没
      发起 dice_check/opposed_check，则按计划确定性补掷（等价 KPAgent 的补指令兜底）；
    - 模型把指令写成文本时（手写 prompt 旧习惯）：解析成合成 ToolCall 走同一执行器，
      [MOVE] 内联标记照旧生效，[SAY]/[GROUP] 由文本过滤器照常处理；
    - 执行器返回 suspend（如已挂「待玩家投骰」）：立即中断本批次后续工具并收束本轮生成。
    产物写入 result（与旧路径同构）；validator 终检、落库、世界记忆钩子、幕后推演等
    收尾由调用方与旧路径共用——loop 只替换「生成 + 指令执行」段。
    """
    if max_steps is None:
        max_steps = tool_loop_max_steps()
    with agent_trace.span("kp", "主叙事（工具循环）") as trace:
        async for chunk in _kp_agent_loop_body(
            llm, messages, result, execute_tool, trace, tools=tools, npcs=npcs,
            group_label=group_label, plan=plan, max_steps=max_steps, party_names=party_names,
            shown_dialogues=shown_dialogues, event_order=event_order,
            masker_factory=masker_factory, usage_probe=usage_probe, npc_guard=npc_guard,
            pause_sink=pause_sink, checkpoint_sink=checkpoint_sink,
            initial_used_tools=initial_used_tools,
        ):
            yield chunk


def _all_readonly_lookups(tool_calls: list[ToolCall]) -> bool:
    if len(tool_calls) < 2:
        return False
    return all(
        (spec := kp_tools.TOOLS_BY_NAME.get(tc.name)) is not None and spec.kind == "lookup"
        for tc in tool_calls
    )


async def _kp_agent_loop_body(
    llm, messages: list[dict], result: list, execute_tool, trace, *,
    tools, npcs, group_label, plan, max_steps, party_names, shown_dialogues,
    event_order, masker_factory, usage_probe, npc_guard, pause_sink=None,
    checkpoint_sink=None, initial_used_tools=None,
) -> AsyncIterator[str]:
    tools = tools if tools is not None else kp_tools.openai_tool_schemas()
    # 只有硬约束检定（mandated：模组机制 / 线索门控 / 玩家点名 / 自定义骰 / 通行门槛）才降温并兜底
    # 补挂；advisory 是快模型的软建议，完全尊重主 KP 的自主决策（改技能、改骰或免检直叙）。
    requires_check = hard_requires_check(plan)
    temperature = _CHECK_TURN_TEMPERATURE if requires_check else 0.85
    messages = list(messages)  # loop 会往里回注消息，不污染调用方的列表
    did_check = False
    natural_end = False
    deferred_cards: list = []      # 押后到本轮末尾再放的展示卡（见 _DEFERRED_CARD_KINDS）
    used_tools: list[str] = list(initial_used_tools or ())
    completed_steps = 0

    def _save_checkpoint(reason: str) -> None:
        if checkpoint_sink is None:
            return
        try:
            checkpoint_sink({
                "reason": reason,
                "step": completed_steps,
                "group": group_label,
                "used_tools": list(used_tools),
                "messages": list(messages),
                "plan": plan.model_dump() if plan is not None and hasattr(plan, "model_dump") else None,
            })
        except Exception:
            logger.exception("保存工具循环断点失败（忽略）")

    def _step_masker() -> npc_identity.NameMasker | None:
        if masker_factory is None:
            return None
        said = "\n".join(t for _who, t in (result[2] if len(result) > 2 else []))
        return masker_factory().with_prose(said)

    fold_turn_history_for_tools(messages)
    usage_before = getattr(llm, "last_usage", None)

    def _log_rounds() -> None:
        trace.fields["tools"] = list(used_tools)
        if used_tools:
            logger.info("耗时|KP 工具循环 %d 轮：%s", len(used_tools), "、".join(used_tools))

    for _step in range(max_steps):
        step = NarrationResult()
        tool_calls: list[ToolCall] = []
        reasoning_parts: list[str] = []
        thinking_blocks: list[dict] = []

        async def _text_deltas(
            calls=tool_calls, reasoning=reasoning_parts, blocks=thinking_blocks,
        ):
            async for delta in llm.stream_chat(messages, tools=tools, temperature=temperature):
                if delta.kind == "text" and delta.text:
                    yield delta.text
                elif delta.kind == "reasoning" and delta.text:
                    reasoning.append(delta.text)
                elif delta.kind == "thinking_block" and delta.extra:
                    blocks.append(dict(delta.extra))
                elif delta.kind == "tool_call" and delta.tool_call is not None:
                    calls.append(delta.tool_call)

        try:
            async for chunk in _filter_narration_stream(
                _text_deltas(), step, npcs=npcs, group_label=group_label,
                guess_speakers=False,  # 对话走 say() 工具；旁白里的裸引号一律留旁白、不猜
                party_names=party_names,  # 内联 [SAY] 误代言玩家/队友也挡下
                shown_dialogues=shown_dialogues,
                prior_narration=result[0],
                masker=_step_masker(),
                npc_guard=npc_guard,
            ):
                yield chunk
        except call_budget.BudgetExceeded:
            _merge_step_result(result, step)
            _log_rounds()
            _save_checkpoint("budget_exceeded")
            raise
        except BaseException:
            _merge_step_result(result, step)  # 断流也保住已生成片段（调用方负责落库）
            raise
        _merge_step_result(result, step)
        if _step == 0 and usage_probe is not None:
            u = getattr(llm, "last_usage", None)
            # 与调用前是同一个对象＝本步 Provider 没报 usage，残留的是更早那次调用的，不能拿来校准
            if isinstance(u, dict) and u is not usage_before:
                usage_probe["first"] = dict(u)

        step_text = (step[1] or "").replace("【", "[").replace("】", "]")
        if not tool_calls:
            synthetic = _tool_call_from_text(step_text)
            if synthetic is not None:
                tool_calls = [synthetic]
        if (
            not tool_calls and requires_check and not did_check
            and not _kp_declined_named_check(plan, result[0])
        ):
            # 裁定轮兜底：既没调工具也没写指令 → 确定性补掷计划指定的检定
            tool_calls = [_plan_check_call(plan)]
        if not tool_calls:
            natural_end = True
            break

        completed_steps += 1
        used_tools.extend(tc.name for tc in tool_calls)
        assistant_message = {
            "role": "assistant",
            "content": step[1] or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments or {}, ensure_ascii=False),
                    },
                    # 供应商私有字段原样带回（Gemini 的思考签名丢了就会被拒）。
                    # 本地合成的调用（文本指令兜底、计划补掷）没有这个字段，也不该凭空造。
                    **({"extra_content": tc.extra_content} if tc.extra_content else {}),
                }
                for tc in tool_calls
            ],
        }
        if reasoning_parts:
            # DeepSeek 思考模型要求工具续接请求保留产生 tool_calls 时的完整思考内容；
            # 其他 OpenAI 兼容供应商没有该字段时保持原消息格式。
            assistant_message["reasoning_content"] = "".join(reasoning_parts)
        if thinking_blocks:
            # Anthropic 扩展思考块（含 signature / redacted_thinking），仅 AnthropicProvider 消费。
            assistant_message[THINKING_BLOCKS_KEY] = thinking_blocks
        messages.append(assistant_message)
        suspended = False

        if _all_readonly_lookups(tool_calls):
            # 同一轮并行发出多条只读查阅（rule_lookup/module_lookup/recall_history）：
            # 并发执行降延迟，随后严格按原始顺序落 chunk 与回注 tool result。
            outcomes = await asyncio.gather(*(execute_tool(tc) for tc in tool_calls))
            pairs = list(zip(tool_calls, outcomes))
        else:
            pairs = None

        iterable = pairs if pairs is not None else ((tc, None) for tc in tool_calls)
        for tc, precomputed in iterable:
            if tc.name in ("dice_check", "opposed_check", "roll_dice"):
                did_check = True
            _attach_condition_plan(tc, plan)
            outcome = precomputed if precomputed is not None else await execute_tool(tc)
            usage_tracker.record_tool_io(
                name=tc.name, arguments=tc.arguments,
                result=outcome.result_text, suspend=outcome.suspend,
            )
            for chunk in outcome.chunks:
                if _is_deferred_card(chunk):
                    deferred_cards.append(chunk)
                    continue
                if event_order is not None:
                    _record_chunk_event(event_order, chunk, len(result[0]))
                yield chunk
            messages.append({
                "role": "tool", "tool_call_id": tc.id, "content": outcome.result_text,
            })
            if outcome.suspend:
                # 一旦进入挂起态（待玩家投骰 / 开战 / 追逐），立即中断本批次剩余工具调用，
                # 避免挂起后继续执行同批次里的后续状态变更（如 scene_change / set_flag）。
                suspended = True
                break
        if suspended:
            _log_rounds()
            for card in deferred_cards:
                yield card
            return
        yield _make_chunk("housekeeping", _step_note(tool_calls))

    _log_rounds()
    if not natural_end:
        trace.fields["paused"] = True
        _save_checkpoint("max_steps")
        notice = call_budget.TOOL_LOOP_PAUSE_NOTICE
        event_id = pause_sink(notice) if pause_sink is not None else None
        chunk = _make_chunk(
            "system", notice, event_id=event_id, metadata={"kind": "tool_loop_paused"},
        )
        if event_order is not None and event_id:
            _record_chunk_event(event_order, chunk, len(result[0]))
        yield chunk

    for card in deferred_cards:
        yield card
