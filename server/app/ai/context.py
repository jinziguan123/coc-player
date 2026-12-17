from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from app.ai.token_estimate import estimate_text_tokens as _estimate_tokens

from app import agent_settings
from app.ai import input_guard, profile_store
from app.ai.provider import CACHE_BLOCKS_KEY, CACHE_BREAK_KEY
from app.config import settings
from app.models.character import Character
from app.models.event_log import EventLog
from app.models.module import Module
from app.models.session import GameSession
from app.ai.prompts.kp_system import (
    KP_IDENTITY_SECTION,
    KP_MANUAL_SECTION,
    KP_MODULE_DATA_SECTION,
    BLOCKED_PATHS_SECTION,
    NARRATIVE_STYLE_SECTION,
    TRAVEL_SUGGEST_INSTRUCTION,
    KP_OPENING_PROMPT,
    HANDOUT_INSTRUCTION,
    MARK_SEEN_INSTRUCTION,
    SET_MOOD_INSTRUCTION,
    MODULE_EXCERPT_SECTION,
    MODULE_LOOKUP_INSTRUCTION,
    RECALL_HISTORY_INSTRUCTION,
    PARTY_LOCATION_SECTION,
    PARTY_SPLIT_NOTE,
    PARTY_TOGETHER_NOTE,
    RULE_EXCERPT_SECTION,
    RULE_LOOKUP_INSTRUCTION,
    PLOT_FLAG_INSTRUCTION,
    TRUTH_SECTION,
)
from app.ai.prompts.npc_system import NPC_SYSTEM_PROMPT
from app.ai.prompts.team_system import (
    TEAM_MODE_SEPARATED,
    TEAM_MODE_TOGETHER,
    TEAM_SYSTEM_PROMPT,
)
from app.services import (
    bgm,
    combat_service,
    entity_state,
    hex_map,
    module_flow,
    plot_threads,
    scene_kind,
    session_service,
    style_presets,
    world_memory,
)

logger = logging.getLogger(__name__)

# 上下文总预算（输入 + 输出，按 _estimate_tokens 粗估）的**下限**，也是解析失败时的回落值。
# 估算启发式（中文 1.5 token/字）偏高于真实 BPE（中文约 1 token/字），故 48000 估算 ≈ 32000
# 真实，对 64K 窗口仍有充裕安全垫。≤64K 窗口的模型（如 DeepSeek）用此值，行为与放宽前完全一致。
# 实际生效预算由 resolve_context_budget 按当前模型窗口放大（见下），封顶 CONTEXT_BUDGET_CEIL。
CONTEXT_TOKEN_BUDGET = 48000
# 自适应组装预算：预算 = clamp(窗口 × FRACTION, 下限 CONTEXT_TOKEN_BUDGET, 上限 CEIL)。
# · FRACTION 取 0.6——延续「估算预算 ≈ 窗口的 0.6~0.7」的既有比例（估算过高 1.5x，故真实占用
#   仅约窗口的 0.4）；窗口越大，越多早期事件以逐字原文留在上下文，KP 记忆更厚、少走有损摘要。
# · CEIL 封顶 15 万估算（≈10 万真实）：即便 256K/1M 窗口也**绝不塞满**——一是躲开长上下文中段
#   召回衰减（lost-in-the-middle，塞太满质量不升反降），二是控成本与首字延迟。滚动摘要照常保留，
#   只是更晚、更少介入。用户已确认为大窗口模型放宽。
CONTEXT_BUDGET_WINDOW_FRACTION = 0.6
CONTEXT_BUDGET_CEIL = 150_000


def resolve_context_budget(context_window: int, ceiling: int | None = None) -> int:
    """按模型上下文窗口自适应解析组装预算（估算单位）。

    窗口越大留越多逐字记忆，但 clamp 在 [CONTEXT_TOKEN_BUDGET, 上限] 内：
    ≤64K 窗口回落下限（行为与放宽前完全一致），超大窗口封顶避免塞满。窗口非法时回落下限。
    ``ceiling`` 默认取当前上下文档位的预算上限（均衡档即 CONTEXT_BUDGET_CEIL）。
    """
    if not context_window or context_window <= 0:
        return CONTEXT_TOKEN_BUDGET
    ceil = ceiling if ceiling is not None else context_preset_values().budget_ceiling
    scaled = int(context_window * CONTEXT_BUDGET_WINDOW_FRACTION)
    return max(CONTEXT_TOKEN_BUDGET, min(scaled, ceil))


@dataclass(frozen=True)
class ContextPresetValues:
    """上下文档位落到的四个联动值（见设置页「高级」）。"""
    budget_ceiling: int        # 事件组装预算上限（估算 token），对应 CONTEXT_BUDGET_CEIL
    min_recent_events: int     # 最近原文保底条数，对应 MIN_RECENT_EVENTS
    max_summary_tokens: int    # 兜底摘要预算，对应 MAX_SUMMARY_TOKENS
    visited_scene_window: int  # 最近去过场景的保留数，对应 VISITED_SCENE_WINDOW


#: 省钱 / 完整两档的取值；均衡档不在表里，实时读本模块常量（等于现状，测试可 monkeypatch）。
CONTEXT_PRESETS: dict[str, ContextPresetValues] = {
    "economy": ContextPresetValues(64_000, 6, 1200, 3),
    "full": ContextPresetValues(200_000, 16, 3000, 10),
}


def context_preset_values(preset: str | None = None) -> ContextPresetValues:
    """当前（或指定）上下文档位的取值；未知档位按均衡。"""
    name = preset if preset is not None else agent_settings.current().context_preset
    if name in CONTEXT_PRESETS:
        return CONTEXT_PRESETS[name]
    return ContextPresetValues(
        CONTEXT_BUDGET_CEIL, MIN_RECENT_EVENTS, MAX_SUMMARY_TOKENS, VISITED_SCENE_WINDOW,
    )


# ── 估算口径的在线校准 ──────────────────────────────────────────────────
# `_estimate_tokens` 的启发式（中文 1.5 token/字）系统性高估真实 BPE（中文约 1 token/字）
# 约 50%。固定系数的好处是有安全垫，代价是**永远只用到窗口的约 40%**——而逐字记忆恰恰是
# 对抗有损摘要的唯一资源，省在这里最不划算。
#
# 既然每回合都能拿到服务端真实 usage（session_stats.turn_usage），就用「同轮估算 / 实测」的
# 比值把预算放大回去，而不是继续拍一个常数。校准做在**预算侧**而非 `_estimate_tokens` 里：
# 后者是无状态纯函数、被到处调用，给它加全局状态会让各处估算随会话漂移，难以推理。
CALIBRATION_KEY = "budget_scale"
#: EMA 系数：单轮实测会因 RAG 摘录长短起伏，取 0.3 让系数几轮内收敛又不被单轮带偏。
CALIBRATION_ALPHA = 0.3
#: 夹取范围。上限 2.5 兜住「估算高估 2.5 倍以上」这种只可能来自 bug 的比值；下限 0.6 允许
#: 在估算**低估**时收缩预算——那种情况下不收缩就会真的溢出窗口。
CALIBRATION_MIN, CALIBRATION_MAX = 0.6, 2.5


def update_budget_scale(ws: dict, measured: int, estimated: int) -> dict:
    """用一轮的（实测, 估算）更新预算放大系数，返回新的 world_state（纯函数）。

    入参非法（任一 ≤0）时原样返回：宁可继续用旧系数，也不让一次坏数据把预算带飞。
    """
    if measured <= 0 or estimated <= 0:
        return ws
    ratio = estimated / measured
    prev = (ws or {}).get(CALIBRATION_KEY)
    scale = ratio if not isinstance(prev, (int, float)) or prev <= 0 else (
        prev * (1 - CALIBRATION_ALPHA) + ratio * CALIBRATION_ALPHA
    )
    new_ws = dict(ws or {})
    new_ws[CALIBRATION_KEY] = round(max(CALIBRATION_MIN, min(scale, CALIBRATION_MAX)), 4)
    return new_ws


def budget_scale(ws: dict | None) -> float:
    """当前会话的预算放大系数（未校准过则为 1.0，行为与校准前完全一致）。"""
    v = (ws or {}).get(CALIBRATION_KEY)
    if not isinstance(v, (int, float)) or v <= 0:
        return 1.0
    return float(max(CALIBRATION_MIN, min(v, CALIBRATION_MAX)))


def effective_context_budget(ws: dict | None, context_budget: int | None = None) -> int:
    """解析出本会话实际生效的组装预算（估算 token 口径）＝ 基准预算 × 在线校准系数。"""
    base = context_budget if context_budget is not None else _active_context_budget()
    return int(base * budget_scale(ws))


def _active_context_budget() -> int:
    """按「当前激活模型」的窗口解析组装预算；任何异常一律回落下限（放宽前行为）。"""
    try:
        return resolve_context_budget(
            profile_store.resolve_context_window(profile_store.load_active_profile())
        )
    except Exception:
        logger.exception("解析自适应上下文预算失败，回落下限")
        return CONTEXT_TOKEN_BUDGET


# 输出预留：KP 叙事（尤其分头/多 NPC/tool-loop 多步）可能较长，给足避免被截断。
RESERVE_FOR_OUTPUT = 7000
# 工具预留：工具循环每步都要带上 tools schema（全部内置工具约 8k 估算 token，插件工具另加），
# 后续步还会累积工具往返消息；这些都不在 messages 里，事件区预算得先把它们让出来。
# 校准系数取的是工具循环第一步「messages + tools」的实测（见 turn_context._record_turn_usage），
# 不再被工具 schema 与往返压低——这份空间改由这里显式预留。摘要侧 _event_budget 同口径。
RESERVE_FOR_TOOLS = 12000
#: 系统提示长度的**估算值**，只供滚动摘要计算事件区预算用（见 generation_housekeeping._event_budget），
#: 不是上限：系统提示不再按预算丢段——模组 / 规则原文、台账、NPC 记忆一律全给，长了就由事件区
#: 吸收（历史少给几条，更早的已在滚动摘要里）。此前固定 30000 上限且按估算值判断（估算偏高），
#: 实测只超 433 就整段丢掉本轮预取的模组原文，KP 因此写出不符合模组表述的内容。
SYSTEM_TOKENS_ESTIMATE = 30000
MAX_SUMMARY_TOKENS = 2000
MIN_RECENT_EVENTS = 10
#: 队友 / NPC 自己的事件窗口上限：条数只是粗筛，单条长旁白不能把上下文撑爆。
TEAM_EVENT_TOKEN_CAP = 12000
NPC_EVENT_TOKEN_CAP = 8000
MIN_AGENT_EVENTS = 6

# 被动注入的模组原文摘录：单块截断。系统预算放宽后
# 可给更完整的原文片段，从 400 提到 600 字。
MODULE_EXCERPT_MAX_CHARS = 600
# 被动注入的规则书要点：单块截断上限。切块本体 500 字、检索侧相邻块合并后最长约
# 920 字（500+420）——上限必须 ≥ 合并块长，否则检索到的条文尾部被注入环节砍掉
# （此前 400 < 500 就砍掉过每块末尾约 100 字）。典型轮次仍是 1-3 块 × ≤500 字。
# 规则书检索按整条词条返回（正文上限 rulebook_service.SECTION_MAX_CHARS＝1000，另有路径头与截取提示）
RULE_EXCERPT_MAX_CHARS = 1200
# 「幕后动态」小节最多注入最近几条幕后事件（visibility=["kp"]，仅 KP 可见）
MAX_BACKSTAGE_IN_CONTEXT = 5
# 反 tic 反馈环阈值：最近历史旁白里「不是X，是Y」否定式对比句累计达此数，即在下一轮上下文
# 末尾注入文风纠偏指令。KP 往轮旁白会作为 assistant 消息回灌，模型极易把自己的这个口头禅
# 当成本故事既定文风并放大——静态系统提示压不过几十个现身说法的例子，故按密度动态施压。
ANTITHESIS_NUDGE_THRESHOLD = 3
# 同上，针对「某种 / 有什么东西」这类含混指代（人写文本同样长度里不到 1 处）。
VAGUE_NUDGE_THRESHOLD = 3




# ── 系统提示的分段装配 ────────────────────────────────────────────────────
# 系统提示不再是一根拼出来的长字符串，而是一组带「稳定性」标注的段：
# tier 决定**排列顺序**。prompt caching 是前缀匹配，前缀里任何字节变了其后全部失效，
# 所以整场不变的段必须排在会变的段前面。三档按 tier 常量分组成 3 条 system 消息，
# provider 层在前两块末尾打缓存断点（见 providers/anthropic.py）。
# 段落一律全给、不设上限（见 SYSTEM_TOKENS_ESTIMATE）。
SYS_TIER_STATIC = 0      # 整场会话逐字不变：身份 + 裁定手册 + 文风 + 能力广告
SYS_TIER_SEMI = 1        # 随场景/进度变，同一轮内稳定：模组数据、幕后真相
SYS_TIER_VOLATILE = 2    # 每轮都可能变：摘录、台账、记忆、幕后动态、封路清单
_SYS_TIERS = (SYS_TIER_STATIC, SYS_TIER_SEMI, SYS_TIER_VOLATILE)

# 分块结果挂在 system 消息的 CACHE_BLOCKS_KEY 上（契约定义见 app.ai.provider）。
#
# 易变档放在哪由 settings.kp_volatile_tail 决定：
# · 开（默认）：系统提示只含静态+半静态两档，易变档渲染成一条「当前局面」快照消息，
#   插在历史尾部（最后一条玩家消息之前）。DeepSeek / OpenAI 的缓存是前缀匹配，易变档
#   只要还排在历史前面，每轮一变就让其后整段剧情历史全部失效——挪到尾部之后，
#   「系统提示 + 剧情摘要 + 历史」才是跨回合逐字不变的前缀。
# · 关：旧装配，易变档作为第三块紧跟系统提示。
KP_SNAPSHOT_LABEL = "[当前局面·供 KP 参考]"
_KP_SNAPSHOT_HEAD = (
    KP_SNAPSHOT_LABEL + "\n"
    "以下是截至本轮的最新局面资料（每轮重新生成，与前文历史有出入时以这里为准）。"
    "它和系统提示一样只给你看：用来裁定与安排剧情，不要向玩家复述其中的幕后信息。\n"
)


def _is_kp_snapshot(msg: dict) -> bool:
    return msg.get("role") == "system" and (msg.get("content") or "").startswith(KP_SNAPSHOT_LABEL)


class _Seg(NamedTuple):
    """系统提示的一个段落。``label`` 是注册名，供日志与测试断言定位。"""
    text: str
    tier: int
    label: str


def _assemble_system(segs: list[_Seg]) -> tuple[list[str], int]:
    """把段落按 tier 分组拼成 3 个文本块，返回 ``([静态块, 半静态块, 易变块], 估算 token)``。

    不设上限、不丢段：系统提示里的每一段都是 KP 这一轮要用的（尤其预取的模组与规则原文），
    长了由事件区预算吸收。空块由调用方过滤。
    """
    total = sum(_estimate_tokens(s.text) for s in segs)
    blocks = ["".join(s.text for s in segs if s.tier == t) for t in _SYS_TIERS]
    return blocks, total


def system_text(messages: list[dict]) -> str:
    """把**开头连续**的 system 消息拼回完整的系统提示（含尾部的「当前局面」快照）。

    系统提示按缓存稳定性拆成多条 system 消息，易变档还可能被挪到历史尾部（见
    KP_SNAPSHOT_LABEL），但「系统提示里有没有某段内容」这个问题与拆法、摆放位置都无关，
    调用方（测试、用量估算）一律走这里。

    「开头连续」是关键：夹在历史消息之间的 system 消息（滚动摘要、回合边界提示、格式
    提醒、文风纠偏）是**位置敏感**的——它们靠所处位置表达「这段已展示」「接下来该
    生成」，被抽到系统提示里就失去了意义。
    """
    out: list[str] = []
    for m in messages:
        if m.get("role") != "system":
            break
        out.append(m.get("content") or "")
    out.extend(m["content"] for m in messages if _is_kp_snapshot(m))
    return "".join(out)


def _format_json(data) -> str:
    if not data:
        return "无"
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False, indent=2)


def _format_json_compact(data) -> str:
    if not data:
        return "无"
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _acting_player_names(events: list, party_names: list[str]) -> list[str]:
    """本轮（末尾连续一段）实际发出行动/发言的玩家角色名，保持首次出现顺序。

    从末尾往前取 action/dialogue，遇到 narration/dice/system（上一轮 KP 的回应/系统事件）即停；
    ooc（场外）跳过不计也不中断。用于多人局告知 KP「本轮谁行动了」，杜绝替未行动玩家编动作。
    """
    party = set(party_names)
    names: list[str] = []
    for ev in reversed(events or []):
        et = getattr(ev, "event_type", None) or getattr(ev, "type", None)
        if et in ("action", "dialogue"):
            nm = (getattr(ev, "actor_name", "") or getattr(ev, "speaker", "") or "").strip()
            if nm in party and nm not in names:
                names.append(nm)
        elif et in ("narration", "dice", "system"):
            break
        # ooc / 其它：跳过，不计入也不中断
    names.reverse()
    return names


def _format_turn_handoff(events: list, party_char_ids: set[str]) -> str:
    """把上一段 KP 旁白后的玩家方事件标成“已展示事实”，建立清晰的生成起点。"""
    last_narration = -1
    for index, event in enumerate(events or []):
        if getattr(event, "event_type", None) == "narration":
            last_narration = index

    lines: list[str] = []
    for event in (events or [])[last_narration + 1:]:
        event_type = getattr(event, "event_type", None)
        actor_id = getattr(event, "actor_id", None)
        content = (getattr(event, "content", "") or "").strip()
        if event_type not in ("action", "dialogue") or actor_id not in party_char_ids or not content:
            continue
        actor_name = (getattr(event, "actor_name", "") or "玩家角色").strip()
        label = "发言" if event_type == "dialogue" else "行动"
        lines.append(f"- [{actor_name} {label}] {content}")

    if not lines:
        return ""
    return (
        "[本轮界面交接协议]\n"
        "下面列出的玩家/队友消息已经作为独立气泡展示，也是本轮已经发生的事实；"
        "它们不是待改写的素材。你的新输出必须从最后一条消息之后开始，只写环境产生的新后果、"
        "NPC 的新反应/台词和必要裁定。\n"
        + "\n".join(lines)
        + "\n严禁复述其中任何台词，严禁重新描写或润色其中的玩家动作，也严禁为玩家补写未声明的"
        "动作、姿势、表情、情绪、心理或决定。即使换词转述、扩成另一版描写也算违规。"
    )


def _party_distribution_section(
    session: GameSession,
    party: list[Character],
    scenes: list[dict],
    npcs: list[dict],
) -> str:
    """多人分处多个场景时的「当前人员分布」小节：按场景列出在场玩家角色与 NPC。

    这是 NPC 感知边界（隔墙有耳 bug）的结构性提醒——KP 每回合都看得见「谁和谁不在一处」，
    而不是从事件流里自行脑补。全员同处一地（或无位置记录）返回空串，不注入（行为不变）。
    """
    nav = session.navigation
    # 旧 fixture / 迁移前的存档可能出现 nav 存在但 party_locations 为 NULL，
    # 与「缺省回落到 current_scene_id」同义，不能把 dict(None) 抛给调用方。
    locs = dict((nav.party_locations if nav else {}) or {})
    fallback = session.current_scene_id
    by_scene: dict[str, list[str]] = {}
    for m in party:
        sid = locs.get(m.id) or fallback
        if not sid:
            return ""
        by_scene.setdefault(sid, []).append(m.name)
    if len(by_scene) < 2:
        return ""  # 全员同处，无隔断可言

    def scene_name(sid: str) -> str:
        for s in scenes:
            if s.get("id") == sid:
                return s.get("title") or s.get("name") or sid
        return sid

    lines = ["**当前人员分布**（各 NPC 的感知以此为准）："]
    for sid, names in by_scene.items():
        line = f"- {scene_name(sid)}：{('、'.join(names))}"
        here_npcs = [
            n.get("name") for n in npcs
            if n.get("name") and n.get("initial_location") == sid and n.get("alive") is not False
        ]
        if here_npcs:
            line += f"；在场 NPC：{('、'.join(here_npcs))}"
        lines.append(line)
    lines.append(
        "各处之间互相**看不见、听不见**（除非枪声/尖叫级的巨响、或有人当面转告）——"
        "任一处的 NPC 绝不能对别处刚发生的言行有任何反应或知情表现。"
    )
    return "\n".join(lines)


def _improvised_npc_section(session: GameSession) -> str:
    """「临场角色名单」小节：列出 world_state.improvised_npcs 里 KP 临时添加的开口龙套。

    空则返回空串（不注入，行为不变）。名单本身不含剧情信息，只是提醒 KP 对这些人执行
    「临场角色纪律」——保持边缘、不带线索、不升级。
    """
    improv = (session.world_state or {}).get("improvised_npcs") or {}
    # 已转正（有 card）的不再列入名单——它们已并入正典 NPC 资料、受完整人设约束。
    # 同时滤掉台词归属误命中的垃圾名与只出现过一次的切割残片，别把旁白碎片当龙套注入 prompt。
    names = [
        str(n).strip() for n, e in improv.items()
        if str(n).strip()
        and not (isinstance(e, dict) and (e.get("card") or {}).get("id"))
        and world_memory.improvised_confirmed(str(n), e)
    ]
    if not names:
        return ""
    return (
        "【临场角色名单】以下人物是你此前临场添加的龙套（不在模组设定中）："
        + "、".join(names)
        + "。对他们严格执行「临场角色纪律」：保持边缘、只知公共信息、不携带线索或秘密、"
        "不把守剧情、不升级重要性；玩家追问时指回模组内容。"
    )


def _find_npc_def(module: Module, npc_id: str) -> dict | None:
    for npc in (module.npcs or []):
        if npc.get("id") == npc_id:
            return npc
    return None


def _find_scene(module: Module, scene_id: str | None) -> dict | None:
    if not scene_id:
        return (module.scenes or [{}])[0] if module.scenes else None
    for s in (module.scenes or []):
        if s.get("id") == scene_id:
            return s
    return None


# 剧情状态解析已下沉到领域层（bgm 等领域服务也要用）；保留原名供既有调用方。
_active_flags = entity_state.active_flags
_resolve_state = entity_state.resolve_state


def _resolve_scene(scenes: list[dict] | None, scene_id: str | None, flags: set[str]) -> dict | None:
    """在已按 flags 解析过状态的场景列表里查当前场景。"""
    scenes = scenes or []
    if not scene_id:
        return scenes[0] if scenes else None
    for s in scenes:
        if s.get("id") == scene_id:
            return s
    return None


def _format_triggers(triggers: list[dict] | None) -> str:
    """把作者设定的剧情触发器渲染成「当 X → 置/清某标志」的指引，供 KP 判断何时发标签。"""
    if not triggers:
        return ""
    lines: list[str] = []
    for t in triggers:
        if not isinstance(t, dict):
            continue
        when = str(t.get("when") or t.get("condition") or "").strip()
        sets = t.get("set_flags") or t.get("flags") or []
        clears = t.get("clear_flags") or []
        if isinstance(sets, str):
            sets = [sets]
        if isinstance(clears, str):
            clears = [clears]
        if not when or not (sets or clears):
            continue
        parts = []
        if sets:
            parts.append("置 " + "、".join(sets))
        if clears:
            parts.append("清 " + "、".join(clears))
        lines.append(f"- 当{when} → {'，'.join(parts)}")
    return "\n".join(lines)


def _format_plot_state(flags: set[str], triggers: list[dict] | None = None) -> str:
    lines: list[str] = []
    if flags:
        lines.append(
            "已激活标志：" + "、".join(sorted(flags))
            + "。场景与 NPC 的当前样貌已据此切换——叙述务必贴合当前状态，不要退回到旧样貌。"
        )
    else:
        lines.append("（暂无特殊剧情标志，各场景/NPC 按其默认状态叙述）")
    guide = _format_triggers(triggers)
    if guide:
        lines.append("剧情推进指引（达成对应条件时按下文规则发 [SET_FLAG]/[CLEAR_FLAG]）：\n" + guide)
    return "\n".join(lines)


def _has_plot_state(module: Module) -> bool:
    """模组是否定义了「随剧情改变」的内容（事件、状态变体或触发器）。"""
    if getattr(module, "events", None):
        return True
    if module.triggers:
        return True
    if scene_kind.event_scenes(module.scenes):
        return True
    if any(s.get("states") for s in (module.scenes or [])):
        return True
    if any(n.get("states") for n in (module.npcs or [])):
        return True
    return False


def _compact_scenes(scenes: list[dict] | None, current_scene_id: str | None) -> str:
    """当前场景保留完整信息，其余保留 id + 标题 + 简述作为正典位置锚点。"""
    if not scenes:
        return "无"
    result = []
    for s in scenes:
        sid = s.get("id", "")
        # 剧情事件不是地点，不进场景清单（另有「剧情事件」小节，带触发条件与状态）
        if scene_kind.scene_kind(s) == scene_kind.EVENT and sid != current_scene_id:
            continue
        if sid == current_scene_id:
            result.append(s)
        else:
            result.append({
                "id": sid,
                "name": s.get("title") or s.get("name", ""),
                "description": s.get("description", "")[:60],
            })
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


# 场景可见性的时间窗：除当前场景外，最近去过的这么多个场景仍留在上下文里。
# `visited_scenes` 只进不出——走过 30 个场景后，30 个场景的 NPC 与线索会全部常驻系统提示，
# 而 KP 此刻只在第 30 个。防剧透的目的早已达到，省 token 的目的却在长局里彻底失效。
# 窗口之外的场景并非一律丢弃：**尚有未了结线索**的场景一律保留（见 _visible_scenes）——
# 玩家随时可能回头追那条线，把它的资料抽走会让 KP 对自己埋过的伏笔失忆。
VISITED_SCENE_WINDOW = 6


def _visible_scenes(session: GameSession, scene_id: str | None, module: Module) -> set[str]:
    """解析本轮该给 KP 看哪些场景的 NPC / 线索资料。

    = 当前场景 + 最近 N 个去过的场景 + 任何还挂着未了结线索的场景。
    """
    nav = session.navigation
    visited = list(nav.visited_scenes if nav else [])
    window = context_preset_values().visited_scene_window
    visible = set(visited[-window:]) if window > 0 else set()
    if scene_id:
        visible.add(scene_id)

    # 未了结 = 线索台账里没记成「已完全掌握」。台账异常时 fail-open 退回全量可见
    # （宁可多给资料，也不能让 KP 突然看不见自己埋过的线索）。
    try:
        ledger = (session.world_state or {}).get("clue_ledger") or {}
        visited_set = set(visited)
        for clue in (module.clues or []):
            loc = clue.get("location")
            if not loc or loc not in visited_set or loc in visible:
                continue
            if (ledger.get(clue.get("id")) or {}).get("status") != "known":
                visible.add(loc)
    except Exception:
        logger.exception("解析未了结线索场景失败，退回全量可见")
        return set(visited) | ({scene_id} if scene_id else set())
    return visible


def _compact_npcs(
    npcs: list[dict] | None,
    only_scene_id: str | None = None,
    hide_secrets: bool = False,
    visible_scene_ids: set[str] | None = None,
) -> str:
    """压缩 NPC 列表。

    ``only_scene_id`` 给定时（开场用）只保留 initial_location 命中起始场景的 NPC，
    把藏在深处的 NPC（如墓室里的尸体）挡在开场之外；``hide_secrets`` 剥掉 secrets。

    ``visible_scene_ids`` 给定时（运行时分层用）只保留 initial_location ∈ 已访问场景、
    或没有固定位置的 NPC，避免把玩家尚未到达区域的 NPC 提前喂给 KP。
    """
    if not npcs:
        return "无"
    result = []
    for n in npcs:
        loc = n.get("initial_location")
        if only_scene_id is not None and loc != only_scene_id:
            continue
        if visible_scene_ids is not None and loc and loc not in visible_scene_ids:
            continue
        item = {
            "id": n.get("id", ""),
            "name": n.get("name", ""),
            "description": (n.get("description") or "")[:100],
            "personality": (n.get("personality") or "")[:60],
        }
        # 性别必须显式给：模型只有名字可依时就得猜，而外文译名在中文里看不出性别
        # （「加布里埃尔·马卡里奥」被叙述成了男人，她其实是维托里奥的妻子）。
        # 出图那条路早就带上了它（module_image_service.npc_portrait_material），
        # 叙事这条一直没有。空值不注入——省 token，也不给模型一个「未知」去发挥。
        if n.get("gender"):
            item["gender"] = n.get("gender")
        if n.get("attributes"):  # CoC 九维：非剧透，供对抗/战斗判断与叙述参考
            item["attributes"] = n.get("attributes")
        if n.get("alive") is False:  # 剧情变体可将 NPC 标记为已死亡
            item["status"] = "已死亡（不可再开口或行动）"
        elif n.get("dormant_until"):  # 绑定在未触发的剧情事件上：蛰伏，不得行动
            item["status"] = (
                f"蛰伏中：待剧情事件「{n['dormant_until']}」触发前，只能潜伏/准备，"
                "不得现身、移动或对调查员采取任何行动，也不要描写它的形貌"
            )
        if n.get("goals"):  # 行为动机：这个 NPC 此刻想干什么，决定它主动做什么而非只会应答
            item["goals"] = n.get("goals")
        if not hide_secrets:
            # 生平含 KP 视角的过往，可能涉剧情 → 与 secrets 同样仅运行时给、开场剥离
            if n.get("background"):
                item["background"] = (n.get("background") or "")[:120]
            item["secrets"] = (n.get("secrets") or "")[:100]
        result.append(item)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")) if result else "无"


def visible_clues(
    clues: list[dict] | None,
    visible_scene_ids: set[str] | None = None,
) -> list[dict]:
    """本轮可给 KP 看的线索原始条目。

    ``visible_scene_ids`` 给定时（运行时分层用）只保留 location ∈ 已访问场景、或没有
    绑定场景的线索，避免把玩家尚未到达区域的线索提前喂给 KP（防中途泄露）。

    线索台账的「全量对账」用的是同一批（见 ``world_memory.format_clue_ledger_section``）：
    两处必须同源，台账才不会列出 KP 在「线索」小节里根本看不到的条目。
    """
    out = []
    for c in clues or []:
        loc = c.get("location")
        if visible_scene_ids is not None and loc and loc not in visible_scene_ids:
            continue
        out.append(c)
    return out


def _compact_clues(
    clues: list[dict] | None,
    visible_scene_ids: set[str] | None = None,
) -> str:
    """压缩线索列表（筛选口径见 ``visible_clues``）。"""
    if not clues:
        return "无"
    result = [
        {
            "id": c.get("id", ""),
            "name": c.get("name", ""),
            "description": (c.get("description") or "")[:80],
            "location": c.get("location", ""),
        }
        for c in visible_clues(clues, visible_scene_ids)
    ]
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")) if result else "无"


# 建卡时生成的六段结构化背景（system_data 键 → 中文标签），与
# ai_character_service.BACKSTORY_LABELS 一致（本地复制，避免 ai 层反向依赖 services 层）。
# 顺序刻意把「性格/信念/特点」放前面：这是队友言行贴合角色的根基。
_PERSONA_SECTIONS = [
    ("personalDescription", "个人描述"),
    ("ideologyBeliefs", "思想/信念"),
    ("traits", "特点"),
    ("significantPeople", "重要之人"),
    ("meaningfulLocations", "意义非凡之地"),
    ("treasuredPossessions", "宝贵之物"),
]


def _format_persona(sd: dict, backstory: str | None) -> str:
    """AI 队友人设全量注入：优先用建卡产出的六段结构化背景，缺失时回退整段 backstory。

    不做截断——性格与信念决定队友「像不像这个人」，截掉它们比省这点 token 代价大得多。
    """
    parts = [
        f"- {label}：{text}"
        for key, label in _PERSONA_SECTIONS
        if (text := str(sd.get(key) or "").strip())
    ]
    if parts:
        return "背景与性格：\n" + "\n".join(parts)
    if backstory and backstory.strip():
        return f"背景：{backstory.strip()}"
    return ""


def _party_member_brief(m: Character) -> str:
    """队伍列表里的一行队友简介：名字（职业，一句特点）。"""
    sd = m.system_data or {}
    trait = str(sd.get("traits") or sd.get("personalDescription") or "").strip()
    if trait:
        trait = re.split(r"[。；;\n]", trait)[0].strip()[:40]
    detail = "，".join(b for b in (str(sd.get("occupation") or "").strip(), trait) if b)
    return f"- 队友：{m.name}" + (f"（{detail}）" if detail else "")


def _format_player_info(char: Character, full_persona: bool = False) -> str:
    lines = [
        f"姓名：{char.name}",
        f"属性：{_format_json_compact(char.base_attributes)}",
        f"技能（非默认值）：{_format_json_compact({k: v for k, v in (char.skills or {}).items() if v > 0})}",
    ]
    sd = char.system_data or {}
    if sd.get("occupation"):
        lines.append(f"职业：{sd['occupation']}")
    if sd.get("age"):
        lines.append(f"年龄：{sd['age']}")
    if sd.get("gender"):
        lines.append(f"性别：{sd['gender']}")
    if sd.get("residence"):
        lines.append(f"住地：{sd['residence']}")
    if sd.get("birthplace"):
        lines.append(f"故乡：{sd['birthplace']}")
    hp = sd.get("hitPoints", {})
    san = sd.get("sanity", {})
    mp = sd.get("magicPoints", {})
    if hp:
        lines.append(f"HP：{hp.get('current', '?')}/{hp.get('max', '?')}")
    if san:
        lines.append(f"SAN：{san.get('current', '?')}/{san.get('max', '?')}")
    if mp:
        lines.append(f"MP：{mp.get('current', '?')}/{mp.get('max', '?')}")
    # 随身物品是权威库存：KP 据此判断「玩家说他掏出 X」到底成不成立。没有这一行，KP 只能对
    # 玩家现编的道具装看不见，玩家于是一路按错误前提往下玩，直到走到门口才发现钥匙从来不在身上。
    # 规则跟着数据一起注入（而不是进静态系统提示）：它只在有角色卡时才有意义，静态手册也已无余量。
    #
    # **武器必须一并列出**：它存在 system_data.weapons，不在 inventory 里（战斗结算从前者读）。
    # 只报 inventory 会让 KP 把角色卡上白纸黑字的撬棍当成玩家现编的东西否掉——比不否更糟。
    carried = [
        f"{it['name']}×{it['qty']}" if int(it.get("qty") or 1) > 1 else str(it["name"])
        for it in (sd.get("inventory") or []) if (it or {}).get("name")
    ] + [
        str(w["name"]) for w in (sd.get("weapons") or []) if (w or {}).get("name")
    ]
    lines.append(
        "随身物品与武器（权威清单，此外一律没有）：" + ("、".join(carried) if carried else "空")
        + "。玩家若把清单外的具体物件当既定事实使用（「我掏出灯塔的备用钥匙」），"
        "**当场用世界一侧的感官事实否掉**（「手在内袋里摸了个空」），否完接着演这一轮其余仍成立的"
        "部分；不许装看不见，也不许出戏纠正或顺着写成真的。职业常识内的随身小物与「打算/设想」"
        "类措辞不算，照常演。"
    )
    # 临时疯狂症状：注入到角色信息，让 KP 叙述与 AI 队友演绎都体现该症状（言行影响）。
    madness = sd.get("madness")
    if madness and char.status == "temporary_insanity":
        note = (
            f"【临时疯狂·{madness.get('label')}】：{madness.get('manifest')}。"
            "叙述其言行必须体现该症状；受影响技能的检定系统已自动加惩罚骰。"
        )
        if madness.get("incapacitated"):
            note += (
                "**该角色此刻无法正常自主行动（系统接管）**：本回合请直接叙述其不受控的疯狂行为"
                "（昏厥倒地 / 尖叫逃窜 / 无差别攻击最近目标等，按症状），不要等其正常宣言、"
                "也不要让其做出清醒的选择。"
            )
        lines.append(note)
    if full_persona:
        # AI 队友自我扮演用：六段结构化人设全量注入（不截断）
        persona = _format_persona(sd, char.backstory)
        if persona:
            lines.append(persona)
    elif char.backstory:
        lines.append(f"背景：{char.backstory[:200]}")
    return "\n".join(lines)


def _events_to_messages(
    events: list[EventLog],
    primary_char_id: str | None = None,
    party_char_ids: set[str] | None = None,
) -> list[dict]:
    """把事件流转成对话消息（见 ``_events_to_messages_indexed``）。"""
    return _events_to_messages_indexed(events, primary_char_id, party_char_ids)[0]


# 能转成对话消息的事件类型（见 _events_to_messages_indexed）。system/ooc（背景导语卡、
# 「抵达某地」提示、生成中断提示等）不进对话，不算「剧情已开始」。
STORY_EVENT_TYPES = frozenset({"narration", "dice", "dialogue", "action"})


def has_story_events(events: list[EventLog] | None) -> bool:
    """事件流里是否已有剧情事件；没有就仍处于开场。

    不能用 ``not events`` 判断开场：开场前就会落库系统事件（模组导语、抵达场景），开场生成
    失败还会再落一条中断提示。那样会把开场误判成「已有历史」，而历史又全被过滤掉，最终发给
    模型的只有 system 消息——Gemini 直接 400（contents is not specified），且每次失败再添
    一条中断提示，永远回不到开场分支。
    """
    return any(e.event_type in STORY_EVENT_TYPES for e in events or ())


def _events_to_messages_indexed(
    events: list[EventLog],
    primary_char_id: str | None = None,
    party_char_ids: set[str] | None = None,
) -> tuple[list[dict], list[int]]:
    """把事件流转成对话消息，并给出每条消息**起始于第几条事件**。

    消息与事件不是一一对应：system/ooc 被跳过，同角色相邻事件会合并成一条。调用方要按
    「放进全文的消息」反推「剩下哪些事件交给兜底摘要」时，必须用这份起点映射，不能拿
    消息条数去切事件列表（曾经这样切，摘要会漏掉或重复一截剧情）。

    ``party_char_ids`` 是玩家方全部角色（含房主角色与 AI 队友）的 id 集合：他们的发言/
    行动都算 user 侧输入，**不会被误判成 KP 自己的 assistant 输出**。所有玩家角色**一视同仁**，
    统一以「[名字]」标注是谁在说/做，无主角特权。``primary_char_id`` 仅用于并入 party。
    """
    party = set(party_char_ids or ())
    if primary_char_id:
        party.add(primary_char_id)

    raw: list[dict] = []
    origin: list[int] = []
    for i, ev in enumerate(events):
        if ev.event_type in ("system", "ooc"):
            continue
        n = len(raw)
        if ev.event_type in ("narration", "dice"):
            raw.append({"role": "assistant", "content": ev.content})
        elif ev.event_type == "dialogue":
            if ev.actor_id and ev.actor_id in party:
                name = ev.actor_name or "队员"
                safe_text = input_guard.sanitize_player_text(ev.content or "")
                raw.append({"role": "user", "content": f"[{name}] “{safe_text}”"})
            elif ev.actor_name:
                raw.append({"role": "assistant", "content": ev.actor_name + "：“" + ev.content + "”"})
            else:
                raw.append({"role": "user", "content": input_guard.sanitize_player_text(ev.content or "")})
        elif ev.event_type == "action":
            safe_text = input_guard.sanitize_player_text(ev.content or "")
            if ev.actor_id and ev.actor_id in party:
                name = ev.actor_name or "队员"
                raw.append({"role": "user", "content": f"[{name} 行动] " + safe_text})
            else:
                raw.append({"role": "user", "content": "[行动] " + safe_text})
        if len(raw) > n:
            origin.append(i)
    merged: list[dict] = []
    starts: list[int] = []
    for msg, i in zip(raw, origin):
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1] = {
                **merged[-1],
                "content": merged[-1]["content"] + "\n" + msg["content"],
            }
        else:
            merged.append(msg)
            starts.append(i)
    return merged, starts


def _format_party_member(char: Character) -> str:
    """玩家角色的统一精简画像（所有玩家角色一视同仁）：姓名 + 职业 + 状态 + 关键技能 + 一句背景。"""
    sd = char.system_data or {}
    parts = [f"- {char.name}"]
    if sd.get("occupation"):
        parts.append(f"（{sd['occupation']}）")
    hp = sd.get("hitPoints", {})
    san = sd.get("sanity", {})
    cond = []
    if hp:
        cond.append(f"HP{hp.get('current', '?')}/{hp.get('max', '?')}")
    if san:
        cond.append(f"SAN{san.get('current', '?')}/{san.get('max', '?')}")
    if cond:
        parts.append("｜" + " ".join(cond))
    top_skills = sorted(
        ((k, v) for k, v in (char.skills or {}).items() if v >= 50),
        key=lambda kv: kv[1],
        reverse=True,
    )[:4]
    if top_skills:
        parts.append("，擅长：" + "、".join(f"{k}{v}" for k, v in top_skills))
    line = "".join(parts)
    if char.backstory:
        line += f"。背景：{char.backstory[:70]}"
    return line


# 手书类型 → 中文标签（未知类型原样透传）
_HANDOUT_KIND_LABEL = {"letter": "信件", "news": "报纸", "diary": "日记", "note": "便条"}


def _format_handout_list(module: Module, session: GameSession) -> str:
    """尚未发放的手书清单行（id｜类型｜标题｜发放条件；**正文绝不进清单**——发放时才展开）。

    已发放的（world_state.handouts_issued）滤掉——它们经线索台账自然呈现；
    全部发完或模组无手书时返回空串（调用方不注入小节）。
    """
    issued = set((session.world_state or {}).get("handouts_issued") or [])
    lines: list[str] = []
    for h in (getattr(module, "handouts", None) or []):
        if not isinstance(h, dict):
            continue
        hid = str(h.get("id") or "").strip()
        if not hid or hid in issued:
            continue
        kind = str(h.get("kind") or "").strip()
        parts = [
            hid,
            _HANDOUT_KIND_LABEL.get(kind, kind or "文书"),
            str(h.get("title") or "").strip() or "（无题）",
            str(h.get("trigger_condition") or "").strip() or "（KP 视剧情裁量）",
        ]
        lines.append("- " + "｜".join(parts))
    return "\n".join(lines)


def _format_module_excerpts(
    excerpts: list[dict], max_chars: int = MODULE_EXCERPT_MAX_CHARS,
) -> str:
    """把检索到的原文片段渲染成摘录小节正文：逐块截断 + 编号平铺。"""
    lines: list[str] = []
    for i, ex in enumerate(excerpts, start=1):
        text = input_guard.sanitize_untrusted_reference((ex.get("text") or "").strip())
        if not text:
            continue
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        lines.append(f"[摘录 {i}] {text}")
    return "\n".join(lines)


def _format_backstage_section(events: list[EventLog]) -> str:
    """KP 上下文的「幕后动态」小节：最近几条幕后推演事件（metadata.kind=backstage）。

    这是「仅 KP 可见」事件的唯一注入出口——玩家侧（历史/搜索/队友/NPC/广播）全部
    过滤。无幕后事件返回空串（向后兼容，不注入）。
    """
    rows = [
        e for e in (events or [])
        if (e.metadata_ or {}).get("kind") == "backstage"
    ][-MAX_BACKSTAGE_IN_CONTEXT:]
    if not rows:
        return ""
    lines = [
        "【幕后动态】（玩家不可见——世界在他们视野之外的演进，仅供你把握局势，"
        "绝不直接复述给玩家）"
    ]
    for e in rows:
        meta = e.metadata_ or {}
        line = f"- {(e.content or '').strip()}"
        flags = [str(f) for f in (meta.get("suggest_flags") or []) if str(f).strip()]
        if flags:
            line += f"（若剧情落实，可考虑推进标志：{'、'.join(flags)}）"
        lines.append(line)
    lines.append(
        "以上幕后事件玩家尚未目睹：绝不在旁白中直接宣告、总结或暗示它们发生过；"
        "只有当玩家到场、调查或与相关 NPC 互动时，才让他们以「结果与痕迹」的方式自然发现。"
        "所列推进标志只是建议，是否 [SET_FLAG] 由你在叙事时机成熟时决定。"
    )
    return "\n".join(lines)


def _format_combat_in_progress(session) -> str:
    """战斗轮**正在进行**时给 KP 的硬约束段；不在战斗中返回空串（不注入，行为不变）。

    战斗期间攻防由引擎逐轮结算、由战斗子代理逐轮叙述；主线 KP 若在此时被叫起来
    （投骰后续写、进场检定续写等），必须知道自己不是在写一段自由叙事——否则它会顺手
    把这场冲突「讲完」：让怪物退走、让队友把人拖开、给一个收尾。而战斗态还立着，
    下一轮引擎照样让那只已经退走的东西扑上来。
    参战方名字取战斗态里的那一份——建参战方时已经过身份遮蔽（玩家还没认出来的东西
    在战斗面板里就叫「不明存在」），这里直接沿用，不会从模组名把真名漏回来。
    """
    combat = combat_service.get_combat(session) or {}
    if not combat.get("active"):
        return ""
    alive = [
        f"{p.get('name') or ''}（HP {p.get('hp')}/{p.get('max_hp')}"
        + (f"，{p.get('status')}" if p.get("status") not in (None, "ok") else "")
        + "）"
        for p in (combat.get("initiative") or [])
    ]
    return (
        "\n\n## 战斗进行中（最高优先级状态约束）\n"
        f"- 本场结构化战斗仍在进行：第 {combat.get('round', 1)} 轮，"
        f"参战方 {'、'.join(alive) or '（见战斗面板）'}。\n"
        "- 攻防的命中、伤害、生死、逃脱**全部由引擎逐轮结算**，每一轮的表现另有专门叙述。\n"
        "- 因此你**绝不能**在本次叙述里：写出任何一方命中/受伤/倒下、写谁把谁拉开或救走、"
        "写敌人退走或放弃、写战斗结束或就此收场、宣布任何胜负。那会和下一轮的实际结算直接打架"
        "——你刚写完它缩回黑暗里，引擎下一条就让它扑上来。\n"
        "- 你在这里只负责当下这一刻的感官与氛围（疼痛、气味、光影、心跳），"
        "并把局面**留在僵持中**，交还给战斗轮继续推进。\n"
    )


def _format_combat_result(result: dict) -> str:
    """把刚结束的战斗/追逐结果摘要拼成注入段，供 KP 续写余波（只给结论，不重放逐轮血肉）。"""
    label = {
        "players_win": "调查员一方获胜", "players_defeated": "调查员一方落败",
        "no_combatants": "战斗以两败/散场收场", "escaped": "成功脱身",
        "caught": "被追上", "fled": "有人逃离",
    }.get(result.get("outcome"), result.get("outcome") or "结束")
    cas = "；".join(f"{c['name']}（{c['status']}）" for c in (result.get("casualties") or [])) or "无"
    hp = "，".join(f"{n} HP {v}" for n, v in (result.get("hp_after") or {}).items())
    return (
        "\n\n## 刚结束的交战（续写余波用，勿重放逐轮细节）\n"
        f"- 结果：{label}，共 {result.get('rounds', 1)} 轮。\n"
        f"- 伤亡/失能：{cas}。\n"
        + (f"- 各方生命：{hp}。\n" if hp else "")
        + "请据此自然承接：交代战斗的直接后果与在场者状态，让幸存者可以继续行动，别再逐招复述打斗过程。"
    )



@dataclass
class _KPFacts:
    """取数阶段的产物：装配一轮 KP 上下文所需的全部「已解析事实」。

    把「取数」与「装配」分开的理由：这两件事的失败形态完全不同。取数错了是**事实错**
    （给了 KP 一份不存在的场景、漏掉一个在场 NPC）；装配错了是**取舍错**（某小节被预算
    裁掉、或不该出现时出现了）。挤在一个函数里时，这两类问题看起来长得一模一样。
    """

    scene_id: str | None
    flags: set[str]
    scenes: list[dict]
    npcs: list[dict]
    current_scene: dict | None
    current_scene_text: str
    is_opening: bool
    player_info: str
    npcs_info: str
    clues_info: str
    clues_for_ledger: list[dict]
    teammates: list[Character]


def _collect_kp_facts(
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[EventLog],
    teammates: list[Character] | None,
    viewer_scene_id: str | None,
) -> _KPFacts:
    """① 取数：把模组/会话解析成「当前样貌」——按 flags 解析场景与 NPC、算可见范围、
    组装玩家侧资料、给当前场景补上连通与地貌。纯读，不触数据库。"""
    scene_id = viewer_scene_id or session.current_scene_id
    # 剧情状态：按已激活 flags 把场景/NPC 解析到「当前样貌」，再喂给 KP（向后兼容：无 states 即原样）。
    flags = _active_flags(session)
    scenes = [_resolve_state(s, flags) for s in (module.scenes or [])]
    # 模组 NPC + 本会话已转正的临场 NPC（会话级卡，不写模组本体）——一并按 flags 解析后喂给 KP。
    all_npc_defs = (module.npcs or []) + world_memory.promoted_npc_cards(session.world_state or {})
    npcs = [_resolve_state(n, flags) for n in all_npc_defs]
    # 事件闸门：绑定在未触发剧情事件上的 NPC 标注蛰伏（KP 与幕后推演同一口径）
    dormant = scene_kind.module_dormant_npcs(module, flags, session.world_state)
    npcs = [
        {**n, "dormant_until": "、".join(scene_kind.event_title(e) for e in dormant[n["id"]])}
        if n.get("id") in dormant and n.get("alive") is not False else n
        for n in npcs
    ]
    current_scene = _resolve_scene(scenes, scene_id, flags)

    teammates = teammates or []
    if teammates:
        # 多人同桌：全部玩家角色一视同仁地平铺成队伍名册，无主角特权。
        party = [player_char] + teammates
        roster = "\n".join(_format_party_member(m) for m in party)
        # 本轮实际发出行动/发言的玩家角色——多人局最易犯的错是「替没行动的玩家也编一套动作」，
        # 明确告知 KP「谁行动了」是杜绝这个的关键（评估从真实会话发现的 no_player_control bug）。
        party_names = [m.name for m in party]
        actors = _acting_player_names(events, party_names)
        actors_line = ""
        if actors:
            silent = [nm for nm in party_names if nm not in actors]
            silent_clause = (
                "本轮**未行动、绝对不可为其落任何笔墨**的是：**" + "、".join(silent) + "**"
                "——不许写他/他们摸/敲/看/走/蹲/凑近/说/想（哪怕只是「" + silent[0]
                + "也侧耳听了听」「" + silent[0] + "调整了下帽檐」这种一笔带过也算替玩家行动）。"
                if silent else
                "名册中**其余玩家角色本轮并未行动**，绝对不许替他们摸/敲/看/走/说/想。"
            )
            actors_line = (
                "\n4. **本轮行动者只有 " + "、".join(actors) + "**——他们的声明已经在界面中完整展示，"
                "不得在 KP 旁白中重演、润色或换词转述；只从声明之后的世界反馈开始写。"
                + silent_clause
                + "给这些沉默角色戏份只能靠环境朝他异动、或 NPC "
                "主动注意他、对他说话，绝不靠替他行动来「给存在感」。\n"
            )
        player_info = (
            f"本场是多人同桌，共 {len(party)} 名玩家角色，**地位完全平等**（由真人或各自的 AI 扮演）。"
            "他们各自说话和行动，发言作为独立消息出现（形如「[名字] …」）。队伍名册：\n"
            + roster
            + "\n\n**多人叙事铁律（违反即严重错误）**：\n"
            "1. **人称——用姓名指代，绝不用「你」称呼单个玩家角色**：本场有多名玩家角色，叙述**必须以"
            "完整姓名（第三人称）**分别指代每一位（如「詹姆斯俯身拉开抽屉」「哈桑竖起耳朵分辨声响」），"
            "**绝对不要用「你」**去指某一个玩家角色——多人局里「你」指代不明，玩家分不清在说谁，这是最常犯的错。"
            "只有面向**全体**的环境/氛围才可用「你们」（如「你们被困在墓中」）。"
            "（本提示别处出现的「你察觉/你意识到」等是**单人写法示例**，多人局一律换成对应角色的姓名。）\n"
            "2. **平等对待所有玩家角色**——没有「主角」一说（名册第一位只是房主、并不更重要）；"
            "戏份要**跨回合**照顾到所有人，但**本轮只叙述实际行动者**（见第 4 条），不靠替人行动来均衡。\n"
            "3. **绝不替任何玩家角色行动或说话**——不写他们的台词、不描述他们的主动行动/姿态/"
            "心理活动、不替他们做决定。他们做什么、说什么全部由他们自己产出，不归你管。"
            + actors_line
            + "你只负责：描述环境与场景、扮演模组 NPC、裁定检定、对全队已做出的行动给出世界的回应。"
        )
        # 队伍分处多地时注入人员分布——NPC 感知边界的结构性提醒（全员同处不注入）。
        distribution = _party_distribution_section(session, party, scenes, npcs)
        if distribution:
            player_info += "\n\n" + distribution
    else:
        # 单人单角色：直接给完整角色卡（只有一名玩家角色，无平等性问题）。
        player_info = _format_player_info(player_char)

    # 开场隔离：开场（无历史事件）时只给起始场景的 NPC、剥掉 secrets，线索完全不给——
    # 防止 KP 拿"待发现"的尸体/笔记/线索现编进开场白。游戏开始后恢复完整资料。
    is_opening = not has_story_events(events)
    clues_for_ledger: list[dict] = []
    if is_opening:
        npcs_info = _compact_npcs(
            npcs, only_scene_id=scene_id, hide_secrets=True,
        )
        clues_info = "（线索是 KP 专属资料，开场绝不涉及；只能在玩家实际调查发现时才出现）"
    else:
        # 运行时分层：只把玩家已到达区域的 NPC / 线索喂给 KP，减少中途泄露未抵达
        # 区域的内容。无固定位置的 NPC / 线索照常给。
        visible_scene_ids = _visible_scenes(session, scene_id, module)
        npcs_info = _compact_npcs(npcs, visible_scene_ids=visible_scene_ids)
        clues_for_ledger = visible_clues(module.clues, visible_scene_ids)
        clues_info = _compact_clues(module.clues, visible_scene_ids=visible_scene_ids)

    # 场景连通：当前场景可直达的邻居（connections 无向闭包）。模组建了图才注入——
    # KP 据此叙述移动（去更远的连通地点须途经），scene_change 的确定性校验也以同一张图为准。
    current_scene_text = _format_json(current_scene) if current_scene else "初始场景"
    if current_scene:
        neighbor_ids = session_service.scene_neighbors(module, scene_id)
        if neighbor_ids:
            by_id = {s.get("id"): s for s in scenes if s.get("id")}
            parts, any_label = [], False
            for n in neighbor_ids:
                ns = by_id.get(n)
                nm = (ns or {}).get("title") or (ns or {}).get("name") or n
                label = hex_map.neighbor_label(current_scene, ns)
                if label:
                    any_label = True
                    parts.append(f"{nm}（{label}）")
                else:
                    parts.append(nm)
            names = "、".join(parts)
            current_scene_text += (
                f"\n【场景连通】由此可直达：{names}。玩家前往更远的连通地点必须叙述途经；"
                "与此不连通的地点无法前往（系统会拒绝这样的 scene_change，别叙述其已抵达）。"
            )
            if any_label:
                current_scene_text += (
                    "括号内为沙盘方位与相对远近——叙述方向、来路、途经时以此为准，保持前后一致。"
                )
        # 场景地貌（沙盘 biome）：给环境描写与出入动线一个确定性锚（无坐标的旧模组自动跳过）。
        biome = hex_map.biome_label(current_scene)
        if biome:
            current_scene_text += f"\n【场景地貌】{biome}——环境细节与出入动线应与地貌相符。"
    return _KPFacts(
        scene_id=scene_id, flags=flags, scenes=scenes, npcs=npcs, current_scene=current_scene, current_scene_text=current_scene_text, is_opening=is_opening, player_info=player_info, npcs_info=npcs_info, clues_info=clues_info, clues_for_ledger=clues_for_ledger, teammates=teammates,
    )


@dataclass
class _SectionCtx:
    """小节生成器共享的入参袋 + 若干「算一次给多处用」的派生量。

    每个小节只从这里取自己要的东西，彼此不知道对方存在——这正是拆成注册表要买到的性质：
    新增一节 = 写一个 ``_sec_*`` 函数 + 在 ``_SECTIONS`` 里加一行，不必读懂另外二十节。
    """

    facts: _KPFacts
    session: GameSession
    module: Module
    player_char: Character
    events: list[EventLog]
    rules_lookup_enabled: bool
    module_lookup_enabled: bool
    recall_enabled: bool
    module_excerpts: list[dict] | None
    rule_excerpts: list[dict] | None
    scene_groups: list[dict] | None
    viewer_scene_id: str | None
    rule_options_block: str

    def __post_init__(self) -> None:
        self._cache: dict[str, str] = {}

    @property
    def has_multi_location(self) -> bool:
        """本子是否真有多个可去的地点——只有一处时广告「建议前往」只会诱导无效指令。"""
        return sum(
            1 for x in self.facts.scenes if (x.get("kind") or "location") == "location"
        ) > 1

    def _memo(self, key: str, make) -> str:
        """世界记忆的三段各被读两次（自身 + mark-seen 的存在性判断），算一次即可。"""
        if key not in self._cache:
            self._cache[key] = make() or ""
        return self._cache[key]

    def clue_ledger_text(self) -> str:
        def make() -> str:
            clue_names = {
                c.get("id"): c.get("name") for c in (self.module.clues or []) if c.get("id")
            }
            char_names = {self.player_char.id: self.player_char.name}
            char_names.update({t.id: t.name for t in self.facts.teammates})
            return world_memory.format_clue_ledger_section(
                self.session.world_state or {}, clue_names, char_names,
                visible_clues=self.facts.clues_for_ledger,
            )
        return self._memo("clue_ledger", make)

    def scene_events_text(self) -> str:
        def make() -> str:
            led = self.session.ledger
            seen = led.scene_events_seen if led else {}
            return world_memory.format_scene_events_section(seen, self.facts.current_scene)
        return self._memo("scene_events", make)


# ── 各小节的生成器：返回小节正文，返回 None/"" 即「本轮不注入」──────────────
#
# 命名一律 _sec_<注册名>。函数体里不要出现 tier——那属于「排在哪」，
# 是装配策略，写在下面的注册表里；小节自己只回答「这一轮有没有内容要说」。

def _sec_identity(c: _SectionCtx) -> str:
    return KP_IDENTITY_SECTION.format(rule_system=c.module.rule_system.upper())


def _sec_manual(c: _SectionCtx) -> str:
    return KP_MANUAL_SECTION


def _sec_narrative_style(c: _SectionCtx) -> str | None:
    """文风（玩家指定）：本局 > 模组默认 > 不指定。"""
    style_prompt = style_presets.narrative_style_prompt(
        getattr(c.session, "narrative_style", ""),
        getattr(c.module, "default_narrative_style", ""),
    )
    return NARRATIVE_STYLE_SECTION.format(style=style_prompt) if style_prompt else None


def _sec_village_rules(c: _SectionCtx) -> str | None:
    """村规与桌面约定（调用方经 rule_options_service.context_block 备好）。

    全默认且没写约定时调用方给的是空串，一个 token 也不多花。
    """
    return c.rule_options_block or None


def _sec_travel_suggest(c: _SectionCtx) -> str | None:
    return TRAVEL_SUGGEST_INSTRUCTION if c.has_multi_location else None


def _sec_set_mood_ad(c: _SectionCtx) -> str | None:
    return SET_MOOD_INSTRUCTION


def _sec_bgm_current(c: _SectionCtx) -> str | None:
    """当前配乐氛围一行：让 KP 知道此刻放的是什么，别去「换」成它本来就在放的那首。"""
    if c.facts.is_opening:
        return None
    sid = c.viewer_scene_id or c.session.current_scene_id
    if not sid:
        return None
    mood = bgm.scene_mood(c.module, c.session, sid)
    return f"\n\n当前配乐氛围：{mood}（{bgm.MOODS.get(mood, mood)}）。"


def _sec_rule_lookup_ad(c: _SectionCtx) -> str | None:
    return RULE_LOOKUP_INSTRUCTION if c.rules_lookup_enabled else None


def _sec_module_lookup_ad(c: _SectionCtx) -> str | None:
    return MODULE_LOOKUP_INSTRUCTION if c.module_lookup_enabled else None


def _sec_recall_ad(c: _SectionCtx) -> str | None:
    """只在**确实已经有剧情被浓缩掉**时才广告回想能力：局刚开始时全部历史都还逐字躺在
    上下文里，广告了只会诱导 KP 去查它眼前就有的东西。"""
    return RECALL_HISTORY_INSTRUCTION if c.recall_enabled else None


def _sec_plot_flag_ad(c: _SectionCtx) -> str | None:
    return PLOT_FLAG_INSTRUCTION if (not c.facts.is_opening and _has_plot_state(c.module)) else None


def _sec_module_data(c: _SectionCtx) -> str:
    f = c.facts
    # content_warning 是**桌面信息**（给真人玩家看的内容提示），不是世界内的叙事素材；
    # 它绝不能进 KP 的朗读上下文，否则模型会把「请确认同桌能接受」写进旁白（超游）。
    world_setting = {
        k: v for k, v in (c.module.world_setting or {}).items()
        if k not in ("content_warning", "opening_beats")
    }
    return KP_MODULE_DATA_SECTION.format(
        module_title=c.module.title,
        module_description=c.module.description,
        world_setting=_format_json_compact(world_setting),
        scenes_info=_compact_scenes(f.scenes, f.scene_id),
        current_scene=f.current_scene_text,
        plot_state=_format_plot_state(f.flags, c.module.triggers),
        npcs_info=f.npcs_info,
        clues_info=f.clues_info,
        player_info=f.player_info,
    )


def _sec_truth(c: _SectionCtx) -> str | None:
    """幕后真相（守秘人专属）：模组解析出的全局真相，KP 据此裁定与铺垫（带守密措辞）。"""
    truth = (getattr(c.module, "truth", "") or "").strip()
    return TRUTH_SECTION.format(truth=truth) if truth else None


def _flow_state(module: Module, session: GameSession, flags: set[str], *, is_opening: bool):
    """构造条件求值所需的世界状态快照。"""
    ws = getattr(session, "world_state", None) or {}
    ledger = ws.get("clue_ledger") or {}
    clues = {
        str(k) for k, v in ledger.items()
        if isinstance(v, dict) and str(v.get("status") or "") in ("known", "hint")
    }
    nav = getattr(session, "navigation", None)
    visited = getattr(nav, "visited_scenes", None) or []
    return module_flow.FlowState(
        flags={str(k): True for k in flags},
        at=str(getattr(session, "current_scene_id", "") or ""),
        visited=frozenset(str(x) for x in visited),
        clues=frozenset(clues),
        items={},
        phase="opening" if is_opening else "scene",
        seen=frozenset(str(x) for x in (ws.get("flow_seen") or []) if x),
    )


def _format_plot_events(
    module: Module, session: GameSession, flags: set[str], *, is_opening: bool = False,
) -> str:
    """剧情事件（v3）：条件可判定、效果可执行。列出状态、条件与效果，并教 KP 发 [BEAT]."""
    events = module_flow.normalize_events(
        getattr(module, "events", None), getattr(module, "scenes", None),
    )
    if not events:
        return ""
    state = _flow_state(module, session, flags, is_opening=is_opening)
    eligible, undecided = module_flow.eligible_events(events, state)
    eligible_ids = {str(e.get("id")) for e in eligible}
    undecided_ids = {str(e.get("id")) for e in undecided}
    npc_names = {
        str(n.get("id")): n.get("name") or n.get("id")
        for n in (module.npcs or []) if isinstance(n, dict) and n.get("id")
    }
    # 旧模组的事件场景用 flags 表示「已触发」；v3 事件用 flow_seen。两者都要认。
    legacy_events = {
        str(s.get("id")): s for s in (module.scenes or [])
        if isinstance(s, dict) and str(s.get("kind") or "").lower() == "event"
    }
    # 必经登场桥段：让仍蛰伏的 NPC 现身的事件——被跳过，这个 NPC 就再也不会出场
    dormant = scene_kind.module_dormant_npcs(module, flags, session.world_state)
    entrance_npcs: dict[str, list[str]] = {}
    for nid, evs in dormant.items():
        for dev in evs:
            entrance_npcs.setdefault(str(dev.get("id") or ""), []).append(nid)
    lines = ["【剧情事件】（KP 专属——按条件触发的剧情段落，不是地点，不可前往）"]
    for ev in events:
        eid = str(ev.get("id") or "")
        if not eid:
            continue
        legacy = legacy_events.get(eid)
        legacy_done = bool(legacy and scene_kind.event_triggered(legacy, flags))
        if ev.get("once", True) and (eid in state.seen or legacy_done):
            lines.append(f"- [已触发]「{ev.get('title') or eid}」：本局已演过，绝不重演。")
            continue
        title = str(ev.get("title") or eid)
        when_text = str((ev.get("when") or {}).get("text") or "").strip() or "见描述"
        brief = "；".join(
            module_flow.effect_brief(e) for e in (ev.get("effects") or [])
        ) or "（无机械效果，由你演出）"
        who = "、".join(npc_names.get(n, n) for n in (ev.get("npcs") or []))
        if eid in eligible_ids:
            tag = "可触发"
            tail = f"条件已满足；叙述它发生的那一轮，在本段最后一行发 [BEAT: {eid}]，系统会按效果结算。"
        elif eid in undecided_ids:
            tag = "待触发"
            tail = f"条件由你按叙事判断；确已发生时，在本段最后一行发 [BEAT: {eid}]。"
        else:
            tag = "未满足"
            tail = "条件未满足前不要抢跑。"
        line = f"- [{tag}]「{title}」——条件：{when_text}；效果：{brief}"
        if who:
            line += f"；涉及：{who}"
        line += "。" + tail
        if eid in entrance_npcs and tag != "未满足":
            line += (
                "**必经登场桥段**：" + "、".join(npc_names.get(n, n) for n in entrance_npcs[eid])
                + " 只能靠它登场——玩家离开此地之前必须让它发生（玩家没照条件里的方式行动，"
                "也要顺着他此刻的举动把桥段引出来），否则系统会拦下场景切换。"
            )
        lines.append(line)
    # 大地图/旅行离开时跳过的登场桥段：位置已到新场景，事件的 at 不再匹配，
    # 不提醒的话 KP 永远看不到它——记一笔，提示可以补演。
    missed = [
        m for m in (session.world_state or {}).get("flow_leave_missed") or []
        if isinstance(m, dict) and m.get("event_id")
        and str(m["event_id"]) not in state.seen
    ]
    if missed:
        items = "；".join(
            f"「{m.get('title') or m['event_id']}」（原在 {m.get('from') or '原地点'}）"
            f"→ [BEAT: {m['event_id']}]"
            for m in missed[:6]
        )
        lines.append(
            "【离开时遗漏的登场桥段】" + items + "。玩家已用大地图/旅行离开事件地点，"
            "桥段还没演；若此刻仍能顺势引出（让 NPC 追上来、在下一处现身等），演完并发对应 BEAT；"
            "若确定不再成立可忽略，但这些 NPC 不会自动出场。"
        )
    lines.append(
        "未满足的事件：绝不叙述、不暗示它已经发生，涉及的 NPC 保持蛰伏。"
        "触发时用 [BEAT: 事件id]——不要自己把传送、扣 SAN、置标志写进旁白，"
        "那些由系统按事件效果确定性执行。"
    )
    return "\n".join(lines)


def _sec_plot_events(c: _SectionCtx) -> str | None:
    text = _format_plot_events(
        c.module, c.session, c.facts.flags, is_opening=c.facts.is_opening,
    )
    return "\n\n" + text if text else None


def _sec_party_location(c: _SectionCtx) -> str | None:
    """队伍位置：**每轮无条件全量渲染**（开场除外，那时还没人动过）。

    权重给得高——它是「这一轮该演谁、演在哪」的前提，被裁掉的话 KP 又只能从对话历史里
    猜分头（那正是《鬼屋》那次故障的形态）。
    """
    if c.facts.is_opening or not c.scene_groups:
        return None
    groups = c.scene_groups
    lines = "\n".join(
        f"- {g.get('label') or '未知地点'}：{'、'.join(g.get('members') or []) or '（无人）'}"
        for g in groups
    )
    if len(groups) >= 2:
        focus = next(
            (g.get("label") for g in groups if g.get("scene_id") == c.viewer_scene_id),
            groups[0].get("label") or "",
        )
        note = PARTY_SPLIT_NOTE.format(focus=focus)
    else:
        note = PARTY_TOGETHER_NOTE
    return PARTY_LOCATION_SECTION.format(lines=lines, note=note)


def _sec_blocked_paths(c: _SectionCtx) -> str | None:
    if not c.has_multi_location:
        return None
    blocked = world_memory.blocked_scenes(c.session.world_state or {})
    if not blocked:
        return None
    by_id = {x.get("id"): x for x in c.facts.scenes if x.get("id")}
    items = "；".join(
        f"{(by_id.get(sid) or {}).get('title') or (by_id.get(sid) or {}).get('name') or sid}"
        f"（{why or '未说明'}）"
        for sid, why in blocked.items()
    )
    return BLOCKED_PATHS_SECTION.format(blocked_list=items)


def _sec_module_excerpts(c: _SectionCtx) -> str | None:
    """模组原文摘录（被动注入）：调用方检索好才有，独立小节、带泄密警示措辞。"""
    if not c.module_excerpts:
        return None
    body = _format_module_excerpts(c.module_excerpts)
    return MODULE_EXCERPT_SECTION.format(excerpts=body) if body else None


def _sec_rule_excerpts(c: _SectionCtx) -> str | None:
    """规则要点（被动注入）：调用方按本轮回合类型检索好的规则书片段，裁定时优先遵此执行。"""
    if not c.rule_excerpts:
        return None
    body = _format_module_excerpts(c.rule_excerpts, max_chars=RULE_EXCERPT_MAX_CHARS)
    return RULE_EXCERPT_SECTION.format(excerpts=body) if body else None


def _sec_combat_result(c: _SectionCtx) -> str | None:
    """刚结束的战斗/追逐结果摘要，供 KP 续写余波（读一次后由生成流程清除）。"""
    result = (c.session.world_state or {}).get("combat_result")
    return _format_combat_result(result) if result else None


def _sec_combat_active(c: _SectionCtx) -> str | None:
    """**正在进行**的战斗：不给的话主线 KP 会按自由叙事的惯性把冲突就地收尾，
    而战斗轮仍在推进——叙事与机制当场对撞。"""
    return _format_combat_in_progress(c.session) or None


def _sec_handouts(c: _SectionCtx) -> str | None:
    """手书清单：广告 [HANDOUT] 发放能力（正文不进上下文，发放时才展开成卡片）。"""
    if c.facts.is_opening:
        return None
    handout_list = _format_handout_list(c.module, c.session)
    return HANDOUT_INSTRUCTION.format(handout_list=handout_list) if handout_list else None


def _sec_clue_ledger(c: _SectionCtx) -> str | None:
    """线索台账：已 known/partial 的线索清单 + 「未列出的一律视为未发现」的硬指示。

    缺了它 KP 会重复安排已发现线索的发现桥段，玩家直接可感。
    """
    if c.facts.is_opening:
        return None
    text = c.clue_ledger_text()
    return "\n\n" + text if text else None


def _sec_plot_threads(c: _SectionCtx) -> str | None:
    """剧情线台账：未了结的决定/承诺/悬念/待办（KP 专属）。

    滚动摘要把它们压成散文后最容易被概括掉；台账逐条外置，每轮注入，压缩丢不掉。
    """
    if c.facts.is_opening:
        return None
    text = plot_threads.format_threads_section(c.session.world_state or {})
    return "\n\n" + text if text else None


def _sec_scene_events(c: _SectionCtx) -> str | None:
    """当前场景机制点进度：events 逐条标已发生/未发生。

    丢了 KP 就会把「被手拖进屋」这类一次性桥段照着场景 JSON 重演一遍，玩家直接可感。
    """
    if c.facts.is_opening:
        return None
    text = c.scene_events_text()
    return "\n\n" + text if text else None


def _sec_mark_seen(c: _SectionCtx) -> str | None:
    """记账指令：两张清单至少有一张在场时才广告——没有清单可标，说明也没意义。"""
    if c.facts.is_opening:
        return None
    if not (c.clue_ledger_text() or c.scene_events_text()):
        return None
    return MARK_SEEN_INSTRUCTION


def _sec_npc_memory(c: _SectionCtx) -> str | None:
    """NPC 记忆：各 NPC 的态度/承诺/谎言/最近互动，保证 NPC 言行跨回合一致。"""
    if c.facts.is_opening:
        return None
    text = world_memory.format_npc_memory_section(c.session.world_state or {}, c.facts.npcs)
    return "\n\n" + text if text else None


def _sec_backstage(c: _SectionCtx) -> str | None:
    """幕后动态（Backstage Clock）：最近几条幕后推演事件注入 KP 专属小节。"""
    if c.facts.is_opening:
        return None
    text = _format_backstage_section(c.events)
    return "\n\n" + text if text else None


def _sec_improvised_npcs(c: _SectionCtx) -> str | None:
    """临场角色名单：让 KP 每回合都看得见谁是龙套，据「临场角色纪律」保持其边缘。"""
    if c.facts.is_opening:
        return None
    text = _improvised_npc_section(c.session)
    return "\n\n" + text if text else None


class _Section(NamedTuple):
    """一条小节注册项：``(注册名, 缓存档位, 生成器, 是否 fail-open)``。

    ``tier`` 决定排在哪一块（静态 → 半静态 → 易变），属于装配策略，刻意留在注册表里
    而不是生成器体内。
    """

    name: str
    tier: int
    build: Callable[["_SectionCtx"], str | None]
    fail_open: bool = False


# 注册表顺序 = 实际装配顺序 = 缓存稳定性顺序，**不是**阅读顺序：
# 静态段整场逐字不变，是 prompt caching 命中的主体；任何易变内容混进去都会让它后面的
# 全部前缀失效。新增小节前先想清它属于哪一档。
_SECTIONS: tuple[_Section, ...] = (
    # ── 静态：整场逐字不变（约 1.5 万估算 token，缓存命中的主体）──
    _Section("identity",          SYS_TIER_STATIC, _sec_identity),
    _Section("manual",            SYS_TIER_STATIC, _sec_manual),
    # 文风与村规紧跟手册是有意的——段内那句「上文的叙事纪律优先级更高」要指得着手册。
    _Section("narrative-style",   SYS_TIER_STATIC, _sec_narrative_style),
    _Section("village-rules",     SYS_TIER_STATIC, _sec_village_rules),
    # 能力广告：是否广告取决于本场配置（有无规则书 / 索引 / 多地点），会话内恒定。
    _Section("travel-suggest",    SYS_TIER_STATIC, _sec_travel_suggest),
    _Section("rule-lookup-ad",    SYS_TIER_STATIC, _sec_rule_lookup_ad),
    _Section("module-lookup-ad",  SYS_TIER_STATIC, _sec_module_lookup_ad),
    _Section("recall-ad",         SYS_TIER_STATIC, _sec_recall_ad),
    _Section("plot-flag-ad",      SYS_TIER_STATIC, _sec_plot_flag_ad),
    _Section("set-mood-ad",       SYS_TIER_STATIC, _sec_set_mood_ad),
    # ── 半静态：模组数据随已访问场景/剧情推进而变，同一轮内稳定 ──
    _Section("module-data",       SYS_TIER_SEMI, _sec_module_data),
    _Section("truth",             SYS_TIER_SEMI, _sec_truth),
    _Section("plot-events",       SYS_TIER_SEMI, _sec_plot_events),
    # ── 易变：每轮都可能变，排在最后，不污染上面两块的缓存前缀 ──
    # 注意：**这里的先后就是最终拼接的先后**（_assemble_system 按 tier 分组后按本表顺序
    # 直接 join），调换会改变 KP 读到的顺序。
    _Section("party-location",    SYS_TIER_VOLATILE, _sec_party_location),
    _Section("blocked-paths",     SYS_TIER_VOLATILE, _sec_blocked_paths),
    _Section("module-excerpts",   SYS_TIER_VOLATILE, _sec_module_excerpts),
    _Section("rule-excerpts",     SYS_TIER_VOLATILE, _sec_rule_excerpts),
    _Section("combat-result",     SYS_TIER_VOLATILE, _sec_combat_result),
    _Section("combat-active",     SYS_TIER_VOLATILE, _sec_combat_active),
    _Section("handouts",          SYS_TIER_VOLATILE, _sec_handouts,        True),
    _Section("clue-ledger",       SYS_TIER_VOLATILE, _sec_clue_ledger,     True),
    _Section("scene-events",      SYS_TIER_VOLATILE, _sec_scene_events,    True),
    _Section("plot-threads",      SYS_TIER_VOLATILE, _sec_plot_threads,    True),
    _Section("mark-seen",         SYS_TIER_VOLATILE, _sec_mark_seen,       True),
    _Section("npc-memory",        SYS_TIER_VOLATILE, _sec_npc_memory,      True),
    _Section("backstage",         SYS_TIER_VOLATILE, _sec_backstage,       True),
    _Section("improvised-npcs",   SYS_TIER_VOLATILE, _sec_improvised_npcs, True),
    _Section("bgm-current",       SYS_TIER_VOLATILE, _sec_bgm_current,     True),
)


def _build_system_segments(
    facts: _KPFacts,
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[EventLog],
    *,
    rules_lookup_enabled: bool,
    viewer_scene_id: str | None,
    module_excerpts: list[dict] | None,
    module_lookup_enabled: bool,
    rule_excerpts: list[dict] | None,
    recall_enabled: bool,
    scene_groups: list[dict] | None,
    rule_options_block: str,
) -> list[_Seg]:
    """② 装配：遍历 ``_SECTIONS`` 注册表，把有内容的小节排进 segs。

    ``fail_open=True`` 的小节由这里统一兜异常——它们都是「增强件」，格式化炸了只该退化为
    没有该小节，绝不能阻塞出牌。**兜异常的粒度是每节一个**：此前世界记忆那四节共用一个
    try/except，线索台账格式化一抛异常会连坐 scene-events 与 npc-memory 一起消失。
    按 §4.8「静默的缺席无法与本来就没有区分」，这种连坐正是最该避免的形态。
    """
    ctx = _SectionCtx(
        facts=facts, session=session, module=module, player_char=player_char, events=events,
        rules_lookup_enabled=rules_lookup_enabled,
        module_lookup_enabled=module_lookup_enabled,
        recall_enabled=recall_enabled,
        module_excerpts=module_excerpts, rule_excerpts=rule_excerpts,
        scene_groups=scene_groups, viewer_scene_id=viewer_scene_id,
        rule_options_block=rule_options_block,
    )
    segs: list[_Seg] = []
    for spec in _SECTIONS:
        try:
            text = spec.build(ctx)
        except Exception:
            if not spec.fail_open:
                raise
            logger.exception("小节 %s 注入 KP 上下文失败（忽略）", spec.name)
            continue
        if text:
            segs.append(_Seg(text, spec.tier, spec.name))
    return segs



def _assemble_kp_messages(
    facts: _KPFacts,
    segs: list[_Seg],
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[EventLog],
    context_budget: int | None,
) -> list[dict]:
    """③ 消息组装：系统段落 → 一条 system 消息（附 prompt-cache 分块），再把事件流按
    预算铺成对话消息，并插入回合交接、导演微调等临场提示。"""
    teammates = facts.teammates
    party_char_ids = {player_char.id} | {t.id for t in teammates}
    # 装配：全部段落都给，不按预算丢段（见 SYSTEM_TOKENS_ESTIMATE 的说明）。
    #
    # 系统提示仍是**一条** system 消息，`content` 是完整正文（下游一切读取口径不变）；
    # 分块结果另挂在 CACHE_BLOCKS_KEY 上，供支持 prompt caching 的 provider 拆成
    # system blocks 并在稳定块末尾打断点。不认这个键的 provider 直接用 content 即可，
    # 行为与放宽前完全一致。**provider 必须在发请求前剔除该键**（见 _strip_cache_blocks）。
    sys_blocks, system_tokens = _assemble_system(segs)
    # 预算口径不变：system_tokens 仍是三档之和，挪到尾部的快照照样占事件区的预算。
    volatile_tail = settings.kp_volatile_tail
    head_blocks = sys_blocks[:2] if volatile_tail else sys_blocks
    messages = [{
        "role": "system",
        "content": "".join(head_blocks),
        CACHE_BLOCKS_KEY: [b for b in head_blocks if b],
    }]
    snapshot = sys_blocks[2] if volatile_tail else ""

    if facts.is_opening:
        ws = module.world_setting or {}

        # 开场（形式 A）：世界观导入 → 角色亮相 → 踏入起始场景，揉成一段连贯自然的开场白。
        # 前两件按模组数据/在场队伍动态出现，落点恒为 KP_OPENING_PROMPT（场景钩子）。
        # 注意：这些只是「开场白要涵盖的内容」，绝不能在叙述里出现编号或小标题（不着痕迹地融为一体）。
        beats: list[str] = []
        # v3 开场事件：world.opening_beats 指定的导入段落必须先演，再落到起始场景。
        # 这些事件的效果（SAN、传送）由 [BEAT] 协议执行，不靠模型记。
        opening_ids = [str(x) for x in (ws.get("opening_beats") or []) if str(x).strip()]
        if opening_ids:
            flow_events = module_flow.normalize_events(
                getattr(module, "events", None), getattr(module, "scenes", None),
            )
            by_id = {str(e.get("id")): e for e in flow_events}
            for oid in opening_ids:
                ev = by_id.get(oid)
                if not ev:
                    continue
                brief = "；".join(
                    module_flow.effect_brief(e) for e in (ev.get("effects") or [])
                ) or "（纯演出）"
                cond = str((ev.get("when") or {}).get("text") or "").strip()
                beats.append(
                    f"先演出开场事件「{ev.get('title') or oid}」"
                    + (f"（{cond}）" if cond else "")
                    + f"，效果：{brief}；演完在段末发 [BEAT: {oid}]"
                )
        intro = ws.get("intro")
        if intro and str(intro).strip():
            beats.append(
                "用下面这段把全桌带入故事的世界观与基调（可润色营造氛围，但严守无剧透，"
                "绝不提及任何需在游戏中被发现的线索/真相/NPC 秘密）：\n" + str(intro).strip()
            )
        if teammates:
            beats.append(
                f"让在场的 {len(teammates) + 1} 名地位完全平等的玩家角色逐一登场亮相、点出各自"
                "为人所见的公开身份并邀请自我介绍（没有「主角」，不要只对着某一人，"
                "更绝不替任何玩家描写其动作、姿态、心理或台词）"
            )

        if beats:
            opening = (
                "游戏即将开始。请朗读一段**连贯自然**的开场白，把下面几件事不着痕迹地融成一个整体——"
                "像电影开场般顺滑过渡，**不要分点、不要出现编号或「第一/第二」「世界观导入」之类小标题**，"
                "也不要剧透；**绝不写任何面向玩家的元叙事**——不写内容提示、不写「这个模组包含什么」、"
                "不写「请确认同桌能接受」，也不对玩家说话；那些属于桌面信息，永远不进旁白：\n"
                + "；\n".join(beats)
                + "。\n最后自然落到眼前的起始场景——\n"
                + KP_OPENING_PROMPT
            )
        else:
            opening = KP_OPENING_PROMPT

        player_brief = ws.get("player_brief")
        if player_brief and str(player_brief).strip():
            opening += (
                "\n\n【玩家已知背景（player_brief）——开场唯一可作为「玩家已经知道」的钩子】\n"
                + str(player_brief).strip()
                + "\n（除此之外，玩家此刻一无所知；不要把这段之外的任何信息当成玩家已知。）"
            )
        messages.append({"role": "user", "content": opening})
        _insert_kp_snapshot(messages, snapshot)
    else:
        # 组装预算：调用方显式传入优先；否则按当前激活模型窗口自适应（≤64K 回落下限）。
        # 再乘以本会话的在线校准系数——启发式估算相对真实 BPE 有系统性偏差，不校准就等于
        # 白扔掉近一半可用窗口（见 update_budget_scale）。
        budget = effective_context_budget(session.world_state or {}, context_budget)
        event_budget = budget - system_tokens - RESERVE_FOR_OUTPUT - RESERVE_FOR_TOOLS

        # 滚动剧情摘要：已被浓缩进 world_state.story_summary 的老事件（seq ≤ 游标）不再逐条进
        # 上下文，只保留这份持久摘要；游标之后的事件照常按预算给全文，仍超预算的再兜底即时摘要。
        # 游标默认 0（无摘要）→ recent_pool 即全部事件，与旧行为一致（向后兼容）。
        ws = session.world_state or {}
        cursor = ws.get("story_summary_seq") or 0
        # 分层章节按序拼成完整梗概（兼容旧的单串存档，见 world_memory.story_chapters）。
        persist_summary = world_memory.story_summary_text(ws)
        recent_pool = [e for e in events if (e.sequence_num or 0) > cursor]

        all_msgs, msg_starts = _events_to_messages_indexed(
            recent_pool, primary_char_id=player_char.id, party_char_ids=party_char_ids,
        )

        preset = context_preset_values()
        min_recent = preset.min_recent_events
        if len(all_msgs) <= min_recent:
            recent_msgs = all_msgs
            older_summary = ""
        else:
            recent_msgs = all_msgs[-min_recent:]
            recent_tokens = sum(_estimate_tokens(m["content"]) for m in recent_msgs)

            remaining = event_budget - recent_tokens
            while remaining > 0 and len(recent_msgs) < len(all_msgs):
                next_idx = len(all_msgs) - len(recent_msgs) - 1
                next_msg = all_msgs[next_idx]
                msg_tokens = _estimate_tokens(next_msg["content"])
                if remaining - msg_tokens < 0 and len(recent_msgs) >= min_recent:
                    break
                recent_msgs.insert(0, next_msg)
                remaining -= msg_tokens

            if len(recent_msgs) < len(all_msgs):
                # 第一条放进全文的消息起始于哪条事件，它之前的事件才交给兜底摘要
                older_events = recent_pool[:msg_starts[len(all_msgs) - len(recent_msgs)]]
                older_summary = _summarize_old_events(older_events, max_tokens=min(preset.max_summary_tokens, max(remaining, 500)))
            else:
                older_summary = ""

        summary = "\n".join(s for s in (persist_summary, older_summary) if s)
        if summary:
            messages.append({
                "role": "system",
                "content": "[之前发生的剧情摘要]\n" + summary,
            })
        messages.extend(recent_msgs)
        # 先插快照再插回合交接：交接提示要紧贴玩家消息，快照排在它们前面。
        _insert_kp_snapshot(messages, snapshot)
        # 事件正文可以因滚动摘要被裁剪，但回合边界必须从完整事件流计算，不能把上一轮输入
        # 误判成“本轮已展示”或反过来漏掉当前回合的玩家消息。
        handoff = _format_turn_handoff(events, party_char_ids)
        if handoff:
            # 放在最后一条玩家消息之前，使模型先读清“这段已展示”，再看到原始事件正文。
            # 若末尾不是玩家消息（例如系统骰点），则追加在末尾作为最终生成边界。
            if messages and messages[-1]["role"] == "user":
                messages.insert(-1, {"role": "system", "content": handoff})
            else:
                messages.append({"role": "system", "content": handoff})
        # 这条提醒只该说一件事：**别把台词省掉**。它一度还规定「用中文双引号包裹写进正文」
        # ——那是 say() 工具出现之前的写法，两边并存之后就成了每轮贴在玩家输入前的反向指令：
        # 工具要求台词走 say()，它要求台词写进旁白。模型照着写一次，那条旁白就作为 assistant
        # 消息回灌进下一轮，自我模仿把违规率越滚越高（闇暗山存档实测：前期 say 17:漏 8，
        # 后期反转成 6:11）。故只保留「不许省略台词」，出口一律指回 say()/[SAY]。
        # 快照不算历史：有没有它都不该改变「历史够不够长、要不要提醒」的判断。
        if len(messages) - bool(snapshot) >= 3 and messages[-1]["role"] == "user":
            messages.insert(-1, {
                "role": "system",
                "content": (
                    "[格式提醒] NPC 开口就要给出完整台词，"
                    "不要只描述其声音、语气或动作而省略台词内容。"
                    "台词一律走对话出口（say 工具，或未启用工具时的 [SAY] 标记），"
                    "**不要把台词写进叙述文本**——写进正文的引号不会成为对话气泡。"
                ),
            })

        # 反 tic 反馈环：往轮旁白作为 assistant 消息回灌，模型极易把自己的「不是X，是Y」对比句
        # 当成既定文风并放大（越滚越多）。测最近历史该句式密度，超阈值就在最终玩家输入前插一条
        # 强指令，明说这是待纠正的坏习惯、非既定文风——只在真滥用时施压，不滥用不打扰。
        from app.ai.turn_validator import (
            EM_DASH_PER_KILO, SIMILE_PER_KILO, catalog_hits, count_antithesis, count_vague,
            em_dash_density, simile_density,
        )

        # 量的是 KP 自己写出来的全部文字：旁白 + NPC 台词。台词单独落成 dialogue 事件，
        # 而破折号在台词里比在旁白里还密（本机 10.8 vs 6.1/千字），只量旁白会漏掉一半。
        # 队友/玩家的台词不是 KP 写的：他们的事件 actor_id 是队伍里的角色 id，NPC 的为空。
        recent_narration = "\n".join(
            e.content or "" for e in recent_pool
            if e.event_type == "narration"
            or (e.event_type == "dialogue" and e.actor_id not in party_char_ids)
        )
        notes: list[str] = []
        tic_count = count_antithesis(recent_narration)
        if tic_count >= ANTITHESIS_NUDGE_THRESHOLD:
            notes.append(
                f"前文你已用了约 {tic_count} 处「不是……，（而）是……」式的否定对比句。"
                "这是你自己滚出来的坏习惯，不是本故事的既定文风，须立刻纠正："
                "本轮起禁用该结构及其变体（「不是A是B」「与其说A不如说B」「这不是A，这是B」），"
                "改用直陈句，多给具体的感官与动作细节让读者自行体会，句子长短交错，别通篇对仗。"
            )
        # 破折号同理，只是判据是密度不是次数——它有正当用法（语气中断、插入语），
        # 按次数卡会误伤，按密度才分得出「用了」和「用滥了」。
        dash = em_dash_density(recent_narration)
        if dash >= EM_DASH_PER_KILO:
            notes.append(
                f"前文旁白平均每千字用了约 {dash:.1f} 个破折号（人写的文本不到 1 个），多数是「追加一句解释」的用法"
                "（「他张了张嘴——作为乘务员，他认得出那块面板」）。这同样是写顺手带出来的"
                "口头禅：本轮起把要补充的信息编进句子本身，或者另起一句写完整，"
                "破折号只留给真正的语气中断与话被打断。"
            )
        # 「像是/仿佛……」同理。否定对比被压下去之后它成了头号口头禅（本机旁白里「像是」独占
        # 七成），用法几乎全是「给完一处观察，再替玩家猜一层」，与否定对比是同一个病。
        simile = simile_density(recent_narration)
        if simile >= SIMILE_PER_KILO:
            notes.append(
                f"前文旁白平均每千字用了约 {simile:.1f} 处「像……」「像是/仿佛……」式的比喻"
                "（人写的文本不到 1 处），多数是给完一处观察又替玩家猜一层心理或意图"
                "（「像是有人把话咽了回去」「像在缝住什么」）。本轮起收住这类揣测套话："
                "只保留一眼能看懂整体画面的精准比喻，其余直接写清楚声音、形状与变化，让玩家自己判断。"
            )
        # 「某种 / 有什么东西」：不肯把东西写实，拿模糊量词顶上。按次数不按密度，同否定对比。
        vague = count_vague(recent_narration)
        if vague >= VAGUE_NUDGE_THRESHOLD:
            notes.append(
                f"前文你已用了约 {vague} 处「某种……」「有什么东西……」这类含混指代"
                "（「某种更低沉的声音」「像有什么东西在管道里转了半个身」）。这是不肯写实的偷懒："
                "本轮起要么写出它具体是什么声音、什么形状、多大、在哪，要么就只写角色确实感知到的那一点，"
                "不要拿「某种」「什么东西」顶替。"
            )
        # 口癖目录（turn_validator.TIC_CATALOG）：议论文腔的句式，没有正当叙事用法，出现即报。
        hits = catalog_hits(recent_narration)
        if hits:
            listing = "、".join(
                (f"{tic.label}约每千字 {value:.1f} 处" if tic.by_density else f"{tic.label}{value:.0f} 处")
                for tic, value in hits
            )
            notes.append(
                f"前文还出现了这些句式：{listing}。"
                "这些是议论文和营销文案的腔调，不是讲故事的人会说的话，本轮起一律不用："
                "有话直说，并列的东西挑一两样写实，普通词不加引号。"
            )
        if notes and messages and messages[-1]["role"] == "user":
            messages.insert(-1, {
                "role": "system",
                "content": "[文风纠偏] " + " ".join(notes),
            })

    return messages


def _insert_kp_snapshot(messages: list[dict], snapshot: str) -> None:
    """把易变档快照插到历史尾部，并在它前面那条历史消息上标出稳定前缀的终点。

    位置规则与回合交接提示相同：末尾是玩家消息就插在它之前（玩家的话留在最后，最贴近
    生成点），否则追加到末尾。快照之前的部分跨回合逐字不变（新一轮只会在后面追加消息），
    故在其前一条打 CACHE_BREAK_KEY；那一条若就是开头的系统提示，系统块自己已有断点，不重复标。
    """
    if not snapshot:
        return
    pos = len(messages) - 1 if messages[-1]["role"] == "user" else len(messages)
    if pos > 1:
        messages[pos - 1] = {**messages[pos - 1], CACHE_BREAK_KEY: True}
    messages.insert(pos, {"role": "system", "content": _KP_SNAPSHOT_HEAD + snapshot})


def build_kp_context(
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[EventLog],
    teammates: list[Character] | None = None,
    rules_lookup_enabled: bool = False,
    viewer_scene_id: str | None = None,
    module_excerpts: list[dict] | None = None,
    module_lookup_enabled: bool = False,
    rule_excerpts: list[dict] | None = None,
    context_budget: int | None = None,
    recall_enabled: bool = False,
    scene_groups: list[dict] | None = None,
    rule_options_block: str = "",
) -> list[dict]:
    # 本函数保持纯粹（不触数据库）：module_excerpts 是调用方（turn_orchestrator）检索好的
    # 模组原文片段（[{"text", ...}]），未建索引/检索失败时传 None → 行为与无此特性时完全一致。
    # rule_excerpts 同一模式：调用方按本轮回合类型检索好的规则书片段，None → 行为不变。
    # 分头行动时，每个分组各以「该组所在场景」为锚构建上下文（current_scene / 可见 NPC / 线索 /
    # 场景清单），否则所有分组都拿到主角场景的资料，KP 只能把主角场景重复叙述一遍。
    # 默认 None → 回落主角所在场景（session.current_scene_id），非分头场景行为不变。
    facts = _collect_kp_facts(
        session, module, player_char, events, teammates, viewer_scene_id,
    )
    segs = _build_system_segments(
        facts, session, module, player_char, events,
        rules_lookup_enabled=rules_lookup_enabled,
        viewer_scene_id=viewer_scene_id,
        module_excerpts=module_excerpts,
        module_lookup_enabled=module_lookup_enabled,
        rule_excerpts=rule_excerpts,
        recall_enabled=recall_enabled,
        scene_groups=scene_groups,
        rule_options_block=rule_options_block,
    )
    return _assemble_kp_messages(
        facts, segs, session, module, player_char, events, context_budget,
    )



def _fit_agent_events(events: list[EventLog], max_tokens: int) -> list[EventLog]:
    """从最近往回保留事件，直到达到该 Agent 的事件 token 上限；至少留 MIN_AGENT_EVENTS 条。

    KP 有完整的分段预算与滚动摘要；队友/NPC 没有自己的摘要器，但也不该被一条超长旁白
    挤掉全部上下文。这个裁剪只作用于事件区，不改系统提示和私人记忆。
    """
    if not events:
        return []
    kept: list[EventLog] = []
    total = 0
    for event in reversed(events):
        cost = _estimate_tokens((event.actor_name or "") + (event.content or ""))
        if kept and total + cost > max_tokens and len(kept) >= MIN_AGENT_EVENTS:
            break
        kept.append(event)
        total += cost
    kept.reverse()
    return kept


def _npc_events_to_messages(
    events: list[EventLog],
    npc_id: str,
    npc_name: str,
) -> list[dict]:
    """把可见事件转成 NPC 视角的对话消息。

    关键隔离：只有该 NPC **自己**说过的话走 ``role="assistant"``（且不包「姓名：“…”」外框）；
    KP 的旁白与他人的言行一律走 ``role="user"``。此前复用 ``_events_to_messages`` 会把 KP 的
    长篇环境描写标成 assistant，导致 NPC 把旁白当成自己刚说过的话，疯狂模仿句式并复读景物。
    """
    raw: list[dict] = []
    for ev in events:
        if ev.event_type in ("system", "ooc", "dice"):
            continue
        content = (ev.content or "").strip()
        if not content:
            continue
        if ev.event_type == "dialogue" and (
            (ev.actor_id and ev.actor_id == npc_id)
            or (not ev.actor_id and npc_name and (ev.actor_name or "").strip() == npc_name)
        ):
            raw.append({"role": "assistant", "content": content})
        elif ev.event_type == "narration":
            raw.append({"role": "user", "content": f"[眼前情况] {content}"})
        elif ev.event_type == "dialogue":
            speaker = (ev.actor_name or "对方").strip()
            safe = input_guard.sanitize_player_text(content)
            raw.append({"role": "user", "content": f"[{speaker}] “{safe}”"})
        elif ev.event_type == "action":
            speaker = (ev.actor_name or "对方").strip()
            safe = input_guard.sanitize_player_text(content)
            raw.append({"role": "user", "content": f"[{speaker} 动作] {safe}"})
    merged: list[dict] = []
    for msg in raw:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1] = {
                **merged[-1],
                "content": merged[-1]["content"] + "\n" + msg["content"],
            }
        else:
            merged.append(msg)
    return merged


def build_npc_context(
    npc_id: str,
    session: GameSession,
    module: Module,
    events: list[EventLog],
    trigger_context: str = "",
) -> list[dict]:
    npc_def = _find_npc_def(module, npc_id)
    if not npc_def:
        # 模组里没有 → 查本会话已转正的临场 NPC 卡
        npc_def = next(
            (c for c in world_memory.promoted_npc_cards(session.world_state or {})
             if c.get("id") == npc_id),
            None,
        )
    flags = _active_flags(session)
    if not npc_def:
        npc_def = {"name": "未知NPC", "description": "", "personality": "", "secrets": ""}
    else:
        # 按当前剧情 flags 解析到 NPC 的当前样貌（如已暴露→敌对、已死亡）。
        npc_def = _resolve_state(npc_def, flags)

    def _as_text(v) -> str:
        return "\n".join(str(x) for x in v if str(x).strip()) if isinstance(v, list) else (v or "")

    # 信息隔离：NPC 只看「自己所在场景」发生的事，外加显式指向它的事件（visibility 含 npc_id）。
    # 这样一个 NPC 不会知道玩家在别处场景的言行。未打场景戳的旧事件（无 metadata.scene_id）
    # 仍放行以兼容在途存档。注：同一场景内 NPC「到场前」的事件暂不过滤（更细的在场时序留待后续）。
    npc_scene = npc_def.get("initial_location") or session.current_scene_id
    scene_obj = _find_scene(module, npc_scene)
    scene_label = (
        (scene_obj.get("title") or scene_obj.get("name") or "当前场景")
        if scene_obj else "当前场景"
    )
    npc_name = npc_def.get("name", "未知")

    system_content = NPC_SYSTEM_PROMPT.format(
        rule_system=module.rule_system.upper(),
        npc_name=npc_name,
        current_scene=scene_label,
        npc_description=npc_def.get("description", ""),
        npc_background=_as_text(npc_def.get("background")) or "（无特别记述）",
        npc_personality=npc_def.get("personality", "普通人"),
        npc_goals=_as_text(npc_def.get("goals")) or "（按当下处境与性格自然应对）",
        npc_secrets=_as_text(npc_def.get("secrets")) or "无",
    )

    # 世界记忆：该 NPC 自己的记忆全量注入——记得对玩家的承诺、说过的谎与最近互动，
    # 这是玩家最能感知的一致性改进。无记忆时不注入（向后兼容）；异常 fail-open。
    try:
        self_memory = world_memory.format_npc_self_memory(
            session.world_state or {}, npc_id,
        )
        if self_memory:
            system_content += "\n\n" + self_memory
    except Exception:
        logger.exception("世界记忆注入 NPC 上下文失败（忽略）: npc=%s", npc_id)

    def _npc_can_see(ev: EventLog) -> bool:
        if ev.visibility and npc_id in ev.visibility:
            return True
        if ev.visibility and npc_id not in ev.visibility:
            return False  # 显式限定了可见者且不含本 NPC
        ev_scene = (ev.metadata_ or {}).get("scene_id")
        if not ev_scene:
            return True  # 未打戳的事件兼容放行
        return ev_scene == npc_scene

    visible_events = [ev for ev in events if _npc_can_see(ev)]
    visible_events = _fit_agent_events(visible_events[-20:], NPC_EVENT_TOKEN_CAP)

    messages = [{"role": "system", "content": system_content}]
    messages.extend(_npc_events_to_messages(visible_events, npc_id=npc_id, npc_name=npc_name))

    if trigger_context:
        messages.append({
            "role": "user",
            "content": (
                "[此刻触发] " + trigger_context
                + "\n请直接以你的角色身份用简短口语回应（1–3 句为主，不要写括号动作描写，不要复述环境）。"
            ),
        })

    return messages


def build_team_context(
    teammate: Character,
    session: GameSession,
    module: Module,
    events: list[EventLog],
    player_char: Character,
    all_teammates: list[Character] | None = None,
    separated: bool = False,
) -> list[dict]:
    """构建单个 AI 队友的决策上下文：场景 + 队伍 + 最近事件。

    ``separated``：该队友是否已与大部队分头（身处与主队不同的场景）。分头时下达「主动推进
    本场景」的指引（没人替他推动剧情，全靠自己）；同处一地时仍是「补位与响应、宁缺毋滥」，
    避免抢戏。

    队友的决策只依赖自己的角色卡、位置、队伍、私人记忆与最近公开事件；KP 的 TurnPlan
    不进入这里，避免队友回合被 KP 的裁定/导演计划牵着走。
    """
    flags = _active_flags(session)
    scenes = [_resolve_state(s, flags) for s in (module.scenes or [])]
    # 用队友「自己所在」的场景（分头后各在各处），而非会话级单一场景
    viewer_scene_id = session_service.get_char_location(session, teammate.id)
    current_scene = _resolve_scene(scenes, viewer_scene_id, flags)
    current_location = (current_scene.get("title") or current_scene.get("name") or "当前所在") if current_scene else "当前所在"

    # 队伍其他成员（一视同仁，无主角；房主角色也只是其中一名队友）。
    # 每人附一行「职业 + 一句特点」的简介：让队友互相认识彼此，对话时能称呼职业、
    # 呼应对方性格，而不是只知道一个名字。
    party_members = [player_char] + [
        t for t in (all_teammates or []) if t.id != teammate.id
    ]
    party_info = "\n".join(_party_member_brief(m) for m in party_members) or "无"

    # 可前往的已知地点（对话提及/已访问；排除当前所在与**不连通**的地点），供 travel 选 target。
    # 连通过滤与 travel 的确定性校验同一张图：不让队友「想去」一个系统必然拒绝的地方。
    known = session_service.list_known_locations(module, session, char_id=teammate.id, events=events)
    _passable = session_service.passable_scene_ids(session)
    known_locations = "、".join(
        loc["name"] for loc in known
        if not loc["current"]
        and session_service.find_scene_path(
            module, viewer_scene_id, loc["id"], via_allowed=_passable,
        ) is not None
    ) or "（暂无其他已知地点）"

    mode_guidance = (
        TEAM_MODE_SEPARATED.format(current_location=current_location)
        if separated
        else TEAM_MODE_TOGETHER
    )
    # 刻意不把模组的原始场景对象喂给队友：它的 description/keywords 是 KP 的作者视角材料，
    # 含玩家尚未发现的细节（门上的便签、暗格等）——队友是玩家方，看到即泄露、会主动"揭示"未揭示的线索。
    # 队友对场景的认知只来自 current_location（位置名）+ 下方最近事件摘要（KP 实际叙述/已揭示的内容）。
    system_content = TEAM_SYSTEM_PROMPT.format(
        rule_system=module.rule_system.upper(),
        name=teammate.name,
        char_info=_format_player_info(teammate, full_persona=True),
        current_location=current_location,
        party_info=party_info,
        known_locations=known_locations,
        mode_guidance=mode_guidance,
    )
    # 私有记忆（个人目标/心事/自己的言行史）：只注入该队友自己的上下文。
    # 让队友跨越 30 条事件窗口保有连续性，并有自己要主动推进的事——不再只是被动应声。
    self_memory = world_memory.format_team_self_memory(
        session.world_state or {}, teammate.id,
    )
    if self_memory:
        system_content += "\n\n" + self_memory

    # 30 条：给队友多一点连续剧情记忆（digest 每行很短，成本可控），
    # 减少「只看见眼前三句话」式的失忆反应。
    digest = _format_recent_events_digest(
        _fit_agent_events(events[-30:], TEAM_EVENT_TOKEN_CAP),
        self_char_id=teammate.id,
    )

    messages = [{"role": "system", "content": system_content}]
    messages.append({
        "role": "user",
        "content": (
            "## 最近发生的事（最新在最后）\n"
            + digest
            + "\n\n轮到你了。请根据队伍刚才的行动和当前局面，"
            "决定你这一回合做什么，并按 JSON 格式输出。"
        ),
    })
    return messages


def _format_recent_events_digest(
    events: list[EventLog],
    self_char_id: str | None = None,
) -> str:
    """把最近事件渲染成给 AI 队友看的纯文本摘要（玩家角色一视同仁，只区分"你"与他人）。"""
    lines: list[str] = []
    for ev in events:
        # 「仅 KP 可见」事件（visibility 含 kp 哨兵，如幕后推演）绝不进玩家侧
        # 队友的上下文——AI 队友是玩家方，看到即泄露。
        if "kp" in (ev.visibility or []):
            continue
        content = (ev.content or "").strip()
        if not content:
            continue
        if ev.event_type == "narration":
            lines.append(f"- 旁白：{content}")
        elif ev.event_type == "dice":
            lines.append(f"- 检定：{content}")
        elif ev.event_type == "system":
            lines.append(f"- 系统：{content}")
        elif ev.event_type in ("dialogue", "action"):
            if ev.actor_id == self_char_id:
                who = "你"
            else:
                who = ev.actor_name or "某人"
            verb = "说" if ev.event_type == "dialogue" else "行动"
            lines.append(f"- {who}{verb}：{content}")
    return "\n".join(lines) if lines else "（暂无）"


# 兜底骨架里各类事件保留的正文字数。检定给得最宽——它本身就短，且成败直接决定后续
# 走向，截掉等于丢了结论；旁白给得最窄——环境描写越往后信息密度越低。
_SKELETON_CHARS = {"dice": 200, "system": 80, "narration": 90, "dialogue": 70, "action": 70}
#: 无「行动者」概念的事件类型，用固定标签而非 actor_name。
_SKELETON_LABEL = {"dice": "检定", "system": "系统", "narration": "旁白"}


def _event_skeleton(ev: EventLog) -> str:
    """把一条事件压成一行骨架：保住「谁做了什么、结果如何」，丢掉措辞。"""
    if ev.summary:
        # 目前没有写入方，留作扩展点。注意必须**逐条**使用：早先的实现是「找到任意一条
        # 带 summary 的事件就拿它当整批的摘要返回」，那等于用一条事件代表几十条。
        return f"- {ev.summary.strip()}"
    content = (ev.content or "").replace("\n", " ").strip()
    if not content:
        return ""
    etype = ev.event_type or ""
    body = content[:_SKELETON_CHARS.get(etype, 90)]
    label = _SKELETON_LABEL.get(etype)
    if label:
        return f"- {label}：{body}"
    return f"- {ev.actor_name or '某人'}{'说' if etype == 'dialogue' else ''}：{body}"


def _summarize_old_events(events: list[EventLog], max_tokens: int = 1500) -> str:
    """把放不下全文的老事件压成结构化骨架——**兜底**路径，正常不该走到。

    按 token 触发的滚动摘要（见 generation_housekeeping）会在撞上组装预算之前就把老事件
    交给 LLM 浓缩掉；真走到这里，说明单轮涌入的事件量异常大（例如一场长战斗的逐轮回放）。
    此时保住「发生过什么」比保住原文措辞重要，故按事件类型给不同骨架，而不是无差别截字符。

    收集方向刻意从近到远：旧实现从最早开始塞，长局后摘要会永远停在开场附近、丢掉中段与
    近段剧情，表现为 KP 记忆停滞、原地打转、复读开场式内容。
    """
    if not events:
        return ""
    lines: list[str] = []
    token_count = 0
    for ev in reversed(events):
        if ev.event_type == "ooc":
            continue  # 场外发言是玩家之间的话，任何路径都不进 KP 上下文
        line = _event_skeleton(ev)
        if not line:
            continue
        line_tokens = _estimate_tokens(line)
        if token_count + line_tokens > max_tokens:
            break
        lines.append(line)
        token_count += line_tokens
    lines.reverse()  # 收集是倒序，输出恢复为时间正序
    return "\n".join(lines)
