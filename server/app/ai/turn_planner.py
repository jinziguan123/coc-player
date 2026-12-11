from __future__ import annotations

import asyncio

import copy
import json
import logging
import re
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app import agent_settings
from app.ai import director_signals
from app.models import Character, GameSession, Module
from app.services import (
    agent_runtime,
    dice_runtime,
    event_store,
    plot_progress,
    scene_kind,
    session_service,
    world_memory,
)
from app.services.entity_state import active_flags as _active_flags, resolve_state as _resolve_state

logger = logging.getLogger(__name__)


TurnKind = Literal[
    "investigate",
    "social",
    "move",
    "combat",
    "knowledge",
    "roleplay",
    "mixed",
]


def _coerce_str_list(v: Any) -> list[str]:
    """把 LLM 常写错的列表字段就地归一成干净的 str 列表。

    模型时常把列表字段写成 ``null``（default_factory 只在键缺失时生效，显式 null 会撞
    schema）、一句话，或含空串/非字符串元素。统一收敛：None/无法识别→空列表，字符串→单元素，
    列表→逐项 str 化去空。绝不因这类次要字段格式错误就让整份 TurnPlan 校验失败回退旧流程。"""
    if v is None:
        return []
    if isinstance(v, str):
        s = v.strip()
        return [s] if s else []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return []


# 所有「字符串列表」软字段统一用它承接 LLM 的脏输入，避免每个字段各写一遍归一逻辑。
StrList = Annotated[list[str], BeforeValidator(_coerce_str_list)]


def _coerce_scalar_text(v: Any) -> str:
    """把 LLM 误写成 dict/list/标量/None 的**自由文本字段**就地转成字符串，尽量保住内容
    （dict 取各值拼句、list 拼接），而不是丢成空串或让整份计划校验失败回退旧流程。

    典型：把一句话意图写成 {"actor": "江户川龙牙", "intent": "…驾驶车体"} → 「江户川龙牙；…驾驶车体」。"""
    if isinstance(v, str):
        return v
    if v is None:
        return ""
    if isinstance(v, dict):
        return "；".join(s for s in (str(x).strip() for x in v.values()) if s)
    if isinstance(v, (list, tuple)):
        return "；".join(s for s in (str(x).strip() for x in v) if s)
    return str(v)


def _accepts(annotation: Any, tp: type) -> bool:
    """这个字段的类型标注收不收 tp（含 ``X | None`` 这类联合）。"""
    return annotation is Any or annotation is tp or tp in get_args(annotation)


def _str_like(annotation: Any) -> bool:
    """字段的目标类型是不是字符串（含 ``str | None``）。

    Literal 枚举与 Annotated[list[str], …] 一律不算——它们的 get_args 里
    要么是字面量值、要么是别的类型，不会全是 str/NoneType。"""
    if annotation is str:
        return True
    args = get_args(annotation)
    return bool(args) and all(a is str or a is type(None) for a in args)


def _coerce_str_fields(model_cls: type[BaseModel], data: dict) -> dict:
    """把 data 归一成这个模型收得下的形状（通用容错，顶层与子模型共用）。

    三条规则，都由模型自身的字段类型驱动，逐字段判定，不误伤：

    1. **值是 null、但字段不收 None → 删掉这个键**，走字段默认值。
       这是 LLM 最常犯的 JSON 错误：它如实地用 null 表达「这项没有」，
       而 default 只在键**缺席**时生效，显式 null 一律撞类型。
       计划里每个字段都有默认值，删键等于「这项没有」，正是模型想表达的意思。
    2. **值是 bool、但字段不是 bool → 删掉这个键**。同理：模型用 ``false`` 回答
       「要不要换场景」，而 scene_change 要的是场景 id。false 不含可用内容，
       转成字符串只会得到没有意义的 "False"，退默认才是它的本意。
    3. 目标类型是字符串（含 ``str | None``）的字段被写成 dict/list/数字 → 转成
       字符串保住内容（典型：把一句话意图写成 {"actor": "…", "intent": "…"}）。

    这几类错误单独看都只是某个次要字段的形状问题，却会让**整份计划**校验失败、
    回退旧流程——日志里只留一行 WARNING，功能静悄悄地降级。"""
    for name, field in model_cls.model_fields.items():
        if name not in data:
            continue
        value = data[name]
        if value is None:
            # 收 None 的字段（scene_change: str | None）null 是合法值，原样留着，
            # 别让下面的字符串归一把它抹成空串——「不换场景」和「换到空场景」不是一回事
            if not _accepts(field.annotation, type(None)):
                del data[name]
            continue
        if isinstance(value, bool) and not _accepts(field.annotation, bool):
            del data[name]
        elif _str_like(field.annotation) and not isinstance(value, str):
            data[name] = _coerce_scalar_text(value)
    return data


def _drop_at(data: Any, loc: tuple) -> bool:
    """按 pydantic 报错的字段路径删掉那一个值；路径走不通就返回 False。"""
    node = data
    for key in loc[:-1]:
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and isinstance(key, int) and 0 <= key < len(node):
            node = node[key]
        else:
            return False
    last = loc[-1]
    if isinstance(node, dict) and last in node:
        del node[last]
        return True
    if isinstance(node, list) and isinstance(last, int) and 0 <= last < len(node):
        del node[last]
        return True
    return False


#: 兜底最多丢几个字段。真到这个数说明模型输出整体不可信，不如老实回退旧流程。
_MAX_FIELD_DROPS = 8


def _validate_dropping_bad_fields(data: dict) -> TurnPlan:
    """校验 TurnPlan；哪个字段类型对不上就丢哪个字段走默认，而不是丢掉整份计划。

    上面那些按类型归一的规则是第一道，能保住内容（dict 拼成句子而不是丢掉）；
    这里是最后一道兜底，不认识具体是什么错，只认 pydantic 指出的字段路径。

    有它才算真的止血：LLM 能写错的类型是穷举不完的——ending.reached_id 写成 null、
    scene_change 写成 false，每种都单独打过一次补丁，而每次漏网的代价都是**整份**
    裁定计划作废、KP 静悄悄回退旧流程。次要字段的类型错误不该有这种杀伤力。
    """
    attempt = copy.deepcopy(data)
    dropped: list[str] = []
    for _ in range(_MAX_FIELD_DROPS):
        try:
            plan = TurnPlan.model_validate(attempt)
        except ValidationError as exc:
            # loc 为空 = 整体性错误（model_validator 抛的），没有可丢的字段，交给上层回退
            locs = [e["loc"] for e in exc.errors() if e.get("loc")]
            removed = [loc for loc in locs if _drop_at(attempt, loc)]
            if not removed:
                raise
            dropped.extend(".".join(str(p) for p in loc) for loc in removed)
            continue
        if dropped:
            logger.warning(
                "KP 回合规划器有字段类型对不上，已按默认值处理（计划其余部分照常生效）：%s",
                "、".join(dropped),
            )
        return plan
    return TurnPlan.model_validate(attempt)


CheckAuthority = Literal["mandated", "advisory"]


class CheckPlan(BaseModel):
    """本轮检定提案。

    ``authority`` 决定这份提案对主 KP 的约束力：
    - ``mandated``：硬约束——模组明文机制、隐藏线索门控、玩家点名申请的技能、自定义随机骰、
      通行门槛。主 KP 漏发时降温并确定性补挂；
    - ``advisory``：快模型对常规行动的软建议——主 KP 握有完整上下文，可改技能、改骰或免检直叙。

    默认 ``mandated`` 是**兼容护栏**：直接构造 TurnPlan 的调用方（测试、内部合成计划）保持旧的
    硬约束语义；真实 LLM 解析路径一律经 ``normalize_check_authority`` 按确定性规则重新归类，
    模型自己写的 authority 不作数。
    """

    skill: str = ""
    notation: str = ""  # 自定义/随机决定骰（如 1d2、1d6、2d6+1）；非空时走 roll_dice 而非技能检定
    difficulty: str = "normal"
    visibility: str = "open"
    chars: str = ""  # 群检范围："在场"/"全体" 或角色名单；空=主角
    reason: str = ""
    bonus: int = 0    # 奖励骰数量：情境明显有利时 1，系统多掷十位取优
    penalty: int = 0  # 惩罚骰数量：情境明显不利时 1，系统多掷十位取劣
    # 奖惩骰凭什么加：与 difficulty 叠用时没有它，系统按「同一事实重复计入」丢掉惩罚骰
    modifier_reason: str = ""
    authority: CheckAuthority = "mandated"
    # 随检定/随机骰挂起、待点数落地后兑现的玩家条件方案（「丢到1走大路，否则走小路」）。
    # 仅内部续写使用，绝不进投骰卡与公开事件。
    condition_plan: str = ""

    @field_validator("authority", mode="before")
    @classmethod
    def _coerce_authority(cls, v):
        s = str(v or "").strip().lower()
        return s if s in ("mandated", "advisory") else "mandated"


class CluePolicy(BaseModel):
    action_matches_clue: bool = False
    candidate_clue_ids: StrList = Field(default_factory=list)
    reveal_level: str = "none"
    requires_inspiration: bool = False
    notes: str = ""


class NpcPolicy(BaseModel):
    speakers: StrList = Field(default_factory=list)
    reaction: str = ""
    needs_npc_act: bool = False


_MOVE_STANCES = ("act", "discuss", "conditional", "approach")


class MovePlan(BaseModel):
    """玩家方本轮宣告的一次空间移动（一个去向一项）。只是提案：后端按原话与连通证据复核后才落位。

    stance：act=行动宣言（「我要从拱门钻进去」也是）；discuss=商量/提问；conditional=条件未满足；
    approach=只走近/观察出口，人仍在原空间。
    """

    actors: StrList = Field(default_factory=list)   # 移动者角色名（只列自己表态的；「我们一起」可含 AI 队友）
    stance: str = "act"
    exit: str = ""          # 玩家口中的出口原词（「拱门」「墙洞」「那道门」）
    target: str = ""        # 经该出口通往的场景 id/名；去向不唯一或无依据留空
    solo: bool = False      # 明确独行（独自 / 抛下队友 / 你们留在这）
    blocked: str = ""       # 通道封闭或有障碍、此刻过不去的原因
    check_skill: str = ""   # 通过前须先过的检定（攀爬 / 力量…）；无需检定留空
    # 这次检定是不是在**解除一道共同障碍**（撬开门锁、推开石板、打开机关）：true 时一人成功即全员
    # 可过。默认 false＝个人通行检定（各自攀爬、各自挤过去），每人按自己的结果，绝不共享。
    shared_check: bool = False

    @field_validator("stance", mode="before")
    @classmethod
    def _coerce_stance(cls, v):
        s = str(v or "").strip().lower()
        return s if s in _MOVE_STANCES else "act"

    @field_validator("solo", "shared_check", mode="before")
    @classmethod
    def _coerce_solo(cls, v):
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "是")
        return bool(v)


def _coerce_moves(v: Any) -> list:
    """moves 容错：非 list → []；元素须是 dict（或 MovePlan），其内 str 字段写错形状就地归一。"""
    if isinstance(v, dict):
        v = [v]
    if not isinstance(v, list):
        return []
    out: list = []
    for x in v:
        if isinstance(x, BaseModel):
            out.append(x)
        elif isinstance(x, dict):
            out.append(_coerce_str_fields(MovePlan, dict(x)))
    return out


MoveList = Annotated[list[MovePlan], BeforeValidator(_coerce_moves)]


class ScenePolicy(BaseModel):
    scene_change: str | None = None
    # 结构化移动提案（谁、经哪个出口、去哪、表态性质、独行/同行、阻挡、检定）。
    # 非空时以它为准；只有 scene_change 的旧输出按「宣告者移动」兼容处理（见 services/movement）。
    moves: MoveList = Field(default_factory=list)
    # 本轮满足了哪个剧情钩子（plot_hooks）的条件 → 该置/清的标志。叙事后由
    # plot_progress.apply_planned_flags 校验（只认模组钩子里写明的标志）并落库。
    set_flags: StrList = Field(default_factory=list)
    clear_flags: StrList = Field(default_factory=list)
    flag_reason: str = ""


class EndingVerdict(BaseModel):
    """本轮是否已抵达模组写明的某个结局。

    reached_id 命中模组 endings 里的 id 才算数（上层会校验，编不出来的 id 一律忽略）。
    这是「模组该不该收场」的唯一机制信号——没有它，玩家把电车油门推到底和推开一扇门
    在系统眼里毫无区别，KP 永远等不到收尾的时机。
    """

    reached_id: str = ""
    reason: str = ""
    # 下面两项由上层按 reached_id 从模组回填（不问规划器要，避免它自由发挥改写结局内容）
    name: str = ""
    description: str = ""


class CombatPlan(BaseModel):
    """本轮是否必须从自由叙事切入结构化战斗。"""

    should_start: bool = False
    enemies: StrList = Field(default_factory=list)
    trigger: str = ""


class SafetyPolicy(BaseModel):
    do_not_reveal: StrList = Field(default_factory=list)
    do_not_control_players: bool = True


def _coerce_item_deltas(v: Any) -> list:
    """把物品增减列表归一：非 list→[]；字符串元素→{name}；dict 需有 name；
    已是 ItemDelta 实例（直接构造/内部传入）原样放行；其余丢弃。"""
    if not isinstance(v, list):
        return []
    out: list = []
    for x in v:
        if isinstance(x, BaseModel):
            out.append(x)
        elif isinstance(x, dict) and str(x.get("name") or "").strip():
            out.append(x)
        elif isinstance(x, str) and x.strip():
            out.append({"name": x.strip()})
    return out


class ItemDelta(BaseModel):
    """一件物品的获得/失去。who=获得者或失去者角色名（缺省=本轮行动的玩家）。"""

    name: str = ""
    qty: int = 1
    kind: str = ""   # 获得时可选 consumable/gear/key/document；失去时忽略
    who: str = ""


ItemDeltaList = Annotated[list[ItemDelta], BeforeValidator(_coerce_item_deltas)]


class CombatDamage(BaseModel):
    """战斗中一次非常规/范围攻击对敌人造成的伤害（燃烧弹/泼火/群体/环境）——引擎没建模的单体
    武器攻击之外的伤害，由此确定性落到敌人 HP，不靠 KP 叙述。命中已由先前的投掷检定判定。"""

    trigger: bool = False
    targets: StrList = Field(default_factory=list)  # 被波及的敌人名（战斗态里的名字）
    weapon: str = ""     # 已知投掷武器名（查武器表拿伤害/燃烧，如「莫洛托夫鸡尾酒」）
    formula: str = ""    # 武器表查不到时的伤害骰式（如「2d6」）
    burning: bool = False  # 命中后附加燃烧（每轮 1d6 直到扑灭）；武器表带「烧/燃烧」会自动置
    reason: str = ""


class SanityPolicy(BaseModel):
    """本轮是否有角色目睹/得知会动摇理智的恐怖——由 planner 裁定，引擎据此确定性发 SAN 检定，
    不依赖 KP 临场记得。trigger=False 时其余字段忽略。"""

    trigger: bool = False
    source: str = ""              # 恐怖源标识（去重键，如「墓室腐尸」）
    success_loss: str = "0"       # 成功损失（骰式/数字），按冲击程度：尸体 0、血腥/怪物 1、神话生物 1d6
    failure_loss: str = "1d6"     # 失败损失：尸体 1d3、血腥/怪物 1d6、强大神话生物 1d20
    witnesses: StrList = Field(default_factory=list)  # 目睹者名单（缺省=在场全体）

    @field_validator("success_loss", "failure_loss", mode="before")
    @classmethod
    def _coerce_loss(cls, v, info):
        """损失字段是「骰式/数字」，模型常直接写整数 0/1（int）——显式非字符串会撞 str 类型、
        令整份计划校验失败回退旧流程（丢掉全部裁定信号）。统一 str 化；None/空退回字段默认。"""
        default = "0" if info.field_name == "success_loss" else "1d6"
        if v is None:
            return default
        return str(v).strip() or default


class MishapPolicy(BaseModel):
    """本轮玩家掷出**大失败**、且所做动作本身有身体危险时，危险反噬自身造成的伤害——由 planner
    在检定后裁定，引擎确定性扣 HP，不依赖 KP 记得发 HP_CHANGE。trigger=False 或非危险动作时其余
    字段忽略（多数大失败并无身体伤害，如图书馆/话术检定失败）。仅大失败才可能触发。"""

    trigger: bool = False
    hp_delta: int = 0     # 扣血（负）：轻度反噬 -1~-3（烧灼/擦碰/割伤），重度 -4~-6（跌落/大面积灼伤）
    target: str = ""      # 受伤角色名（缺省=本轮掷骰的玩家）
    reason: str = ""      # 一句话缘由（如「踢翻的燃烧瓶溅到自己」）

    @field_validator("hp_delta", mode="before")
    @classmethod
    def _coerce_delta(cls, v):
        """hp_delta 恒为伤害（负整数）；模型可能写成 "-3"/正数/"1d3"/null。取整→强制取负→夹在 -8，
        取不到整数则 0（不伤）。绝不因这个字段格式不对而让整份计划校验失败回退旧流程。"""
        if isinstance(v, bool) or v is None:
            return 0
        try:
            n = int(v) if isinstance(v, (int, float)) else int(str(v).strip())
        except (ValueError, TypeError):
            return 0
        return max(-abs(n), -8)


class DirectionPolicy(BaseModel):
    """导演层：本轮的节奏经营意图。只影响「怎么讲」，不改变世界状态。

    ``direction`` 是软字段，模型常不严格照 schema（pacing 写成整句、spotlight 写成字符串）。
    这里做宽容归一——绝不能因为这个次要字段格式不对，就让整份 TurnPlan（含 clue_policy/
    safety/检定裁定等核心内容）校验失败被整体丢弃。识别不了的一律退到中性默认。
    """

    pacing: Literal["hold", "tighten", "release"] = "hold"
    spotlight: StrList = Field(default_factory=list)  # 本轮应主动给戏份的角色名
    nudge: str = ""  # 卡关时的推进手段（让线索更显眼/NPC 主动接触），不得直接判定检定成功
    foreshadow: str = ""  # 建议埋设或回收的悬念，一句话

    @field_validator("pacing", mode="before")
    @classmethod
    def _coerce_pacing(cls, v):
        if not isinstance(v, str):
            return "hold"
        s = v.strip()
        if s in ("hold", "tighten", "release"):
            return s
        # 模型常写中文/整句：按关键词粗映射，识别不了就中性 hold
        if any(w in s for w in ("收紧", "推进", "加快", "加速", "升温", "紧凑", "紧张")):
            return "tighten"
        if any(w in s for w in ("放松", "放缓", "换气", "舒缓", "降温", "缓和")):
            return "release"
        return "hold"

    @field_validator("nudge", "foreshadow", mode="before")
    @classmethod
    def _coerce_text(cls, v):
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return "；".join(str(x).strip() for x in v if str(x).strip())
        return str(v)


IntentMode = Literal[
    "action",            # 常规角色行动（观察、操作、移动、使用物品）
    "dialogue",          # 纯交谈/询问/表态
    "table_roll",        # 桌面机制申请：自定义随机骰或明确点名的技能/属性检定
    "conditional_plan",  # 带前置条件的行动计划（「丢到1走大路，否则走小路」）
    "question",          # 玩家确认当前局势/环境细节（无新动作）
    "mixed",             # 复合回合（边说话边行动）
]
_INTENT_MODES = frozenset(get_args(IntentMode))


class IntentFrame(BaseModel):
    """结构化意图帧：先把玩家整句话拆清楚，再做检定/移动等裁定。"""

    mode: IntentMode = "mixed"
    goal: str = ""                # 剥离口语修饰（「看直觉」「顺便」）后的一句话真实目标
    target_refs: StrList = Field(default_factory=list)  # 指向的具体物件/人物/出口
    condition_plan: str = ""      # 若含条件分支，精确摘录「条件 -> 对应行动」；否则 ""
    is_ambiguous: bool = False    # 是否存在会导致不可逆误判的真歧义
    ambiguity_reason: str = ""    # 真歧义具体指什么（空则不歧义）

    @field_validator("mode", mode="before")
    @classmethod
    def _coerce_mode(cls, v):
        s = str(v or "").strip().lower()
        return s if s in _INTENT_MODES else "mixed"

    @field_validator("is_ambiguous", mode="before")
    @classmethod
    def _coerce_bool(cls, v):
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "是")
        return bool(v)


_TURN_KINDS = frozenset(
    ("investigate", "social", "move", "combat", "knowledge", "roleplay", "mixed")
)


class TurnPlan(BaseModel):
    turn_kind: TurnKind = "mixed"
    # 结构化意图帧（先于其余裁定填写）；player_intent 是旧的扁平兼容字段，两者在校验后互相回填。
    intent: IntentFrame = Field(default_factory=IntentFrame)
    player_intent: str = ""
    requires_check: bool = False
    # 自动结局（虚构态势已让结果确定，无需掷骰）：none=照常裁定；success=直接成功（如现实话术
    # 精彩到位免检）；failure=直接失败（如已暴露却仍想潜行）。与 requires_check 互斥。
    auto_outcome: str = "none"
    auto_outcome_reason: str = ""   # 免检直接判定的**入戏理由**，供 KP 演出来（不照念字段）
    check: CheckPlan = Field(default_factory=CheckPlan)
    clue_policy: CluePolicy = Field(default_factory=CluePolicy)
    npc_policy: NpcPolicy = Field(default_factory=NpcPolicy)
    scene_policy: ScenePolicy = Field(default_factory=ScenePolicy)
    combat: CombatPlan = Field(default_factory=CombatPlan)
    ending: EndingVerdict = Field(default_factory=EndingVerdict)  # 本轮是否抵达模组结局
    narration_brief: StrList = Field(default_factory=list)
    safety: SafetyPolicy = Field(default_factory=SafetyPolicy)
    sanity: SanityPolicy = Field(default_factory=SanityPolicy)
    mishap: MishapPolicy = Field(default_factory=MishapPolicy)  # 大失败的身体反噬伤害（确定性扣 HP）
    combat_damage: CombatDamage = Field(default_factory=CombatDamage)  # 战斗中非常规/范围攻击伤害
    items_gained: ItemDeltaList = Field(default_factory=list)  # 本轮玩家获得的物品 → 确定性入库
    items_lost: ItemDeltaList = Field(default_factory=list)     # 本轮确定性失去/消耗/损毁的物品
    # 玩家把「自己拥有某物」或「此前发生过某事」当成既定事实写进宣言，但库存/事件流里并无此物此事
    # （「我掏出灯塔的备用钥匙」而随身物品里没有钥匙）。填一句说明 → KP 必须当场在叙述里把它否掉。
    # 默默略过是最坏的处理：玩家不知道自己到底有没有那件东西，会一路按错误前提往下玩。
    false_claim: str = ""
    direction: DirectionPolicy = Field(default_factory=DirectionPolicy)
    # 本轮裁定涉及拿不准的具体规则时，planner 显式点名要查的规则关键词（如「霰弹枪 抵近 伤害」）。
    # 系统据此检索规则书原文喂给 KP——把「主动查规则」的判断交给稳定的裁定器，
    # 而非指望 KP 在叙事时自发喊 [RULE_LOOKUP]。空串 = 本轮无需专门查。
    rule_query: str = ""
    # 玩家本轮在**明确申请**某个技能检定（「我要投侦查」「用心理学看看他」）时填技能名——
    # 系统据此直接走确定性检定裁定路径（不再单独跑一次意图分诊 LLM 调用，省一段串行延迟）。
    # 普通行动/说话、战斗攻击宣言（走 combat）一律留空。
    player_check_request: str = ""

    @model_validator(mode="before")
    @classmethod
    def _tolerate_wrong_shapes(cls, data):
        """把 LLM 写错形状的字段就地归一，保住整份计划不因次要字段格式错误被整体丢弃。

        - 嵌套子模型字段给了非 dict（一句话/标量）→ 换成 {}，走该子模型默认
          （子模型自身的 field_validator，如 direction 的 pacing 归一，仍会生效）；
        - turn_kind 给了枚举外的值 → 退到 mixed。
        字符串列表字段（speakers/candidate_clue_ids/narration_brief 等）写成 null/标量的情形，
        交由字段级的 StrList（BeforeValidator）就地归一，这里不再重复处理。
        识别不了的一律退默认，绝不抛错。"""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        # 子模型字段从模型自身推导，不另立一份手写清单：清单漏了谁，谁就悄悄没有容错。
        # ending 就这么漏过——规划器每轮如实回 "reached_id": null（本轮没到结局），
        # 撞上纯 str 字段，整份计划被丢弃回退旧流程，日志里只有一行 WARNING。
        for name, field in cls.model_fields.items():
            sub_cls = field.annotation
            if not (isinstance(sub_cls, type) and issubclass(sub_cls, BaseModel)):
                continue
            val = data.get(name)
            # 放行 dict（来自 JSON）与子模型实例（来自直接构造）；只拦截标量/字符串/列表等错误形状
            if name in data and not isinstance(val, (dict, BaseModel)):
                data[name] = {}
            elif isinstance(val, dict):
                # 子模型形状对，但内部标量 str 字段可能被写成 dict/list/null → 就地容错
                # （否则子模型校验失败照样连累整份计划被丢弃）。
                data[name] = _coerce_str_fields(sub_cls, dict(val))
        if data.get("turn_kind") not in _TURN_KINDS:
            data.pop("turn_kind", None)  # 交回默认 "mixed"
        # auto_outcome 是枚举式 str（none/success/failure）：非字符串内容无意义，直接退默认，
        # 别拼成非法枚举值（mode=after 的 _combat_owns_resolution 也会兜非法值→none）。
        if "auto_outcome" in data and not isinstance(data["auto_outcome"], str):
            data["auto_outcome"] = "none"
        # 通用容错：顶层所有「纯 str」自由文本字段（player_intent / auto_outcome_reason 等）被写成
        # dict/list/标量 → 就地转字符串，保住整份计划不因某字段形状错误被整体丢弃回退旧流程。
        return _coerce_str_fields(cls, data)

    @model_validator(mode="after")
    def _combat_owns_resolution(self):
        """结算优先级与互斥：结构化战斗自行结算攻防（开战轮不挂普通检定、不走自动结局）；
        自动结局（success/failure）与掷骰互斥——一旦裁定免检直接判定，就不再 requires_check；
        自定义骰式（1d2/1d6 等）统一归一到 check.notation，绝不误路由成技能检定。"""
        if self.auto_outcome not in ("none", "success", "failure"):
            self.auto_outcome = "none"
        # 意图帧与旧扁平字段双向回填：旧调用方只读 player_intent，新调用方读 intent.goal。
        if not self.intent.goal and self.player_intent:
            self.intent.goal = self.player_intent
        elif self.intent.goal and not self.player_intent:
            self.player_intent = self.intent.goal
        # 条件方案：意图帧里的条件分支随检定挂起，供投骰落地后回灌续写。
        if not self.check.condition_plan and self.intent.condition_plan:
            self.check.condition_plan = self.intent.condition_plan
        norm_notation = dice_runtime.normalize_dice_notation(self.check.notation)
        if not norm_notation and self.check.skill:
            skill_as_notation = dice_runtime.normalize_dice_notation(self.check.skill)
            if skill_as_notation:
                norm_notation = skill_as_notation
                self.check.skill = ""
        if self.player_check_request:
            req_as_notation = dice_runtime.normalize_dice_notation(self.player_check_request)
            if req_as_notation:
                norm_notation = norm_notation or req_as_notation
                self.check.skill = ""
                self.player_check_request = ""
        self.check.notation = norm_notation or ""
        if self.combat.should_start:
            self.requires_check = False
            self.auto_outcome = "none"
            self.check.notation = ""
        elif self.auto_outcome in ("success", "failure"):
            self.requires_check = False
            self.check.notation = ""
        elif self.check.notation:
            self.requires_check = True
            self.check.skill = ""
            self.player_check_request = ""
        return self


def _skill_key(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).lower()


def _scene_mechanism_skills(module: Module | None, session: GameSession | None) -> set[str]:
    """当前场景模组明文 dice_check 机制点的技能名集合（已按 flags 解析成当前样貌）。"""
    if module is None or session is None:
        return set()
    flags = _active_flags(session)
    for scene in module.scenes or []:
        if scene.get("id") != session.current_scene_id:
            continue
        resolved = _resolve_state(scene, flags)
        return {
            _skill_key(ev.get("skill"))
            for ev in (resolved.get("events") or [])
            if isinstance(ev, dict) and ev.get("kind") == "dice_check"
            and str(ev.get("skill") or "").strip()
        }
    return set()


def normalize_check_authority(
    plan: TurnPlan | None, module: Module | None = None, session: GameSession | None = None,
) -> TurnPlan | None:
    """真实 LLM 解析路径的确定性后处理：归一玩家点名申请，并给检定提案定约束力。

    1. 玩家在聊天框点名申请技能（``player_check_request``）→ 归一进 ``plan.check``
       （``requires_check=True``），而不是像以前那样劫持整轮、丢掉计划与复合行动；
    2. 只有下列几类检定是 ``mandated``（硬约束 + 漏发补挂），模型自己写的 authority 一律不作数：
       自定义随机骰（notation）；命中当前场景明文 dice_check 机制点；隐藏线索门控
       （action_matches_clue 且有候选线索）；玩家点名申请的技能；结构化移动的通行门槛（check_skill）。
    3. 其余由快模型自由发挥判出的检定降为 ``advisory``——主 KP 握有完整上下文，可覆写。
    """
    if plan is None:
        return None
    requested = (plan.player_check_request or "").strip()
    if (
        requested and not plan.check.notation.strip()
        and not plan.combat.should_start
    ):
        plan.requires_check = True
        plan.auto_outcome = "none"
        plan.check.skill = requested
    if not plan.requires_check:
        return plan
    check = plan.check
    skill = _skill_key(check.skill)
    mandated = bool(
        check.notation.strip()
        or requested
        or (skill and skill in _scene_mechanism_skills(module, session))
        or (plan.clue_policy.action_matches_clue and plan.clue_policy.candidate_clue_ids)
        or (skill and any(_skill_key(m.check_skill) == skill for m in plan.scene_policy.moves))
    )
    check.authority = "mandated" if mandated else "advisory"
    return plan


def _visible_scene_ids(session: GameSession) -> set[str]:
    nav = session.navigation
    visible = set(nav.visited_scenes if nav else [])
    if session.current_scene_id:
        visible.add(session.current_scene_id)
    return visible


def _filter_visible_items(items: list[dict] | None, visible_scene_ids: set[str]) -> list[dict]:
    if not items:
        return []
    result = []
    for item in items:
        location = item.get("location") or item.get("initial_location")
        if location and location not in visible_scene_ids:
            continue
        result.append(item)
    return result


def _vitals(character: Character) -> dict[str, Any]:
    """当前 HP / SAN 读数——「这个人还剩多少」是裁定绕不开的处境背景。

    此前规划器只看得到 ``status``（active / major_wound / …）这个粗档，读不出「只剩 2 点血」
    「SAN 掉到 15」。于是它既写不出「你快撑不住了」这种该有的预警，也无从判断角色此刻的
    行动能力是不是真的受了影响——只能一律按满状态裁定。
    """
    system_data = character.system_data or {}
    hp = system_data.get("hitPoints") or {}     # 建卡时的键名，别写成 hp
    sanity = system_data.get("sanity") or {}
    out: dict[str, Any] = {}
    if hp.get("current") is not None:
        out["hp"] = hp.get("current")
        out["hp_max"] = hp.get("max")
    if sanity.get("current") is not None:
        out["san"] = sanity.get("current")
        out["san_max"] = sanity.get("max")
    madness = system_data.get("madness") or {}
    if madness.get("label"):
        out["madness"] = f"{madness.get('label')}（还有 {madness.get('turns_left', '?')} 回合）"
    return out


def _compact_player(character: Character) -> dict[str, Any]:
    return {
        "id": character.id,
        "name": character.name,
        "rule_system": character.rule_system,
        "status": character.status,
        "vitals": _vitals(character),
        "skills": character.skills or {},
        "base_attributes": character.base_attributes or {},
        # 随身物品是**权威库存**：没有它，规划器无从判断玩家「我掏出灯塔备用钥匙」是真有还是
        # 现编，只能装作没看见——玩家于是永远不知道自己身上到底有没有那件东西。给了它才谈得上
        # false_claim 的裁定。武器另存在 system_data.weapons（战斗结算从那里读），必须一并给，
        # 否则会把角色卡上白纸黑字的撬棍误判成现编。
        "inventory": [
            {"name": it.get("name", ""), "qty": int(it.get("qty") or 1), "kind": it.get("kind", "")}
            for it in ((character.system_data or {}).get("inventory") or [])
            if (it or {}).get("name")
        ] + [
            {"name": w.get("name", ""), "qty": 1, "kind": "weapon"}
            for w in ((character.system_data or {}).get("weapons") or [])
            if (w or {}).get("name")
        ],
    }


def _party_positions(
    session: GameSession, module: Module, player_char: Character, teammates: list[Character],
) -> list[dict[str, Any]]:
    """各成员所在场景与由此可直达的邻居——规划器据此判断「穿过那道拱门」通往哪里。"""
    out = []
    for char in [player_char, *teammates]:
        sid = session_service.get_char_location(session, char.id)
        out.append({
            "name": char.name,
            "scene_id": sid,
            "neighbors": session_service.scene_neighbors(module, sid),
        })
    return out


def _compact_events(events: list[Any]) -> list[dict[str, Any]]:
    compacted = []
    for event in events[-8:]:
        compacted.append({
            "type": getattr(event, "event_type", None) or getattr(event, "type", None),
            "speaker": getattr(event, "actor_name", None) or getattr(event, "speaker", None),
            "content": getattr(event, "content", "") or "",
        })
    return compacted


def _event_brief(event: Any) -> dict[str, Any]:
    return {
        "type": getattr(event, "event_type", None) or getattr(event, "type", None),
        "speaker": getattr(event, "actor_name", None) or getattr(event, "speaker", None),
        "content": getattr(event, "content", "") or "",
    }


def _current_turn_inputs(events: list[Any]) -> list[dict[str, Any]]:
    """本轮（上一段 KP 旁白之后）玩家方的 action / dialogue 原文——与上轮事件明确隔离，
    规划器据此判本轮意图，不会把上一轮的话当成这一轮的宣言。"""
    return [
        _event_brief(e) for e in event_store.current_turn_events(events)
        if (getattr(e, "event_type", None) or getattr(e, "type", None)) in ("action", "dialogue")
        and (getattr(e, "content", "") or "").strip()
    ]


def _last_kp_narration(events: list[Any]) -> str:
    """最近一段 KP 旁白全文（不受 recent_events 8 条窗口截断）——KP 刚抛出的岔路、选项或提问
    是判读本轮意图的直接上下文。"""
    for e in reversed(events):
        if (getattr(e, "event_type", None) or getattr(e, "type", None)) == "narration":
            return getattr(e, "content", "") or ""
    return ""


def build_turn_plan_messages(
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[Any],
    teammates: list[Character] | None = None,
    rules_lookup_enabled: bool = False,
    rule_excerpts: list[dict] | None = None,
    rule_options_block: str = "",
    pre_turn_only: bool | None = None,
) -> list[dict]:
    """构建 KP 回合规划器消息。

    ``pre_turn_only``（缺省读设置 ``split_bookkeeper``）：叙事前只做意图与门控裁定——
    物品增减、剧情标志、结局、大失败反噬、非常规伤害与导演节奏的说明与输入一并移出，
    交给叙事后的 ``run_post_turn_bookkeeper`` 按已发生的事实结算。

    规划器需要看到线索触发条件，但仍遵守运行时可见场景边界，避免提前读取
    玩家尚未到达区域的线索；场景/NPC 先按已激活 flags 解析成「当前样貌」——
    与 ``build_kp_context`` 用同一套 ``_active_flags``/``_resolve_state``，
    避免 planner 看到的画像和 KP 实际收到的不一致（如 NPC 位置/秘密因剧情变化）。
    """
    if pre_turn_only is None:
        pre_turn_only = split_bookkeeping_enabled()
    flags = _active_flags(session)
    resolved_scenes = [_resolve_state(scene, flags) for scene in (module.scenes or [])]
    # 模组 NPC + 已转正的临场 NPC 一并作为正典，进 visible_npcs / canonical_npcs
    _npc_defs = (module.npcs or []) + world_memory.promoted_npc_cards(session.world_state or {})
    resolved_npcs = [_resolve_state(npc, flags) for npc in _npc_defs]
    # 事件闸门：绑定在未触发剧情事件上的 NPC 处于蛰伏，规划器不得让它行动/开战
    dormant = scene_kind.module_dormant_npcs(module, flags, session.world_state)

    visible_ids = _visible_scene_ids(session)
    visible_clues = _filter_visible_items(module.clues, visible_ids)
    visible_npcs = _filter_visible_items(resolved_npcs, visible_ids)
    current_scene = next(
        (scene for scene in resolved_scenes if scene.get("id") == session.current_scene_id),
        None,
    )
    # 场景连通：当前场景可直达的邻居（模组建了 connections 图才非空）。
    # scene_change 的确定性校验以同一张图为准——planner 别裁定不连通的切换。
    scene_neighbors = session_service.scene_neighbors(module, session.current_scene_id)
    teammates = teammates or []
    # 线索台账：已发现的线索不再是 candidate——known 的直接标记 discovered，
    # 并把台账整体给 planner 做 clue_policy 判断输入（partial 的可升级为完整揭示）。
    clue_ledger = world_memory.discovered_clue_status(session.world_state or {})
    payload = {
        "module": {
            "title": module.title,
            "rule_system": module.rule_system,
            "description": module.description,
        },
        "session": {
            "current_scene_id": session.current_scene_id,
            "world_state": session.world_state or {},
            "rules_lookup_enabled": rules_lookup_enabled,
        },
        "current_scene": current_scene,
        "scene_neighbors": scene_neighbors,
        # 各成员此刻的确定性位置：移动从**移动者自己所在的场景**出发，不一定是 current_scene。
        "party_positions": _party_positions(session, module, player_char, teammates or []),
        # 全局场景事实只用于防止把关键物品/NPC/事件搬到当前场景；不带 events 与线索正文，
        # 既给规划器位置锚点，又不让未访问场景的可揭示细节进入 candidate_clue_ids。
        "canonical_scene_facts": [
            {
                "id": scene.get("id", ""),
                "title": scene.get("title") or scene.get("name", ""),
                "description": (scene.get("description") or "")[:160],
            }
            for scene in resolved_scenes
            if scene_kind.is_location(scene)
        ],
        # 剧情事件：按条件触发的段落（不是地点）。未触发的条件没满足前不得让它发生
        "pending_events": [
            {
                "title": scene_kind.event_title(e),
                "when": e.get("when", ""),
                "npcs": e.get("npcs", []),
            }
            for e in scene_kind.pending_events(module.scenes, flags)
        ],
        # 尚未触发的剧情钩子（模组 triggers + 剧情事件）：判断本轮是否满足条件、该置哪个标志
        "plot_hooks": plot_progress.pending_hooks(module, flags),
        # 幕后真相：全局裁定依据（线索该不该给、NPC 反应、危险判断都以真相为锚）
        "truth": (getattr(module, "truth", "") or "").strip(),
        # 结局分支：判「本轮是否已抵达终局」的唯一依据（空 = 该模组没写结局，永远不判）。
        # 已抵达过的不再重复判（world_state.ending_reached 幂等）。
        "endings": [
            {
                "id": e.get("id", ""),
                "name": e.get("name", ""),
                # v3 的 when 是 {text, expr}；规划器只需要可判定的一句话
                "when": (
                    (e.get("when") or {}).get("text", "")
                    if isinstance(e.get("when"), dict)
                    else (e.get("when") or "")
                ),
            }
            for e in (getattr(module, "endings", None) or [])
            if isinstance(e, dict) and e.get("id")
        ] if not (session.world_state or {}).get("ending_reached") else [],
        "player": _compact_player(player_char),
        "teammates": [_compact_player(teammate) for teammate in teammates],
        # 本轮输入与上一段 KP 旁白单独成段：recent_events 只保留最近 8 条且混着上轮的话，
        # 判本轮意图以 current_turn 为准、以 last_kp_narration 为 KP 刚抛出的局面。
        "current_turn": _current_turn_inputs(events),
        "last_kp_narration": _last_kp_narration(events),
        "recent_events": _compact_events(events),
        "visible_npcs": [
            {
                "id": npc.get("id", ""),
                "name": npc.get("name", ""),
                "description": npc.get("description", ""),
                "personality": npc.get("personality", ""),
                "secrets": npc.get("secrets", []),
                "location": npc.get("location") or npc.get("initial_location", ""),
                # goals 是模组写明的**行为动机**（「攻击并杀死一切发出声音的活物」），
                # 也是判断「这东西此刻该不该动手」的唯一依据。此前只喂给幕后推演，
                # 玩家在场的当轮反而看不到——于是怪物永远只会被动挨打。
                "goals": npc.get("goals", []),
                **(
                    {"status": "蛰伏：待剧情事件「" + "、".join(
                        scene_kind.event_title(e) for e in dormant[npc["id"]]
                    ) + "」触发前不得行动、不得开战"}
                    if npc.get("id") in dormant else {}
                ),
            }
            for npc in visible_npcs
        ],
        "visible_clues": [
            {
                "id": clue.get("id", ""),
                "name": clue.get("name", ""),
                "description": clue.get("description", ""),
                "location": clue.get("location", ""),
                "trigger_condition": clue.get("trigger_condition", ""),
                "discovered": bool(
                    clue.get("discovered", False)
                    or clue_ledger.get(clue.get("id", "")) == "known"
                ),
            }
            for clue in visible_clues
        ],
        "clue_ledger": clue_ledger,
        # 正典 NPC 名单（含已转正的临场 NPC；speakers/nudge 只能用这些名字）+
        # 未转正的临场龙套名单（不得带线索/推剧情）
        "canonical_npcs": [npc.get("name", "") for npc in visible_npcs if npc.get("name")],
        "improvised_npcs": [
            str(n).strip()
            for n, e in ((session.world_state or {}).get("improvised_npcs") or {}).items()
            if str(n).strip()
            and not (isinstance(e, dict) and (e.get("card") or {}).get("id"))
            and world_memory.improvised_confirmed(str(n), e)
        ],
    }

    if pre_turn_only:
        # 剧情钩子与结局只服务事后记账（set_flags / ending），事前不必喂、也不该让它抢跑。
        payload.pop("plot_hooks", None)
        payload.pop("endings", None)

    # 导演信号：确定性算出的节奏经营提示（冷场/卡关/单调/未解悬念），作为规划器输入。
    # 规划器据此产出 direction（怎么讲、给谁戏份、如何解卡），不影响世界状态。
    # 拆分记账时 direction 由上一轮事后记账器产出（world_state.next_direction），这里不再计算，
    # 顺便把 director_signals 挪出首字关键路径。
    director_block = ""
    signals = None
    if not pre_turn_only:
        all_names = [player_char.name] + [t.name for t in teammates]
        signals = director_signals.compute_signals(
            events, module, session.world_state or {}, all_names,
        )
    if signals is not None and (signals.has_actionable() or signals.unresolved_threads):
        director_block = (
            "\n\n导演信号（用于产出 direction 字段；这些只影响叙事节奏与戏份分配，"
            "绝不能凭此替玩家行动或直接判定检定成功）：\n" + signals.to_prompt()
        )

    messages = [
        {
            "role": "system",
            "content": (
                "你是 TRPG 的 KP 回合规划器。你的任务不是写叙事，而是先判断本轮裁定："
                "玩家意图、是否需要检定、可揭示线索、NPC 反应、场景变化、安全边界，"
                "是否必须切入结构化战斗，是否已抵达模组结局，"
                "以及导演层的节奏经营 direction。direction 的字段格式必须严格遵守："
                "pacing 只能是 \"hold\"/\"tighten\"/\"release\" 三者之一（不是句子）；"
                "spotlight 是角色名的**数组**（如 [\"伊芙琳\"]，无则 []）；"
                "nudge、foreshadow 是字符串（无则 \"\"）。"
                "只输出一个 JSON object，不要输出 Markdown。"
                "JSON 的**第一个键必须是 intent**：先把玩家本轮整句话拆成结构化意图，"
                "再据此做其余裁定。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请基于以下运行时资料生成本轮裁定计划。"
                "线索只有在玩家行动匹配 trigger_condition 时才可进入 candidate_clue_ids。"
                "不得使用 visible_clues 以外的线索。"
                "canonical_scene_facts 是仅供裁定防矛盾的全局正典位置索引，不代表玩家已经知道："
                "若其中明确把物品、NPC 或事件放在其他场景，当前场景里的猜测和任何成功检定都不能"
                "把它搬来或复制；此时绝不能写入 items_gained，narration_brief 应要求排除错误猜测或只给"
                "不泄密的正确方向。骰子只决定发现多少，不能改写世界原本是什么。"
                "clue_ledger 是玩家已掌握线索的台账：status=known（或 discovered=true）"
                "的线索已完全揭示，不得再进入 candidate_clue_ids；"
                "status=partial 的仅在玩家行动继续深入时可作为升级揭示的 candidate。"
                "<<BK>>"
                "endings 是模组写明的结局分支：**只有**玩家本轮的行动或本轮已发生的事实"
                "确凿地满足了其中某条的 when 条件时，才填 ending.reached_id 为那条的 id "
                "并在 ending.reason 里一句话说清凭什么算达成；不确定、只是接近、或玩家只是"
                "在讨论/犹豫，一律留空。id 必须来自 endings 列表，不得自创。endings 为空 → "
                "永远留空。判定抵达结局不影响本轮其他裁定（该掷的骰照掷、该开的战照开）。"
                "<</BK>>"
                "check.skill 除技能名外也可以是九维属性中文名"
                "（力量/体质/体型/敏捷/外貌/智力/意志/教育/幸运；灵感=智力、知识=教育）——"
                "玩家行动没有贴切技能时选最相关的属性。"
                "导演信号显示卡关时，应主动裁定一次灵感/教育/相关知识检定作为解卡手段"
                "（requires_check=true，并让 direction.nudge 与之呼应：成功给一点方向、"
                "失败不给或给误导），不要干等玩家自己想起来申请。"
                "但主动裁定仅限被动/本能类（感知/抗性/灵光/SAN）；心理学、话术、图书馆使用等"
                "**主动运用型技能**只能因应玩家自己的宣言裁定，玩家没说要用就不发——那是替玩家行动。\n"
                "player.vitals / teammates[].vitals 是各人此刻的 HP、SAN 与疯狂发作读数。"
                "**它不是放水的理由——绝不能因为血少就凭空降低难度**（暗中改概率一旦被玩家察觉，"
                "整个骰子系统就不可信了；要让他有退路，正当做法是给出路而非改数字）。它的用处只有三条："
                "① 危险要摆到明面：快撑不住时 narration_brief 应写出角色自己感受得到的征兆"
                "（视野发黑、手抖、耳鸣），不能等人死了才让玩家知道情况有多糟；"
                "② 状态确实会削弱行动能力：重伤、濒死的角色做需要稳、准、专注的事"
                "（攀爬、射击、锁匠、话术）该给 penalty=1，这是如实反映处境，不是惩罚玩家；"
                "临时疯狂发作波及的技能系统已自动加惩罚骰，**不要**再为疯狂给 penalty；"
                "③ 濒死或 SAN 濒临见底时，direction.nudge 应给一条**明确的脱身出路**"
                "（哪扇门能退、谁能拉他一把、什么东西能顶一下），而不是继续加压。\n"
                "【第一步：填 intent（意图帧）——其余一切裁定都以它为准】\n"
                "只读 current_turn（本轮玩家方原文），以 last_kp_narration（KP 上一段刚抛出的局面、"
                "岔路、提问）为语境；recent_events 只作背景，不要把上一轮的话当成本轮宣言。\n"
                "· intent.mode：action=常规行动（观察/操作/移动/用物品）；dialogue=纯交谈/表态；"
                "table_roll=桌面机制申请（自定义随机骰，或明确点名的技能/属性检定）；"
                "conditional_plan=带前置条件的行动计划；question=只是确认局势/环境细节、无新动作；"
                "mixed=复合回合。\n"
                "· intent.goal：先剥掉口语修饰（「看直觉了」「顺便」「碰碰运气」「我觉得」），"
                "用一句话写出玩家真正想达成的事；intent.target_refs：指向的具体物件/人物/出口原词。\n"
                "· intent.condition_plan：玩家写了条件分支时，精确摘录「条件 -> 对应行动」"
                "（如「掷出1 -> 走大路；掷出2 -> 走小路」「门后没动静 -> 直接推门进去」）；没有就 \"\"。\n"
                "· intent.is_ambiguous / ambiguity_reason：只有当行动对象或是否立刻执行存在**真歧义**、"
                "且误判会明显背离玩家本意或造成不可逆后果时才为 true（如现场两扇都没探索过的门、"
                "玩家只说「我推门进去」）；95% 以上的回合意图清楚，保持 false。\n"
                "检定提案的约束力（check.authority）由系统按确定性规则判定，你不用填。\n"
                "【准确辨别玩家意图——先读懂玩家整句话到底想干什么，绝不按单个关键词反射】\n"
                "· **自定义随机决定骰 vs CoC 技能/属性检定**：当玩家明确申请掷一颗纯随机骰"
                "（如 `1d2`、`1d3`、`1d6`、`NdM`、抛硬币、抽签来决定选哪条路/做什么，"
                "常附带条件分支如「丢到1就往大路走，否则往小路走」）：这**不是**技能或属性检定，"
                "**绝不能**把 `1d2` 偷换成 `check.skill=\"幸运\"` 或填进 `player_check_request`！"
                "正确裁定：`requires_check=true`，`check.notation=\"1d2\"`（规范骰式），"
                "`check.skill=\"\"`，`check.reason` 简明写出点数对应方案（如「1 往大路走，2 往小路走」），"
                "`player_check_request=\"\"`；骰子落地前条件尚未满足，`scene_policy.moves` 记为 "
                "`stance=\"conditional\"`（不提前切场景），`narration_brief` 写明"
                "「直接挂出掷骰卡，不要复读上一轮已经描写过的环境」。\n"
                "· **口语/语气词 ≠ 申请检定**：像「这个时候就看直觉了」「碰碰运气」「听天由命」"
                "「我仔细听听他怎么说」「我觉得他有点怪」只是角色口吻或随口表态，必须按整句话的"
                "真实目标判断，绝不因为出现「直觉/运气/看看/听听」就硬塞 `幸运`/`灵感`/`侦查`/`聆听`。\n"
                "· **条件行动先定条件再执行**：玩家说「丢到1就…否则…」「如果没发现我就…」时，"
                "前置掷骰/检定未落地前不抢跑执行后续分支。\n"
                "【检定裁定准则——决定是否检定 / 选什么技能 / 难度与奖惩骰的核心，按顺序问自己】\n"
                "(0) 这件事是不是**普通人凭正常感官、基本常识或手头工具就能直接做到**的日常行动？\n"
                "  先做**失败合理性检验**——反问「如果这次检定失败了，合理的后果是什么？」"
                "若失败只会变成「打着手电盯着自己脚下，却看不清地面情况」「看着一串清晰脚印，"
                "却分不清鞋尖朝哪边来」这类荒谬结果，或者失败根本没有实质后果，就**绝不要检定**："
                "判 requires_check=false、auto_outcome=none，让 KP 直接描写当前光线与距离下"
                "一眼可见的环境事实。**严禁动词/名词关键词反射**，按技能真实门槛判断：\n"
                "  · 侦查 ≠ 普通看一眼：拿手电照脚下或周围地面、扫视亮着的房间看清路况与摆在明面上的"
                "物件或明显痕迹 → 不检定；只在搜寻**刻意藏匿、伪装或极细微易漏**的细节（暗格、"
                "夹缝字条、微弱刻痕），或玩家针对性细查命中需检定触发的隐藏线索时才用侦查。"
                "场景里有隐藏线索但玩家只是泛泛照亮脚下/扫视四周 → 仍判 requires_check=false，"
                "在 narration_brief 里写明只描述表层可见环境、不泄露隐藏线索；\n"
                "  · 追踪 ≠ 看脚印朝向：看眼前清晰脚印的鞋尖朝向与来去方向、顺明显泥泞足迹走几步 → "
                "不检定；只在**痕迹模糊、断续、被雨雪冲刷或杂乱交错**中辨别并持续追寻，或推断"
                "足迹留下的时间、人数、负重、步态伤势等专业判断时才用追踪；\n"
                "  · 同理：明显声响不用聆听（隔墙/微弱难辨才用）、读眼前单页文字或薄日记不用图书馆使用"
                "（海量档案书堆中检索才用）、肉眼可见的发抖慌张不用心理学（对方刻意掩饰才用）、"
                "顺大路或路标走不用导航（荒野迷雾/复杂迷宫辨向才用）、对方本来愿意答的日常问话不用"
                "说服/话术（对方有抵触或不情愿才用）。\n"
                "(1) 跨过日常门槛后，结果是否**既不确定、两种走向又都有戏**？若在当前虚构态势下"
                "某个结果已成定局，就别掷骰：\n"
                "  · 玩家的处置让成功没有悬念（极贴切的现实话术 / 恰当的道具或环境优势达成目的）→ "
                "requires_check=false、auto_outcome=success，auto_outcome_reason 一句话说清凭什么免检；\n"
                "  · 当前态势让这次尝试注定落空（刚弄出巨响、已被锁定却仍想潜行）→ "
                "requires_check=false、auto_outcome=failure，auto_outcome_reason 说清为何必败。\n"
                "(2) 若确需掷骰，用**虚构态势**调节难度与奖惩骰（映射到有界档位，别自由捏目标值）：\n"
                "  · 明显有利（充分准备 / 工具到位 / 对方已松动 / 角度极佳）→ check.bonus=1，或 difficulty 降档；\n"
                "  · 明显不利（负伤 / 黑暗 / 嘈杂 / 目标已警觉 / 时间紧迫 / 行踪刚暴露）→ check.penalty=1，"
                "或 difficulty 升到 hard / extreme——**同一个不利因素只选其一**，难度和惩罚骰都用时"
                "必须是两件不同的事，并在 check.modifier_reason 写明惩罚骰的那件（否则系统丢掉惩罚骰）；"
                "给了 bonus/penalty 就填 check.modifier_reason；"
                "check.reason 一句话写清依据（只用玩家此刻已知的感官或行动表述，绝不写未揭示的怪物/NPC 名、"
                "剧情事件标题或未发现线索名，免得被带进投骰卡剧透）。\n"
                "两条原型：①玩家用手机弄出巨响、把『循声辨位』的怪引来后还想潜行——声音已暴露位置，"
                "应 penalty 或 difficulty=extreme，甚至 auto_outcome=failure；②玩家用切中 NPC 动机、"
                "有理有据的现实话术说服对方——应 bonus / 降档，足够精彩则 auto_outcome=success 免检。\n"
                "auto_outcome 只用于结果**真的没有悬念**时；只要还有翻盘余地就掷骰——好 RP 给奖励骰 / 降档，"
                "而非直接判成功，尤其高风险场景别让口才碾平一切。\n"
                "combat.should_start 在两类情形为 true：① 玩家或 NPC 已明确发起会造成伤害的攻击、"
                "双方即刻进入敌对交锋；② **在场敌对 NPC 的开战条件被本轮行动满足**——照 visible_npcs 的 "
                "goals / description 判断（如目标写着「攻击一切发出声音的活物」而玩家弄出了巨响、"
                "写着「见到闯入者即扑杀」而玩家撞进了它的地盘）。**别等玩家先动手**：怪物有它自己的动机，"
                "条件成立就该由它发起。**例外**：visible_npcs 里 status 标「蛰伏」的 NPC 绑定在"
                "未触发的剧情事件上（见 pending_events），事件条件满足前它不行动、不开战，"
                "也不得把它列进 enemies。"
                "威胁、戒备、瞄准、谈判，或敌对 NPC 的条件并未被满足时，保持 false。开战时 enemies 必须列出本轮实际参战敌方的名字，"
                "优先使用 visible_npcs 中的原名，trigger 用一句话说明开战原因。结构化战斗会自行结算攻击，"
                "因此规划开战时不要再把本次攻击裁定为普通 dice_check。\n"
                "<<BK>>"
                "combat_damage.trigger 在**战斗中玩家用引擎没建模的非常规/范围攻击命中敌人**时为 true："
                "燃烧弹/汽油弹泼火、群体波及、环境伤害（爆炸/塌方砸中）等（普通单体武器攻击走战斗面板、"
                "不在此列）。命中已由先前的投掷/攻击检定判定，这里只列后果：targets 填被波及的敌人名"
                "（用战斗态里的名字）；已知投掷武器填 weapon（如「莫洛托夫鸡尾酒」，系统查表拿 2D6 烧）、"
                "否则填 formula 骰式；burning=是否点燃。后端会让玩家亲手掷这份伤害、应用到所有波及敌人，"
                "不靠 KP 叙述扣血。\n"
                "<</BK>>"
                "current_scene.events 若非空，列出的是**模组明文规定的机制点**（进入场景所见/"
                "特定行动触发的理智检定、技能检定、伤害）：情景命中时**必须**按其规定裁定，数值照抄——"
                "san_check 的 san_loss 规格直接作为 sanity 的 success_loss/failure_loss，damage 的骰式"
                "直接作为伤害；有 events 依据时绝不用下面的通用建议档另行估值，也绝不漏掉。\n"
                "场景机制点的 note/trigger 若明确写了‘全员/全体/所有调查员/每名角色’等群检范围，"
                "check.chars 必须填‘在场’（或‘全体’）；单人机制点保持为空。不要因为玩家是主角"
                "就把明文规定的全员检定缩成主角检定。\n"
                "sanity.trigger 在**本轮有角色目睹或得知会动摇心智的恐怖**时为 true："
                "尸体/血腥惨状/怪物/超自然异象/亵渎的神话真相等；仅世俗惊吓（普通打斗、坏消息、"
                "寻常尸体已见过）不触发。true 时给 source（恐怖源标识，如「墓室腐尸」，同一源只检一次）、"
                "success_loss/failure_loss（按冲击：尸体 0/1d3，血腥或怪物 1/1d6，强大神话生物 1d6/1d20），"
                "witnesses 缺省=在场全体。后端会据此确定性发理智检定，不靠 KP 记得。\n"
                "<<BK>>"
                "mishap.trigger 仅在**本轮玩家掷出大失败、且其所做动作本身有身体危险**时为 true："
                "踢/扑正在燃烧或爆裂之物、攀高/走不稳结构、持械或搏斗、玩火电毒、强行破障等——大失败令"
                "危险反噬自身。true 时给 hp_delta（负整数，轻度反噬 -1~-3 如灼烧/擦碰/割伤，重度 -4~-6 如"
                "跌落/大面积灼伤）、target（受伤者，缺省=本轮掷骰玩家）、reason（一句话缘由）。后端据此确定性"
                "扣 HP，不靠 KP 记得。**非身体危险的大失败不触发**（图书馆/话术/侦查等失败只是没结果或误导，"
                "不掉血）；非大失败一律 false。\n"
                "<</BK>>"
                "<<BK>>"
                "items_gained/items_lost：本轮玩家**确实**获得或失去/用掉/损毁的物品——后端据此"
                "确定性增减库存，不靠 KP 记账。每项给 name、qty（缺省 1）、who（获得/失去者角色名，"
                "缺省=本轮行动玩家）；获得时 kind 可选 consumable/gear/key/document。只记**已然发生**"
                "的（捡起、被给、用掉最后一根火柴、绳子被割断）；仅打算拿、还没到手的不记。"
                "**本轮 requires_check=true 时，被这次检定门控的收获一律不填 items_gained**"
                "（扒窃要过敏捷、撬箱要过锁匠——检定还没掷，东西凭什么已经到手）；"
                "后端会等检定通过后再入库，失败则不给。\n"
                "<</BK>>"
                "false_claim：玩家把「自己身上有某物」或「此前发生过某事」当既定事实写进宣言，"
                "但 player.inventory（权威随身清单，此外一律没有）与已发生的事件流里**并无此物此事**"
                "时，填一句说明（如「玩家声称掏出灯塔备用钥匙，但其随身物品里没有钥匙，剧情中也"
                "从未获得过」）。KP 会据此当场在叙述里否掉。判定从严也从实：\n"
                "  · 清单里没有的**具体物件**（钥匙/枪/证件/药）→ 填；\n"
                "  · 记者有笔记本、猎人有猎刀这类**职业常识随身小物**，以及衣服/鞋/口袋本身 → 不填，"
                "别为难玩家；\n"
                "  · 玩家只是**打算/提议/回忆不确定的事**（「要是我带了钥匙就好了」）→ 不填。\n"
                "无虚假声称就留空 \"\"。\n"
                "scene_policy.moves：本轮玩家方角色**宣告的空间移动**，每个去向一项，没有就 []。"
                "后端会按原话与连通/出口证据复核后才落位，所以如实分类、别替玩家决定："
                "actors=宣告移动的角色名（「我们一起」可含 AI 队友；**绝不替没表态的其他真人玩家决定**）；"
                "stance=act（行动宣言：「我抛下队友从拱门钻进去」「我要从拱门钻进去」都是——「我要」不是商量）"
                "/discuss（商量或提问：「我们要不要进去？」）/conditional（条件未满足：「如果门开了我就进去」）"
                "/approach（只是走近、观察出口，人仍在原空间）——stance **只看移动者本人的原话**："
                "队友或 NPC 的劝阻、警告、请他等一等不会撤回他的行动宣言，除非他本人改口"
                "（「好吧，我先等等」）；别人的话只影响别人自己去不去；exit=玩家口中的出口原词"
                "（「拱门」「墙洞」「那道门」，没提就空）；target=经该出口通往的场景 id——依据移动者所在场景"
                "（party_positions）的描述、scene_neighbors 与已展示的叙述判断，玩家不必说出房间正式名称；"
                "去向不唯一或没有依据就留空，不要把「门」随手指到某个相邻场景；solo=明确独行"
                "（独自/抛下队友/你们留在这）；blocked=通道封闭或有障碍、**无论检定成败**此刻都过不去时写原因；"
                "check_skill=通过前须先过的检定（攀爬/力量等，无需检定留空；需要时同时照常填 requires_check/check）；"
                "blocked 与 check_skill **二选一**：检定成功就能过去（推开石板、爬上洞口）只填 check_skill；"
                "填了 blocked 就是检定也无济于事，不要再为通过它要求检定；"
                "shared_check 只在这次检定是**解除一道共同障碍**（撬开门锁、推开石板、打开机关，一人成功全员可过）时"
                "为 true；各自攀爬/挤过去这类个人通行检定一律 false（每人按自己的结果）。"
                "多名真人同轮去不同地方就分成多项。\n"
                "scene_policy.scene_change：兼容字段——moves 里有一项 stance=act、target 明确且无阻挡时，"
                "把同一个 target 也填在这里；商量/条件句/走近/去向不明一律不填，留空表示本轮仍在原场景。"
                "<<BK>>"
                "scene_policy.set_flags / clear_flags / flag_reason：plot_hooks 是模组写明的、"
                "**尚未触发**的剧情钩子（when=触发条件）。本轮事件（含玩家行动与 recent_events 里"
                "已发生的事）**确实满足**了某个钩子的 when 时，把它的 set_flags（及 clear_flags）"
                "原样填进来，flag_reason 用一句话写明满足条件的依据（哪件事、谁做的）。"
                "只能取 plot_hooks 里出现过的标志名，不得自造；条件只是可能/即将满足、玩家仅在"
                "讨论或打算时一律不填——宁可晚一轮，不可抢跑。后端会据此确定性记录剧情进度。\n"
                "<</BK>>"
                "scene_neighbors 非空时目标还须与当前场景**连通**（相邻可直达；更远的连通地点须玩家"
                "实际走过去、叙事途经）——与之不连通的场景绝不填，系统也会拒绝这样的切换。\n"
                "player_check_request：玩家本轮是否在**明确申请**做某个**点名的 CoC 技能/属性检定**"
                "（如「我要投侦查」「让我用心理学看看他说的是真是假」「申请过一个灵感」）？"
                "是 → 填该技能/属性名（系统会把它并入本轮检定，整轮其余行动仍照常裁定）；"
                "若玩家没有点名具体 CoC 技能/属性（只说了普通行动、口语「看直觉」"
                "「碰运气」，或申请 `1d2`/`1d6` 等自定义随机决定骰），以及战斗攻击宣言"
                "（那走 combat.should_start），一律留空 \"\"——自定义随机骰走 check.notation，"
                "普通行动是否需要检定走 requires_check。\n"
                "rule_query：当本轮裁定涉及你**没有十足把握的具体规则**时（特殊检定的精确用法、"
                "武器/法术数值、战斗细则、状态效果、疯狂症状表等），填一句要查的规则关键词"
                "（如「霰弹枪 抵近 伤害」「潜行 对抗 侦查」）——系统会据此检索规则书原文供裁定与叙事；"
                "对裁定有把握、或纯角色扮演回合则留空 \"\"。拿不准就填，宁可查一次也别凭印象编数值。\n"
                "npc_policy.speakers 与 direction.nudge 里的 NPC **只能用 canonical_npcs 里的名字**；"
                "improvised_npcs 是 KP 此前临场添加的龙套——**绝不安排他们携带线索、透露情报或推动剧情**，"
                "最多作为氛围出现，追问时指回模组内容。\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + director_block
                + _rule_block(rule_excerpts)
                + (f"\n\n{rule_options_block}" if rule_options_block else "")
            ),
        },
    ]
    user = messages[1]["content"]
    if pre_turn_only:
        messages[0]["content"] = _PRE_TURN_SYSTEM
        user = _BOOKKEEPING_SPAN_RE.sub("", user)
    messages[1]["content"] = user.replace("<<BK>>", "").replace("<</BK>>", "")
    return messages


_BOOKKEEPING_SPAN_RE = re.compile(r"<<BK>>.*?<</BK>>", re.S)

#: 拆分记账模式下事前规划器的系统提示：只做意图、检定与风控，记账字段一律留空。
_PRE_TURN_SYSTEM = (
    "你是 TRPG 的 KP 回合规划器（叙事前·意图与门控）。你的任务不是写叙事，而是先读懂玩家本轮"
    "真正想做什么，再裁定：是否需要检定、可揭示线索的门控、NPC 反应、场景移动、安全边界、"
    "是否必须切入结构化战斗、玩家是否虚构了不存在的物品或事实。"
    "物品增减（items_gained/items_lost）、剧情标志（scene_policy.set_flags/clear_flags）、"
    "结局（ending）、大失败反噬（mishap）、非常规伤害（combat_damage）与导演节奏（direction）"
    "由叙事完成后的记账器按实际发生的事实结算——这些字段一律不要填。"
    "只输出一个 JSON object，不要输出 Markdown。"
    "JSON 的**第一个键必须是 intent**：先把玩家本轮整句话拆成结构化意图，再据此做其余裁定。"
)


def split_bookkeeping_enabled() -> bool:
    """是否启用「事前意图规划 + 事后结构化记账」拆分（设置项 split_bookkeeper，默认关）。"""
    return bool(getattr(agent_settings.current(), "split_bookkeeper", False))


def _rule_block(rule_excerpts: list[dict] | None) -> str:
    """把检索到的规则书片段拼成一段「裁定参考」——planner 定检定难度/奖惩骰/SAN 时优先遵照条文，
    而非凭印象。空则返回空串（不注入）。"""
    if not rule_excerpts:
        return ""
    passages = "\n---\n".join(
        (h.get("text") or "").strip() for h in rule_excerpts if (h.get("text") or "").strip()
    )
    if not passages:
        return ""
    return (
        "\n\n规则要点（系统按字面相关度自动预取的规则书原文，非玩家可见；"
        "**召回某条技能说明不代表本轮就必须发起该检定**，是否检定仍先按上方检定裁定准则判断，"
        "确需检定或结算规则时再优先遵照条文而非凭印象）：\n" + passages
    )


def _repair_truncated_json(text: str) -> dict | None:
    """把**被截断**的 JSON 补全成可解析的对象：丢掉末尾那个残缺字段，按嵌套栈补齐闭合符。

    输出被服务端上限截断是常见故障，日志里长这样——JSON 停在半截键上：

        {"intent": "...", "requires_check": true, "check": {...}, "auto_

    此前这种输出整份丢弃、回退旧流程，于是这一轮的线索记账、SAN 裁定、安全边界、开战判断
    全没了。但 TurnPlan 的每个字段都有默认值，前面已经写完的 intent/requires_check/check
    本来完全可用——为一个半截字段丢掉整轮裁定不划算。

    做法：单遍扫描（正确处理字符串与转义），记住最后一个「值刚结束」的安全边界（逗号或
    闭合括号处），截到那里再按当时未闭合的栈补齐。补不出合法对象就返回 None，行为同以前。
    """
    start = text.find("{")
    if start < 0:
        return None
    stack: list[str] = []      # 待补的闭合符，栈顶在末尾
    in_str = esc = False
    cut, cut_stack = -1, []    # 最后一个安全截断点，及该处仍未闭合的栈快照
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            cut, cut_stack = i + 1, list(stack)
        elif ch == ",":
            cut, cut_stack = i, list(stack)   # 逗号处切：其后那个半截字段整个丢掉
    if cut < 0 or not cut_stack:
        return None   # 连一个完整字段都没写完，或整份本就闭合（那不是截断，另有问题）
    candidate = text[start:cut].rstrip().rstrip(",") + "".join(reversed(cut_stack))
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _extract_json_object(raw: Any, salvage_truncated: bool = False) -> dict | None:
    """从 LLM 原始输出里稳健地抠出一个 JSON object。

    模型常不严格遵守 ``response_format=json_object``：可能已是 dict、被 ```json 围栏包裹、
    或在 JSON 前后夹带解释文字。依次尝试：直接用 dict → 剥围栏后整体解析 → 抠出首个 ``{``
    到末个 ``}`` 的子串解析。都不成返回 None，由调用方回退旧流程。

    ``salvage_truncated=True``：再多一步——被输出上限截断时抢救已经写完的字段（见
    ``_repair_truncated_json``）。**只有「半份结果也有用」的调用方才该开**：TurnPlan 每个
    字段都有默认值，救回 intent/check 就够本轮裁定用。校验器那种「判定 + 改写文本」成对
    出现的结果不能开——只救回一个 violated=true、改写文本却没了，比直接放行更糟。
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # 去掉 ```json ... ``` / ``` ... ``` 代码围栏
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 前后夹带了解释文字：抠出最外层大括号范围再试
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    if not salvage_truncated:
        return None
    # 多半是被服务端输出上限截断（停在半截字段上）：抢救已经写完的部分，
    # 而不是为一个残缺字段丢掉整份裁定。
    repaired = _repair_truncated_json(text)
    if repaired is not None:
        logger.warning(
            "LLM 输出被截断（多为服务端输出上限），已抢救出前 %d 个字段：%s",
            len(repaired), "、".join(list(repaired)[:8]),
        )
    return repaired


def _unwrap_plan_envelope(data: dict) -> dict:
    """模型有时把整份计划包进一层外壳：``{"type": "json_object", "decision": {...}}``、
    ``{"action_plan": {...}, "narration_brief": "..."}``（2026-10-25 真实模型验收，34 次规划里 4 次）。

    TurnPlan 会静默忽略不认识的键，外壳不拆就得到一份全默认的空计划——移动、检定、物品全丢，
    还不留日志。某个内层 dict 承载的计划字段比外层多时就拆开，外层独有的计划字段（如
    narration_brief）补进来；内层优先。
    """
    fields = set(TurnPlan.model_fields)
    outer = fields & set(data)
    inner = max(
        (v for v in data.values() if isinstance(v, dict)),
        key=lambda v: len(fields & set(v)), default=None,
    )
    if inner is None or len(fields & set(inner)) <= len(outer):
        return data
    logger.warning(
        "KP 回合规划器把计划包在外壳里（外层键：%s），已拆开使用内层", "、".join(list(data)[:6]),
    )
    return {**{k: v for k, v in data.items() if k in fields and k not in inner}, **inner}


#: 规划器的墙钟预算（秒）。规划器是可选环节：返回 None 就走旧流程，KP 照常叙事。
#:
#: 2026-09-05 鬼屋一局：推进后整局停在「KP 正在思考」半小时。抓包看 planner 那次调用：
#: 服务端 0.5s 回响应头，随后 200s 内流出 3.1 万字 reasoning_content、正文 0 字，且越来越慢——
#: 推理模型对这份 JSON 任务思考失控。同一份请求走 api.deepseek.com 直连 53s 返回；走中转代理时
#: 连 thinking={"type":"disabled"} 都被代理吞掉，客户端关不了思考。所以这里必须自己设上限：
#: 直连 53s 能回，取 120s 留足余量；超过就是失控，再等下去也不会有正文。
PLANNER_TIMEOUT_SECONDS = agent_settings.PLANNER_TIMEOUT_DEFAULT


def planner_timeout_seconds() -> float:
    """生效的规划器超时：设置页显式改过就用它，否则用本模块常量（测试可 monkeypatch）。"""
    options = agent_settings.current()
    return options.overrides.get("planner_timeout_seconds", PLANNER_TIMEOUT_SECONDS)


async def run_turn_planner(llm: Any, messages: list[dict]) -> TurnPlan | None:
    try:
        # 不设上下文预算：规划器的输入（真相、可见 NPC/线索、世界状态、规则条文）都是裁定要用的，
        # 裁掉哪一块都可能让它判错；此前固定 16000 token，规则书改为整条返回后频繁超标，
        # 规划器整轮放弃、回退无计划流程——比多花一点输入 token 糟得多。上限交给模型窗口。
        # 不设 max_tokens 硬上限：推理类模型的 reasoning 会占输出预算，硬上限（原为 1200）会让
        # content 被 reasoning 耗空、返回空串（表现为「原始片段为空」）。交由服务端默认上限。
        bundle = agent_runtime.ContextBundle.from_messages(
            messages, budget_tokens=None, visibility=("kp", "planner"),
            metadata={"agent": "planner"},
        ).fit()
        timeout = planner_timeout_seconds()
        raw = await asyncio.wait_for(
            llm.complete(
                bundle.for_model(),
                temperature=0,
                response_format={"type": "json_object"},
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "KP 回合规划器 %.0fs 未完成，已回退旧流程（多为推理模型思考失控，或中转代理过慢；"
            "把快模型槽位指向直连端点并关闭思考可根治）", timeout,
        )
        return None
    except Exception:
        logger.exception("KP 回合规划器调用失败，已回退旧流程")
        return None

    data = _extract_json_object(raw, salvage_truncated=True)
    if data is not None:
        data = _unwrap_plan_envelope(data)
    if data is None:
        snippet = str(raw)[:200]
        if not snippet.strip():
            logger.warning(
                "KP 回合规划器返回空内容，已回退旧流程（多为推理模型预算被 reasoning 耗尽，"
                "或供应商异常）",
            )
        else:
            logger.warning(
                "KP 回合规划器输出无法解析为 JSON，已回退旧流程；原始片段：%s", snippet,
            )
        return None
    try:
        return _validate_dropping_bad_fields(data)
    except (ValidationError, TypeError, ValueError) as exc:
        logger.warning("KP 回合规划器 JSON 不符合 schema，已回退旧流程：%s", exc)
        return None


#: KP 明确裁定「这次不用掷」的措辞。玩家点名申请的检定若被 KP 这样明说免检，兜底补挂让路
#: （尊重 KP 的裁定权）；其余情形一律补挂。工具循环与旧指令管线共用这一份。
NO_CHECK_PHRASES = (
    "无需检定", "不需要检定", "无须检定", "不必检定", "不用检定", "无需再检定",
    "无需掷骰", "不用掷骰", "不必掷骰", "无需骰", "不用投骰", "无需投骰",
)


# ── 叙事后结构化记账（split_bookkeeper）───────────────────────────────────────

#: 事前规划器在拆分模式下不负责的字段：叙事完成后由记账器按已发生的事实结算。
BOOKKEEPING_FIELDS = ("items_gained", "items_lost", "ending", "mishap", "combat_damage", "direction")


def strip_bookkeeping(plan: TurnPlan | None, world_state: dict | None = None) -> TurnPlan | None:
    """拆分模式：清掉事前计划里的记账字段（模型即便填了也不作数），并接上上一轮记账器
    留下的导演节奏建议（world_state.next_direction）。"""
    if plan is None:
        return None
    plan.items_gained = []
    plan.items_lost = []
    plan.ending = EndingVerdict()
    plan.mishap = MishapPolicy()
    plan.combat_damage = CombatDamage()
    plan.scene_policy.set_flags = []
    plan.scene_policy.clear_flags = []
    plan.scene_policy.flag_reason = ""
    stored = (world_state or {}).get("next_direction")
    plan.direction = DirectionPolicy.model_validate(stored) if isinstance(stored, dict) else DirectionPolicy()
    return plan


class BookkeepingPlan(BaseModel):
    """叙事后记账器的产出：只登记本轮**已经发生**的事实。"""

    revealed_clue_ids: StrList = Field(default_factory=list)  # 本轮叙事里确实摆到玩家面前的线索
    clue_reveal_level: str = "none"   # hint=只露端倪（partial）/ direct=完整揭示（known）
    clue_notes: str = ""
    items_gained: ItemDeltaList = Field(default_factory=list)
    items_lost: ItemDeltaList = Field(default_factory=list)
    set_flags: StrList = Field(default_factory=list)
    clear_flags: StrList = Field(default_factory=list)
    flag_reason: str = ""
    ending: EndingVerdict = Field(default_factory=EndingVerdict)
    sanity: SanityPolicy = Field(default_factory=SanityPolicy)
    combat_damage: CombatDamage = Field(default_factory=CombatDamage)
    next_direction: DirectionPolicy = Field(default_factory=DirectionPolicy)

    @model_validator(mode="before")
    @classmethod
    def _tolerate_wrong_shapes(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for name, field in cls.model_fields.items():
            sub_cls = field.annotation
            if not (isinstance(sub_cls, type) and issubclass(sub_cls, BaseModel)):
                continue
            val = data.get(name)
            if name in data and not isinstance(val, (dict, BaseModel)):
                data[name] = {}
            elif isinstance(val, dict):
                data[name] = _coerce_str_fields(sub_cls, dict(val))
        return _coerce_str_fields(cls, data)


def build_bookkeeper_messages(
    session: GameSession,
    module: Module,
    player_char: Character,
    events: list[Any],
    pre_gen_seq: int,
    teammates: list[Character] | None = None,
    plan: TurnPlan | None = None,
) -> list[dict]:
    """叙事后记账器的输入：本轮玩家输入 + 本轮**已经播出**的旁白/对白/骰子/系统事件。

    记账对象从「猜测模糊输入」变成「整理已发生事实」：线索只记 KP 真的写出来的、物品只记
    真的到手/用掉的、剧情钩子只在本轮事实确凿满足 when 时才置。
    """
    teammates = teammates or []
    flags = _active_flags(session)
    visible_ids = _visible_scene_ids(session)
    clue_ledger = world_memory.discovered_clue_status(session.world_state or {})
    aired = [
        _event_brief(e) for e in events
        if int(getattr(e, "sequence_num", 0) or 0) > pre_gen_seq
        and (getattr(e, "content", "") or "").strip()
    ]
    all_names = [player_char.name] + [t.name for t in teammates]
    signals = director_signals.compute_signals(events, module, session.world_state or {}, all_names)
    payload = {
        "player_inputs": _current_turn_inputs(
            [e for e in events if int(getattr(e, "sequence_num", 0) or 0) <= pre_gen_seq]
        ),
        "aired_this_turn": aired,
        "pre_turn_intent": plan.intent.model_dump() if plan is not None else {},
        "check_pending": bool(
            plan is not None and plan.requires_check
            and (session.turn_state or {}).get("pending_checks")
        ),
        "player": _compact_player(player_char),
        "teammates": [_compact_player(t) for t in teammates],
        "visible_clues": [
            {
                "id": c.get("id", ""), "name": c.get("name", ""),
                "description": c.get("description", ""),
                "status": clue_ledger.get(c.get("id", ""), "unknown"),
            }
            for c in _filter_visible_items(module.clues, visible_ids)
        ],
        "plot_hooks": plot_progress.pending_hooks(module, flags),
        "endings": [
            {
                "id": e.get("id", ""), "name": e.get("name", ""),
                "when": (e.get("when") or {}).get("text", "")
                if isinstance(e.get("when"), dict) else (e.get("when") or ""),
            }
            for e in (getattr(module, "endings", None) or [])
            if isinstance(e, dict) and e.get("id")
        ] if not (session.world_state or {}).get("ending_reached") else [],
        "director_signals": signals.to_prompt() if (
            signals.has_actionable() or signals.unresolved_threads
        ) else "",
    }
    return [
        {
            "role": "system",
            "content": (
                "你是 TRPG 的叙事后记账员。本轮叙事已经播出，你只负责把**已经发生**的事实登记成结构化"
                "台账，不写叙事、不做新裁定。判据只有 aired_this_turn（本轮已播出的旁白/对白/骰子/系统事件）"
                "与 player_inputs（本轮玩家原话）；只打算、只讨论、只差一步的都不算。"
                "只输出一个 JSON object，不要输出 Markdown。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请按以下字段登记本轮台账（没有就留空/默认）：\n"
                "· revealed_clue_ids：visible_clues 里**本轮旁白确实把内容摆到玩家面前**的线索 id"
                "（只出现名字、顺笔带过环境不算；status=known 的不再列）。clue_reveal_level："
                "hint=只露端倪、direct=完整揭示；没有就 none。KP 没写到的线索绝不提前登记。\n"
                "· items_gained / items_lost：本轮叙事里**已然**到手或用掉、损毁、交出的物品"
                "（name、qty、who=角色名、kind 可选 consumable/gear/key/document）；check_pending=true 时"
                "被那次检定门控的收获不填。\n"
                "· set_flags / clear_flags / flag_reason：plot_hooks 里某条 when 被本轮已发生的事实"
                "**确凿满足**时，原样填它的标志并一句话写依据；只能用 plot_hooks 出现过的标志名。\n"
                "· ending.reached_id / ending.reason：本轮事实确凿满足 endings 某条 when 时才填，id 必须来自列表。\n"
                "· sanity：本轮旁白让角色目睹/得知会动摇心智的恐怖、而 aired_this_turn 里还没有对应的"
                "理智检定时，trigger=true 并给 source、success_loss、failure_loss、witnesses。\n"
                "· combat_damage：战斗中本轮已命中敌人的非常规/范围攻击（燃烧弹、爆炸），格式同规划器。\n"
                "· next_direction：给**下一轮**的导演节奏建议——pacing 只能是 hold/tighten/release，"
                "spotlight 是角色名数组，nudge/foreshadow 是一句话（可参考 director_signals）。\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            ),
        },
    ]


async def run_post_turn_bookkeeper(llm: Any, messages: list[dict]) -> BookkeepingPlan | None:
    """跑一次叙事后记账；失败/超时返回 None（本轮不记这些账，等同旧流程漏记，不影响叙事）。"""
    try:
        bundle = agent_runtime.ContextBundle.from_messages(
            messages, budget_tokens=None, visibility=("kp", "planner"),
            metadata={"agent": "bookkeeper"},
        ).fit()
        raw = await asyncio.wait_for(
            llm.complete(bundle.for_model(), temperature=0, response_format={"type": "json_object"}),
            timeout=planner_timeout_seconds(),
        )
    except asyncio.TimeoutError:
        logger.warning("叙事后记账器超时，本轮跳过结构化记账")
        return None
    except Exception:
        logger.exception("叙事后记账器调用失败，本轮跳过结构化记账")
        return None
    data = _extract_json_object(raw, salvage_truncated=True)
    if data is None:
        logger.warning("叙事后记账器输出无法解析为 JSON；原始片段：%s", str(raw)[:200])
        return None
    try:
        return BookkeepingPlan.model_validate(data)
    except (ValidationError, TypeError, ValueError) as exc:
        logger.warning("叙事后记账器 JSON 不符合 schema：%s", exc)
        return None


def merge_bookkeeping(plan: TurnPlan | None, book: BookkeepingPlan | None) -> TurnPlan | None:
    """把事后记账并回本轮计划，交给既有的后置效果流水线（物品/伤害/标志）落地。

    线索揭示改写进 clue_policy（reveal_level 非 none 才入账）；SAN 只在事前没判时补上。"""
    if plan is None or book is None:
        return plan
    update: dict[str, Any] = {
        "items_gained": list(book.items_gained),
        "items_lost": list(book.items_lost),
        "ending": book.ending.model_copy(),
        "combat_damage": book.combat_damage.model_copy(),
        "direction": book.next_direction.model_copy(),
        "scene_policy": plan.scene_policy.model_copy(update={
            "set_flags": list(book.set_flags),
            "clear_flags": list(book.clear_flags),
            "flag_reason": book.flag_reason,
        }),
        "clue_policy": plan.clue_policy.model_copy(update={
            "action_matches_clue": bool(book.revealed_clue_ids),
            "candidate_clue_ids": list(book.revealed_clue_ids),
            "reveal_level": book.clue_reveal_level if book.revealed_clue_ids else "none",
            "notes": book.clue_notes,
        }),
    }
    if not plan.sanity.trigger and book.sanity.trigger:
        update["sanity"] = book.sanity.model_copy()
    return plan.model_copy(update=update)


# 供 KPAgent 识别「本轮是必发检定的裁定轮」的稳定标记：出现在注入消息里即代表本轮
# requires_check=true。检定轮对「只写尝试、以指令收尾、不提前泄结果」的服从度要求极高，
# 高温采样会让模型忍不住把「敲出空响、摸到暗缝」写出来——故 KP 见此标记时压低采样温度，
# 让指令遵循压过创造性发挥。改这里的字面量要同步 KPAgent。
REQUIRES_CHECK_MARKER = "【本轮必须发起检定"


def _directive_text(text: str) -> str:
    """指令参数按半角逗号切分，自由文本里的半角逗号/方括号会把指令切坏。"""
    return (text or "").strip().replace(",", "，").replace("[", "【").replace("]", "】")


def _check_directive(check: CheckPlan) -> str:
    """按计划里的 check 拼出本轮必须发的 [DICE_CHECK] 或 [ROLL_DICE] 指令原文，直接喂给 KP 照发。"""
    notation = (check.notation or "").strip()
    condition = _directive_text(check.condition_plan)
    if notation:
        parts = [f"notation={notation}"]
        reason = _directive_text(check.reason)
        if reason:
            parts.append(f"reason={reason}")
        if check.visibility and check.visibility != "open":
            parts.append(f"visibility={check.visibility}")
        if condition:
            parts.append(f"condition_plan={condition}")
        return f"[ROLL_DICE: {', '.join(parts)}]"
    parts = [f"skill={check.skill or '侦查'}"]
    if check.difficulty:
        parts.append(f"difficulty={check.difficulty}")
    if check.visibility and check.visibility != "open":
        parts.append(f"visibility={check.visibility}")
    if check.chars:
        parts.append(f"chars={check.chars}")
    if check.bonus:
        parts.append(f"bonus={check.bonus}")
    if check.penalty:
        parts.append(f"penalty={check.penalty}")
    reason = _directive_text(check.modifier_reason)
    if reason and (check.bonus or check.penalty):
        parts.append(f"modifier_reason={reason}")
    if condition:
        parts.append(f"condition_plan={condition}")
    return f"[DICE_CHECK: {', '.join(parts)}]"


def build_turn_plan_message(plan: TurnPlan) -> dict:
    content = {
        "turn_kind": plan.turn_kind,
        "intent": plan.intent.model_dump(),
        "player_intent": plan.player_intent,
        "requires_check": plan.requires_check,
        "auto_outcome": plan.auto_outcome,
        "auto_outcome_reason": plan.auto_outcome_reason,
        "check": plan.check.model_dump(),
        "clue_policy": plan.clue_policy.model_dump(),
        "npc_policy": plan.npc_policy.model_dump(),
        "scene_policy": plan.scene_policy.model_dump(),
        "combat": plan.combat.model_dump(),
        "combat_damage": plan.combat_damage.model_dump(),
        "narration_brief": plan.narration_brief,
        "false_claim": plan.false_claim,
        "safety": plan.safety.model_dump(),
        "sanity": plan.sanity.model_dump(),
        "items_gained": [it.model_dump() for it in plan.items_gained],
        "items_lost": [it.model_dump() for it in plan.items_lost],
        "direction": plan.direction.model_dump(),
    }

    # 玩家把不存在的东西当既定事实写进宣言时，最坏的处理是**默默略过**：玩家不知道自己到底有没有
    # 那件东西，会一路按错误前提往下玩，直到走到门口才发现钥匙从来不在身上。必须当场否掉。
    false_claim_block = ""
    if plan.false_claim.strip():
        false_claim_block = (
            "\n\n【玩家声称了不存在的东西——本轮必须当场否掉，不许略过】\n"
            f"裁定：{plan.false_claim.strip()}\n"
            "处理方式（务必照做）：\n"
            "1. **在本轮叙述里明确写出这次落空**，用世界一侧的感官事实去否，不要用旁白说教、"
            "更不要以 KP 口吻纠正玩家（「你并没有这个道具」是错的写法）。"
            "正确写法示例：「你的手在内袋里摸了个空——除了打火机和半包受潮的烟，那里什么都没有。」\n"
            "2. 否掉之后**不要停在这里等玩家反应**：接着把他这一轮**其余仍然成立的部分**照常演下去"
            "（他要走就让他走，他还问了话就让 NPC 答），别让整轮卡死在一句「你没有」上。\n"
            "3. 绝不能顺着玩家的说法把这件东西写成真的、也不能含糊其辞装作没看见——"
            "**装看不见是最坏的处理**，玩家会一路按错误前提往下玩。\n"
            "4. 玩家角色对此的反应（懊恼、错愕、想起把它落在哪了）由玩家自己决定，你只写"
            "「摸空」这个客观事实，不替他写心理和表情。\n"
        )

    # requires_check=true 时，把「必须发检定、且发之前不许泄结果/线索位置」写成不可绕过的硬约束，
    # 单独成段、给出照发的指令原文——否则模型容易把动作叙述「讲完」（敲出空层、摸到暗缝），
    # 既不发指令又提前泄露了本该靠检定才发现的线索存在与位置。这是本文件评估回路里
    # plan_adherence 连续不过的根因。
    check_block = ""
    if plan.requires_check and plan.check.notation.strip():
        directive = _check_directive(plan.check)
        check_block = (
            "\n\n----------------------------------------\n"
            + REQUIRES_CHECK_MARKER
            + "（自定义随机决定骰）——最高优先级硬约束】\n"
            f"玩家本轮请求的是自定义随机骰「{plan.check.notation.strip()}」，**不是** CoC 技能或属性检定。\n"
            "请直接调用 `roll_dice`（文本指令模式下原样输出下面这行作为最后一行）并就此停笔：\n"
            f"    {directive}\n"
            "硬性要求：\n"
            "1. **绝不要**偷换成 `dice_check(skill=\"幸运\")` 或其他技能检定。\n"
            "2. **绝不要复读上一轮已经描写过的环境、岔路或声音**；可以直接不写旁白只调 `roll_dice`，"
            "或最多写一句简短过渡（不超过 25 字）。\n"
            "3. 点数落地前绝不预测结果，也不要提前替玩家执行任何条件分支（移动/行动等点数落地后再演）。\n"
        )
    elif plan.requires_check and plan.check.authority == "advisory":
        # 软建议：快模型对常规行动的初步判断，没有硬约束标记（KPAgent 不降温、不补指令，
        # 工具循环也不兜底补挂）——主 KP 握有完整对话史，以它的判断为准。
        check = plan.check
        suggestion = f"skill={check.skill or '侦查'}，difficulty={check.difficulty or 'normal'}"
        if check.chars:
            suggestion += f"，chars={check.chars}"
        check_block = (
            "\n\n----------------------------------------\n"
            "【检定参考建议（可由你按上下文覆写）】\n"
            f"规划器初步建议本轮发起一次检定（{suggestion}）"
            + (f"，依据：{check.reason.strip()}" if check.reason.strip() else "")
            + "。\n"
            "但你掌握完整对话历史：若判断玩家的真实意图属于日常感官/常识即可直接叙述的行动，"
            "或更适合换成另一项技能 / `roll_dice`，**以你的判断为准**，无需硬凑这次检定。\n"
            "若你决定检定：只写尝试的过程动作就调用检定工具收束，不提前写出结果或线索的存在与位置；"
            "若决定免检：直接写出当前光线与距离下一眼可见的事实，不泄露需检定才能发现的隐藏内容。\n"
        )
    elif plan.requires_check:
        directive = _check_directive(plan.check)
        check_block = (
            "\n\n----------------------------------------\n"
            + REQUIRES_CHECK_MARKER
            + "——最高优先级硬约束，凌驾叙事完整性，违反即为严重错误】\n"
            "本轮 requires_check=true。你这次回复的唯一正确结束方式，是原样输出下面这行检定指令"
            "并就此停笔——把它当作你回复的**最后一行**逐字照抄，一个字都不要改：\n"
            f"    {directive}\n"
            "（skill/difficulty/visibility/chars 一律照计划 check 字段，不得改动、不得省略、不得替换成别的技能或范围。）\n"
            "\n硬性要求，逐条遵守：\n"
            "1. 指令之后不许有任何文字；这一整段回复里，指令**之前**也**绝不允许**写出或暗示检定结果——"
            "不得叙述玩家已经「找到 / 发现 / 摸到 / 听到 / 看懂 / 察觉 / 注意到」任何东西，"
            "更不得点出线索的存在、位置或形态（例如「某处回音发空」「摸到一条暗缝」"
            "「那块木板不对劲」「有什么东西藏在里面」「似乎是空的」都属于提前泄露，一律禁止）。\n"
            "2. 你**只能**描写玩家「正在尝试」的过程动作本身（俯身、伸手、指节叩击、逐寸摸索），"
            "以及与答案无关的固定环境（家具材质、房间光线气味）。**特别注意**：叩击/触摸所得到的"
            "「反馈」本身就是检定要揭晓的答案——绝不能描述这次叩击「回音发空 / 声音不同 / 某处发虚」，"
            "也不能描述摸到「接缝 / 细缝 / 松动 / 空腔」；这些哪怕写得再含蓄，都等于替检定给出了结果。"
            "把「敲/摸到底反馈出了什么」完全留给检定结果去揭晓。\n"
            "3. 哪怕这样叙事看起来「没讲完」「戛然而止」，也必须就此以该指令收尾——"
            "发起检定本身就是本轮的正确收束；不要为了把动作叙述写「完整」而抢先给出结果或线索，"
            "也不要用「你开始仔细检查……」这类没有指令的句子代替它。\n"
            "4. narration_brief 里若有「描写反馈 / 声音 / 反应」之类措辞，只表示要渲染尝试当下的"
            "**中性**氛围，绝不是允许你写出检定的答案（如「回音发空」「像是空的」＝答案，禁止）；"
            "本硬约束的优先级高于 narration_brief 与任何叙事完整性的考量。\n"
            "\n对照示例（务必学会「在动作抬手处就收尾发指令」）：\n"
            "  【错误写法】（写出了叩击的反馈/发现、且没发指令）：「……你敲到侧板下方，回音发空，"
            "摸到一条暗缝，你准备进一步探查这处可疑的地方。」\n"
            f"  【正确写法】：「你俯身，借着窗外的天光凑近那张深色橡木书桌，指节沿着侧板逐寸叩下、"
            f"再用指腹贴着雕花细细摸索。」换行，然后最后一行写：{directive}\n"
            "注意：正确写法只写到「玩家伸手去敲/去摸」的动作就停住并发指令，绝不写这一敲/一摸「反馈出了什么」"
            "（不写回响是否发空、不写有没有缝隙）。\n"
            "再强调一次：本次回复务必以这一行结束，且这必须是回复真正的最后一行 —— " + directive + "\n"
        )

    # 条件方案：随检定/随机骰挂起，点数落地后由续写兑现——这里先让 KP 知道别抢跑。
    condition_block = ""
    if plan.requires_check and plan.check.condition_plan.strip():
        condition_block = (
            "\n\n【玩家本轮预先声明的条件方案】\n"
            f"{plan.check.condition_plan.strip()}\n"
            "发检定/掷骰时把它原样填进 condition_plan 参数（仅内部续写使用，不展示给玩家）；"
            "结果落地前不要提前执行任何分支。\n"
        )

    # 自动结局：虚构态势已让结果确定（免检），KP 必须据裁定确定性地把结果演出来——
    # 尤其 failure：绝不能因玩家申请了动作就叙述成宽松的成功（这正是「弄出巨响仍潜行成功」的病根）。
    auto_block = ""
    if plan.auto_outcome in ("success", "failure"):
        verdict = "直接成功" if plan.auto_outcome == "success" else "直接失败"
        reason = plan.auto_outcome_reason.strip() or (
            "当前情境已让结果没有悬念" if plan.auto_outcome == "success" else "当前情境已注定这次尝试落空"
        )
        auto_block = (
            "\n\n【自动结局——最高优先级裁定，凌驾叙事惯性】\n"
            f"本轮无需检定：玩家这次尝试**{verdict}**。入戏缘由：{reason}\n"
            "请据此**确定性地**叙述其结果，不要发起任何检定、不要含糊带过、不要给出与该裁定相反的走向：\n"
            + (
                "- 直接成功：让这次尝试顺遂达成，把玩家出色的临场处置在叙事里兑现成实打实的进展。\n"
                if plan.auto_outcome == "success" else
                "- 直接失败：让这次尝试当场落空并承担相应后果（被发现、被识破、错失时机等），"
                "**绝不能**因为玩家申请了这个动作就把它写成侥幸成功或悬而未决。\n"
            )
        )

    # 模组结局：玩家的行动满足了某条 endings 的 when（reached_id 已由上层校验过、name 已回填）。
    # 没有这一段，「抵达终局」就只是系统内部记了一笔，KP 那边照旧当成普通一轮往下讲。
    ending_block = ""
    if plan.ending.reached_id and plan.ending.name:
        ending_block = (
            "\n\n【模组结局——本轮已抵达终局】\n"
            f"结局：{plan.ending.name}\n"
            + (f"达成缘由：{plan.ending.reason}\n" if plan.ending.reason else "")
            + (f"该结局的收场：{plan.ending.description}\n" if plan.ending.description else "")
            + "请把本轮当作**终局**来演：给出有分量的收场叙述，交代调查员们的下场与余韵，"
            "别再抛新悬念、别开新场景、别发起新检定。\n"
            "叙事末尾可以点明故事到此告一段落，但**不要替玩家宣布本模组结束**——"
            "是否就此收桌由玩家自己决定（系统会给他们结束入口）。\n"
        )

    # 剧情推进：规划器判定本轮满足了某个模组钩子（标志已过白名单，叙事后由后端落库）。
    # 不告诉 KP 的话，标志落了、叙事里那件事却没发生——进度和故事就此脱节。
    plot_block = ""
    if plan.scene_policy.set_flags or plan.scene_policy.clear_flags:
        plot_block = (
            "\n\n【剧情推进——本轮满足了模组剧情钩子的条件】\n"
            + (f"依据：{plan.scene_policy.flag_reason.strip()}\n"
               if plan.scene_policy.flag_reason.strip() else "")
            + "请在本轮叙事里让这一进展真实发生、被玩家感知到（按模组对应段落的内容来演）。"
            "系统会在本轮结束时确定性记录这一剧情进度，你不必再为它调用 set_flag；"
            "标志名是内部标识，绝不写进叙事。\n"
        )

    combat_block = ""
    if plan.combat.should_start:
        enemies = "、".join(plan.combat.enemies) or "（必须填写实际敌方名字）"
        combat_block = (
            "\n\n【结构化战斗切换——最高优先级状态约束】\n"
            "本轮裁定已经确认进入实战。你可以简短描写冲突爆发，但不得在自由叙事中自行判定命中、"
            "伤害或胜负；必须调用 start_combat，并在调用后立即收束本轮。\n"
            f"敌方：{enemies}\n"
            f"触发原因：{plan.combat.trigger or plan.player_intent}\n"
            "即使叙事已经写得完整，也不能省略战斗状态切换；后端会对漏调进行确定性补偿。\n"
        )

    # check_block 放在 JSON 之后收尾：模型对「上下文最末尾的指令」权重最高，把这条硬约束
    # 作为最后读到的内容，能显著提升「照发 [DICE_CHECK] 收尾、不提前泄结果」的遵循率。
    return {
        "role": "system",
        "content": (
            "【本轮裁定计划】（内部工作稿，仅供你裁定参考——不是要念给玩家听的内容）\n"
            "你必须据此计划生成本回合叙事和内部指令，但绝不能把下面 JSON 的字段名、结构、"
            "或 flag/线索/NPC 的内部 id 等技术性标识，以任何形式（复述、总结、列表、标题）"
            "写进给玩家看的文本；看到这份结构化计划**不代表要改用「汇报体」输出**——回复必须"
            "仍是紧贴情境的自然语言叙事，不得另起标题分段或项目符号列表汇报状态。\n"
            "若计划里 requires_check=false 且没有新发现的隐藏阻碍或对抗，直接按计划叙述可见事实，"
            "不要额外追加无谓检定。\n"
            "safety.do_not_reveal 的内容不能通过任何暗示性总结泄露。\n"
            "direction 是导演笔记（内部指引，严禁向玩家复述原文）：pacing 是本轮节奏"
            "（tighten=收紧推进/release=放松换气/hold=保持）；spotlight 列出的角色本轮要给戏份，"
            "**但只能通过环境（让某物朝他显现/异动）、NPC 主动看他说他、或把机会摆到他面前来给**——"
            "**绝对不许替 spotlight 里的玩家角色描写任何动作、姿态、心理或台词**（那是替玩家行动，"
            "凌驾于给戏份之上的最高禁令）；本轮只有实际发出行动的玩家角色才可被叙述其尝试过程，"
            "其他玩家角色一律不替其行动。nudge 是解卡手段，只能让线索更显眼或让 NPC 主动接触，"
            "绝不能替玩家决定或直接宣布检定成功；foreshadow 是可择机埋设/回收的悬念。\n"
            + json.dumps(content, ensure_ascii=False, indent=2)
            # false_claim 放在 check_block 之前：check_block 靠「最末尾」的位置权重换取
            # 「照发 [DICE_CHECK] 收尾」的遵循率，不能被别的段落挤掉尾巴。
            + false_claim_block
            + plot_block
            + condition_block
            + check_block
            + auto_block
            + ending_block
            + combat_block
        ),
    }
