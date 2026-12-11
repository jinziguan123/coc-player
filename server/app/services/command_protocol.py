"""KP 控制标签协议。

该模块只定义模型输出中的控制标签、解析规则和单轮配额，不执行任何业务副作用。
叙事过滤器与工具执行器共同依赖这里，避免各自维护一套宽容解析逻辑。
"""

from __future__ import annotations

import re


# 骰子与规则工具标签。
DICE_CHECK_RE = re.compile(r"\[DICE_CHECK:([^\]]*)\]")
ROLL_DICE_RE = re.compile(r"\[ROLL_DICE:([^\]]*)\]")
OPPOSED_CHECK_RE = re.compile(r"\[OPPOSED_CHECK:([^\]]*)\]")
SAN_CHECK_RE = re.compile(r"\[SAN_CHECK:([^\]]*)\]")
HP_CHANGE_RE = re.compile(
    r"\[HP_CHANGE:\s*target=([^,\]]+),?\s*delta=([^,\]]+),?\s*reason=([^\]]*)\]"
)
NPC_ACT_RE = re.compile(
    r"\[NPC_ACT:\s*npc_id=([^,\]]+),?\s*trigger=([^\]]+)\]"
)
SCENE_CHANGE_RE = re.compile(
    r"\[SCENE_CHANGE:\s*(?:scene_id=)?([^\]]+)\]"
)
# 建议前往（不搬人，只给玩家一张可点的卡）：与 SCENE_CHANGE 是**互补**关系——
# 后者是「玩家已经动了，把人搬过去」，前者是「玩家还没表态，问一句要不要去」。
TRAVEL_SUGGEST_RE = re.compile(r"\[TRAVEL_SUGGEST:([^\]]*)\]")
# 此路不通 / 恢复通行：connections 只说物理相连，说不了「现在能不能过」。
BLOCK_PATH_RE = re.compile(r"\[BLOCK_PATH:([^\]]*)\]")
UNBLOCK_PATH_RE = re.compile(r"\[UNBLOCK_PATH:([^\]]*)\]")
RULE_LOOKUP_RE = re.compile(r"\[RULE_LOOKUP:\s*query=([^\]]+)\]")
MODULE_LOOKUP_RE = re.compile(r"\[MODULE_LOOKUP:\s*query=([^\]]+)\]")
# 回想本局往事：与上面两个 lookup 同一套「终止性指令 + 回灌续写」模式，区别在于查的是
# 「本局已经发生过的事」而非外部资料——那部分记忆被滚动摘要压缩过，凭印象编会与玩家的
# 记录冲突。共享同一份单轮查阅配额。
RECALL_HISTORY_RE = re.compile(r"\[RECALL_HISTORY:\s*query=([^\]]+)\]")
SET_FLAG_RE = re.compile(r"\[SET_FLAG[:：\s]\s*(?:flag=)?\s*([^\]]+?)\s*\]")
CLEAR_FLAG_RE = re.compile(r"\[CLEAR_FLAG[:：\s]\s*(?:flag=)?\s*([^\]]+?)\s*\]")
# 剧情事件：KP 在叙述事件发生的那一轮发 [BEAT: 事件id]，由系统按事件效果结算。
BEAT_RE = re.compile(r"\[BEAT[:：\s]\s*(?:id=)?\s*([^\]]+?)\s*\]")
HANDOUT_RE = re.compile(r"\[HANDOUT[:：\s]\s*([^\]]+?)\s*\]")
# 记账：KP 主动声明「这条线索/这个桥段我已经给过玩家了」。台账此前只有两条写入路径，
# 一条要规划器从叙事回推 clue_id、一条只认字面，都会漏；KP 自己最清楚它刚给出了什么。
MARK_SEEN_RE = re.compile(r"\[MARK_SEEN[:：\s]\s*([^\]]+?)\s*\]")
# 配乐氛围：只改 world_state.bgm_override，不出任何聊天卡片（见 services/bgm.py）。
SET_MOOD_RE = re.compile(r"\[SET_MOOD[:：\s]\s*(?:mood=)?\s*([^\]]+?)\s*\]")
# 真歧义澄清：玩家行动对象/是否立刻执行存在真歧义时挂一张轻量确认卡（不推进剧情、不耗回合）。
CLARIFY_INTENT_RE = re.compile(r"\[CLARIFY_INTENT:([^\]]*)\]")
GROUP_RE = re.compile(r"\[GROUP:([^\]]*)\]")

CMD_TAG_PREFIXES = (
    "DICE_CHECK:",
    "ROLL_DICE:",
    "OPPOSED_CHECK:",
    "SAN_CHECK:",
    "HP_CHANGE:",
    "NPC_ACT:",
    "SCENE_CHANGE:",
    "TRAVEL_SUGGEST:",
    "BLOCK_PATH:",
    "UNBLOCK_PATH:",
    "RULE_LOOKUP:",
    "MODULE_LOOKUP:",
    "RECALL_HISTORY:",
    "SET_FLAG:",
    "CLEAR_FLAG:",
    "BEAT:",
    "HANDOUT:",
    "MARK_SEEN:",
    "SET_MOOD:",
    "CLARIFY_INTENT:",
)
_CMD_TAG_KEYWORDS = tuple(prefix.rstrip(":") for prefix in CMD_TAG_PREFIXES)

# 规则书与模组原文共享单轮查阅配额；骰子续写另有独立深度限制。
MAX_RULE_LOOKUPS = 2
MAX_DICE_CONTINUATIONS = 3


def is_command_tag(inner: str) -> bool:
    """判断去掉括号后的文本是否为终止型指令，容忍缺冒号或使用空格。"""
    value = inner.lstrip()
    return any(
        value == keyword
        or value.startswith(keyword + ":")
        or value.startswith(keyword + "：")
        or value.startswith(keyword + " ")
        for keyword in _CMD_TAG_KEYWORDS
    )


def parse_tag_kv(inner: str) -> dict[str, str]:
    """解析 ``a=x, b=y`` 形式的指令参数。"""
    result: dict[str, str] = {}
    for part in (inner or "").split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        result[key.strip()] = value.strip()
    return result
