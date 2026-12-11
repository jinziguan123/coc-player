"""骰子协议、检定对象解析与基础投骰执行。"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.models.character import Character
from app.models.module import Module
from app.models.session import GameSession
from app.rules import ruleset_for
from app.services import npc_identity, rule_options_service, session_service
from app.services.event_protocol import event_to_chunk, make_chunk

_make_chunk = make_chunk

DEFAULT_NPC_SKILL = 45
ALWAYS_BLIND_SKILLS = ("心理学",)
DIFFICULTY_LABEL = {"normal": "", "hard": "困难", "extreme": "极难"}
TIER_LABEL = {
    "critical": "大成功",
    "extreme": "极难成功",
    "hard": "困难成功",
    "regular": "普通成功",
    "fail": "普通失败",
    "fumble": "大失败",
}
_OUTCOME_RANK = {
    "critical_success": 4,
    "hard_success": 3,
    "success": 2,
    "failure": 1,
    "fumble": 0,
}

# 场景 SAN 机制需要稳定来源键。模型可能把同一来源写成「报纸新闻」「未来报纸」或
# 「阅读报纸时」；这些自由文本不能直接承担幂等主键，否则后来获知信息的队友补检时，
# 已检定角色会因来源名字不同而被重复结算。
_SAN_SOURCE_TERMS = (
    "报纸", "日记", "信件", "便签", "手稿", "书籍", "档案", "文件", "照片", "录像", "录音",
    "尸体", "尸骸", "腐尸", "肢体", "血腥", "鲜血", "大嘴", "怪物", "生物", "触手",
    "头颅", "残骸", "肉块", "鬼魂", "幽灵", "邪神", "异形", "尖牙", "眼球",
)


def _san_mechanism_source_key(scene_id: str, mechanism_index: int) -> str:
    """场景内 SAN 机制的稳定幂等键；事件顺序来自模组结构化数据。"""
    return f"scene:{scene_id}:san:{mechanism_index}"


def _canonical_san_source(
    module: Module | None,
    scene_id: str | None,
    source: str,
) -> str:
    """把模型自由命名的 SAN 来源归一到当前场景的结构化机制键。

    只在恰好一个机制与来源共享明确实体词时归一；零个或多个候选均保留原文本，避免同一
    场景有多个相似恐怖源时误合并。
    """
    source = (source or "").strip()
    if not module or not scene_id or not source:
        return source
    scene = next(
        (item for item in module.scenes or [] if str(item.get("id") or "") == str(scene_id)),
        None,
    )
    mechanisms = [
        (index, event)
        for index, event in enumerate((scene or {}).get("events", []) or [])
        if isinstance(event, dict) and event.get("kind") == "san_check"
    ]
    source_terms = {term for term in _SAN_SOURCE_TERMS if term in source}
    matches: list[int] = []
    for index, event in mechanisms:
        trigger = str(event.get("trigger") or "").strip()
        if trigger and (trigger in source or source in trigger):
            matches.append(index)
            continue
        trigger_terms = {term for term in _SAN_SOURCE_TERMS if term in trigger}
        if source_terms and source_terms & trigger_terms:
            matches.append(index)
    if len(set(matches)) == 1:
        return _san_mechanism_source_key(str(scene_id), matches[0])
    return source


def _san_source_label(module: Module | None, source: str) -> str:
    """把 SAN 幂等键还原成人话（模组机制的 trigger）；自由文本来源原样返回。

    ``scene:<id>:san:<n>`` 是给去重用的机器键，直接摆到玩家面前就是一行乱码——
    投骰卡上的「因何而检」得是句能读的话。
    """
    source = (source or "").strip()
    match = re.fullmatch(r"scene:(.+):san:(\d+)", source)
    if not match:
        return source
    if module is None:
        return ""
    scene_id, index = match.group(1), int(match.group(2))
    scene = next(
        (item for item in module.scenes or [] if str(item.get("id") or "") == scene_id),
        None,
    )
    events = (scene or {}).get("events") or []
    if 0 <= index < len(events) and isinstance(events[index], dict):
        return str(events[index].get("trigger") or "").strip()
    return ""


def _check_prompt_text(
    actor_name: str, skill: str, difficulty: str,
    bonus: int = 0, penalty: int = 0, modifier_reason: str = "",
) -> str:
    """req 1：系统主动给出的检定提示语。

    带奖惩骰时把「几个 + 凭什么」写进提示本身——这句话是玩家**投骰之前**唯一能看到的说明，
    结果卡上的标注要等骰子落定才出现，那时再解释「你刚才吃了个惩罚骰」已经晚了。
    """
    diff = DIFFICULTY_LABEL.get(difficulty, "")
    head = (
        f"请 {actor_name} 进行一次「{diff}」难度的「{skill}」检定" if diff
        else f"请 {actor_name} 进行一次「{skill}」检定"
    )
    return head + modifier_suffix(bonus, penalty, modifier_reason)


_SIMPLE_DICE_NOTATION_RE = re.compile(
    r"^\s*(?P<count>\d*)d(?P<sides>\d+)(?:\s*(?P<mod>[+-]\s*\d+))?\s*$",
    re.IGNORECASE,
)


def normalize_dice_notation(raw: str) -> str | None:
    """把「1d2」「d6」「2D6 + 1」这类自定义骰式规范成 '1d2'/'2d6+1'；不合法或越界返回 None。"""
    m = _SIMPLE_DICE_NOTATION_RE.match(str(raw or ""))
    if not m:
        return None
    count = int(m.group("count") or 1)
    sides = int(m.group("sides"))
    mod_raw = (m.group("mod") or "").replace(" ", "")
    mod = int(mod_raw) if mod_raw else 0
    if not (1 <= count <= 20 and 2 <= sides <= 1000 and -10000 <= mod <= 10000):
        return None
    return f"{count}d{sides}" + (f"{mod:+d}" if mod else "")


def _generic_roll_prompt_text(actor_name: str, notation: str) -> str:
    """玩家自定义/随机决定骰（如 1d2）的投骰提示语。"""
    return f"请 {actor_name} 掷骰「{notation}」"


def modifier_suffix(bonus: int, penalty: int, reason: str = "") -> str:
    """奖惩骰的一句话标注，如「（奖励骰 ×1：手电筒照明充足）」；没有奖惩骰则空串。

    理由缺失仍标出数量——玩家至少该知道这一掷被动了手脚，哪怕 KP 没说清为什么。
    """
    if bonus > 0:
        label, count = "奖励骰", bonus
    elif penalty > 0:
        label, count = "惩罚骰", penalty
    else:
        return ""
    reason = (reason or "").strip()
    return f"（{label} ×{count}{'：' + reason if reason else ''}）"

# 成功等级排序（对抗骰比较用）：大成功 > 困难/极难成功 > 普通成功 > 失败 > 大失败。
_OUTCOME_RANK = {
    "critical_success": 4,
    "hard_success": 3,
    "success": 2,
    "failure": 1,
    "fumble": 0,
}




def _resolve_check_actor(
    char_ref: str,
    skill_name: str,
    player_char: Character,
    teammates: list[Character] | None,
    module: Module,
) -> tuple[dict, str, bool, str | None]:
    """把 char= 解析成 (character_data, 显示名, is_npc, char_id)。

    空/主角→主角；队友名→对应队友；NPC 名→用模组 NPC 数值卡（缺该技能用 DEFAULT_NPC_SKILL
    兜底）。匹配不到时兜底当作主角，避免检定无法进行。char_id 为对应玩家角色的 id（NPC 为 None）。
    """
    name = (char_ref or "").strip()
    ref_kind, separator, ref_id = name.partition(":")
    stable_ref = separator == ":" and ref_kind in ("character", "npc") and bool(ref_id)

    def cdata_of(c: Character) -> dict:
        return {
            "base_attributes": c.base_attributes,
            "skills": c.skills,
            "system_data": c.system_data,
        }

    if (
        not name
        or name in ("主角", "玩家", player_char.name)
        or (ref_kind == "character" and ref_id == player_char.id)
    ):
        return cdata_of(player_char), player_char.name, False, player_char.id
    for t in (teammates or []):
        if t.name and (
            t.name == name or name in t.name or t.name in name
            or (ref_kind == "character" and ref_id == t.id)
        ):
            return cdata_of(t), t.name, False, t.id
    for npc in (module.npcs or []):
        nm = npc.get("name", "")
        npc_id = str(npc.get("id") or nm)
        if nm and (
            nm == name or name in nm or nm in name
            or (ref_kind == "npc" and ref_id == npc_id)
        ):
            skills = dict(npc.get("skills") or {})
            if skill_name and skill_name not in skills:
                skills[skill_name] = DEFAULT_NPC_SKILL
            return {"base_attributes": {}, "skills": skills, "system_data": {}}, nm, True, None
    if stable_ref:
        raise ValueError("所选检定对象已不在当前游戏中，请刷新后重选")
    return cdata_of(player_char), player_char.name, False, player_char.id


def _parse_bonus_penalty(kv: dict, prefix: str = "") -> tuple[int, int]:
    """解析奖励/惩罚骰数量；非法值按 0，负数取绝对值，并按 CoC 上限截为 2。"""
    def _n(key: str) -> int:
        raw = str(kv.get(f"{prefix}{key}") or "").strip()
        try:
            return min(abs(int(raw)), 2) if raw else 0
        except ValueError:
            return 0
    return _n("bonus"), _n("penalty")


def modifier_notes(bonus: int, penalty: int, reason: str) -> list[dict]:
    """把「几个奖励/惩罚骰 + 一句理由」折成 modifiers 条目；没有奖惩或没有理由则空。

    理由缺失时**不造条目**：宁可只显示「奖励骰 ×1」这个既有标注，也不要编一个理由——
    玩家看到的解释必须是真的有人给出的。
    """
    reason = (reason or "").strip()
    if not reason:
        return []
    if bonus > 0:
        return [{"kind": "bonus", "n": bonus, "reason": reason}]
    if penalty > 0:
        return [{"kind": "penalty", "n": penalty, "reason": reason}]
    return []


def _check_dice_detail(result, modifiers: list[dict] | None = None) -> dict:
    """把 CheckResult 的逐骰明细组装成前端契约的 dice 对象（kind=check）。

    供 3D 骰子动画严格还原：tens 含所有掷出的十位、tens_kept 是采用值、units 个位、
    bonus/penalty 数量。result 由 tens_kept + units 合成（十位00+个位0=100）。

    ``modifiers``：这些奖惩骰**因何而来**，形如 [{kind: bonus|penalty, n: 1, reason: "手电筒照明"}]。
    KP 判的理由由它自己给，战斗几何算的（超程/掩体/夹击/抵近）由代码自己填——两条路汇到
    同一个字段，前端一处渲染即可。为空时整个键不出现，旧事件与旧前端行为不变。
    """
    detail = {
        "kind": "check",
        "result": result.roll,
        "tens": list(result.tens),
        "tens_kept": result.tens_kept,
        "units": result.units,
        "bonus": result.bonus,
        "penalty": result.penalty,
    }
    if modifiers:
        detail["modifiers"] = list(modifiers)
    return detail


def _pool_dice_detail(roll_result) -> dict:
    """把 DiceRollResult（NdM+K 骰池，如 SAN 损失/伤害/自定义随机骰）组装成契约的 dice 对象（kind=pool）。"""
    sides = 0
    m = re.match(r"\s*\d*d(\d+)", (roll_result.notation or "").strip().lower())
    if m:
        sides = int(m.group(1))
    return {
        "kind": "pool",
        "notation": roll_result.notation,
        "dice": [{"sides": sides, "value": v} for v in roll_result.rolls],
        "modifier": roll_result.modifier,
        "total": roll_result.total,
    }


def _exec_generic_roll(
    db: Session,
    session_id: str,
    module: Module,
    payload: dict,
) -> tuple[list[str], str]:
    """执行真人 KP 自定义骰池；暗投的持久事件和广播均不携带实际结果。"""
    try:
        count = int(payload.get("count") or 1)
        sides = int(payload.get("sides") or 6)
        modifier = int(payload.get("modifier") or 0)
    except (TypeError, ValueError) as error:
        raise ValueError("骰子数量、面数和修正值必须是整数") from error
    if not 1 <= count <= 20:
        raise ValueError("骰子数量必须在 1 到 20 之间")
    if not 2 <= sides <= 1000:
        raise ValueError("骰子面数必须在 2 到 1000 之间")
    if not -10000 <= modifier <= 10000:
        raise ValueError("骰子修正值必须在 -10000 到 10000 之间")

    notation = f"{count}d{sides}" + (f"{modifier:+d}" if modifier else "")
    result = ruleset_for(module.rule_system).dice.roll(notation)
    reason = str(payload.get("reason") or "临场裁定").strip() or "临场裁定"
    if len(reason) > 200:
        raise ValueError("掷骰用途不能超过 200 个字符")
    rolls_text = "、".join(str(value) for value in result.rolls)
    private_result = f"{reason}｜{notation}：[{rolls_text}]"
    if modifier:
        private_result += f" {modifier:+d}"
    private_result += f" = {result.total}"

    blind = str(payload.get("visibility") or "open").strip().lower() == "blind"
    if blind:
        public_content = f"KP 为“{reason}”进行了一次暗投（结果仅 KP 可见）"
        metadata = {
            "generic_roll": True, "blind": True, "reason": reason,
            "kp_manual": True,
        }
    else:
        public_content = f"KP 掷骰｜{private_result}"
        metadata = {
            "generic_roll": True, "reason": reason, "notation": notation,
            "rolls": list(result.rolls), "modifier": result.modifier,
            "total": result.total, "dice": _pool_dice_detail(result),
            "kp_manual": True,
        }
    event = session_service.add_event(
        db, session_id, "dice", public_content, actor_name="KP", metadata=metadata,
    )
    return [event_to_chunk(event)], private_result


_ALL_TOKENS = {"在场", "全体", "全部", "所有人", "所有", "all", "everyone"}
_GROUP_CHECK_WORDS = ("全员", "全体", "所有调查员", "所有角色", "每名角色", "每个角色", "所有人")


def _scene_requires_group_check(
    module: Module, game_session: GameSession, player_char: Character, skill_name: str,
) -> bool:
    """兼容旧模组 JSON：明文机制点明确写群检时，补全为在场群检。

    仅在当前场景恰好只有一个同技能 dice_check 机制点、且 trigger/note 明确出现群检词时
    才补全；显式 char/chars 由调用方优先保留，不经过此兜底。
    """
    scene_id = session_service.get_char_location(game_session, player_char.id) or game_session.current_scene_id
    scene = next((s for s in (module.scenes or []) if s.get("id") == scene_id), None)
    events = (scene or {}).get("events") or []
    same_skill = [
        e for e in events
        if isinstance(e, dict)
        and e.get("kind") == "dice_check"
        and str(e.get("skill") or "").strip() == skill_name
    ]
    if len(same_skill) != 1:
        return False
    text = " ".join(str(same_skill[0].get(k) or "") for k in ("trigger", "note"))
    return any(word in text for word in _GROUP_CHECK_WORDS)


def _present_party(
    game_session: GameSession,
    player_char: Character,
    teammates: list[Character] | None,
) -> list[Character]:
    """在场玩家角色 = 与主角同处一个场景的 player+teammates（公共/被动群检的默认目标）。

    未追踪位置（单场景游戏常见）→ 全队都在场。分头时只取与主角同场景的一组，
    避免让别处场景的角色也对这里的声响/线索检定。
    """
    party = [player_char] + list(teammates or [])
    locs = session_service.get_party_locations(game_session)
    if not locs:
        return party
    ref = locs.get(player_char.id) or game_session.current_scene_id
    present = [
        c for c in party
        if (locs.get(c.id) or game_session.current_scene_id) == ref
    ]
    return present or party


def _candidate_pool(
    game_session: GameSession | None,
    player_char: Character,
    teammates: list[Character] | None,
    scope: list[Character] | None,
) -> list[Character]:
    """一条群体指令的候选域：显式 ``scope`` > 在场全体 > 全队。

    ``scope`` 由调用方按「这条指令出自分头行动的哪一组」给出——同一轮里两组各自的
    [SAN_CHECK]/[DICE_CHECK] 会被合并成一段文本统一处理，只看主角位置无法区分它们。
    """
    if scope:
        return list(scope)
    if game_session is not None:
        return _present_party(game_session, player_char, teammates)
    return [player_char] + list(teammates or [])


def _match_named(candidates: list[Character], ref: str) -> list[Character]:
    """在候选域里按名单（逗号/顿号/斜杠分隔）匹配角色，保持名单顺序、去重。"""
    names = [n.strip() for n in re.split(r"[,，、/]", ref) if n.strip()]
    out: list[Character] = []
    for n in names:
        for c in candidates:
            if c.name and (c.name == n or n in c.name or c.name in n) and c not in out:
                out.append(c)
    return out


def _resolve_san_targets(
    chars_ref: str | None,
    player_char: Character,
    teammates: list[Character] | None,
    game_session: GameSession | None = None,
    scope: list[Character] | None = None,
    default_targets: list[Character] | None = None,
) -> list[Character]:
    """把 SAN_CHECK 的 chars= 解析成目睹者角色列表（玩家方角色一视同仁，无主角特权）。

    候选域＝本条指令所属分组（``scope``）或在场全体。在候选域里再按 chars 收：

    - 具名名单 → 域内匹配到的那几个（匹配不到才兜底整个域）
    - 「在场/全体/all」→ 整个域：KP 显式声明这东西所有人都看见了
    - 空 → ``default_targets``（本轮真正行动过的人）∩ 候选域

    **目睹才检定，在场不等于目睹**。同一间屋里，甲掀开床单看见尸体，乙背对着在翻抽屉——
    乙没看见，凭什么掉 SAN？要等甲喊他过来看（他也做出行动）才轮到他。所以缺省不是
    「在场全体」而是「本轮参与进来的人」；真要全员目睹，KP 得自己写 chars=在场。
    分头行动更是如此：另一处场景的人连屋子都不在，先由候选域挡掉。
    """
    candidates = _candidate_pool(game_session, player_char, teammates, scope)
    ref = (chars_ref or "").strip()
    if ref and ref.lower() not in _ALL_TOKENS and ref not in _ALL_TOKENS:
        return _match_named(candidates, ref) or candidates
    if ref:
        return candidates                    # 显式「在场/全体」：整个候选域
    involved = [c for c in (default_targets or []) if c in candidates]
    return involved or candidates


def _resolve_dice_group_targets(
    char_ref: str,
    group_ref: str,
    game_session: GameSession,
    player_char: Character,
    teammates: list[Character] | None,
    scope: list[Character] | None = None,
) -> list[Character]:
    """群检目标：char=在场/全体 或 chars=在场 → 候选域全体；chars=名单 → 域内具名成员。

    候选域同 ``_resolve_san_targets``：分头时是发出该指令的那一组，否则是在场全体。
    """
    candidates = _candidate_pool(game_session, player_char, teammates, scope)
    ref = (group_ref or char_ref or "").strip()
    if not ref or ref in _ALL_TOKENS or ref.lower() in _ALL_TOKENS:
        return candidates
    return _match_named(candidates, ref) or candidates


async def _resolve_opposed(
    db, session_id, kv, module, player_char, teammates, dice_descriptions,
):
    """对抗骰：两方各投一次，比成功等级；同级比技能值高者胜，再平则平局。

    参数：a/b（或 actor/target）= 角色名；a_skill/b_skill（缺省取 skill）= 各自技能。
    """
    a_ref = (kv.get("a") or kv.get("actor") or "").strip()
    b_ref = (kv.get("b") or kv.get("target") or "").strip()
    # 同 [DICE_CHECK]：英文属性键换回中文再示人
    rs = rule_options_service.ruleset_by_id(db, session_id)
    a_skill = rs.check.display_skill_name((kv.get("a_skill") or kv.get("skill") or "").strip())
    b_skill = rs.check.display_skill_name((kv.get("b_skill") or a_skill).strip())
    if not a_ref or not b_ref or not a_skill or not b_skill:
        raise ValueError("对抗检定必须选择双方对象并填写双方技能")

    a_data, a_name, a_is_npc, a_id = _resolve_check_actor(
        a_ref, a_skill, player_char, teammates, module,
    )
    b_data, b_name, b_is_npc, b_id = _resolve_check_actor(
        b_ref, b_skill, player_char, teammates, module,
    )
    # 对抗卡是玩家可见面：玩家还没认出这东西时，不能替 KP 把怪物真名印在卡上。
    # 这正是「叙事写着『一团比夜色更浓的黑』、旁边的卡却写着神话身份」那个漏子。
    # 真名留给 private_content（回灌 KP / 人类 KP 的回执）——守秘人得知道自己在裁定谁。
    mask = npc_identity.build_masker(db, session_id, module)
    a_shown, b_shown = mask(a_name), mask(b_name)
    if (
        (a_id is not None and a_id == b_id)
        or (a_is_npc == b_is_npc and a_name == b_name)
    ):
        raise ValueError("对抗检定的双方不能是同一个对象")

    a_bonus, a_penalty = _parse_bonus_penalty(kv, "a_")
    b_bonus, b_penalty = _parse_bonus_penalty(kv, "b_")
    a_res = rs.check.resolve_skill_check(
        a_data, a_skill, "normal", bonus=a_bonus, penalty=a_penalty,
    )
    b_res = rs.check.resolve_skill_check(
        b_data, b_skill, "normal", bonus=b_bonus, penalty=b_penalty,
    )

    ar, br = _OUTCOME_RANK.get(a_res.outcome, 1), _OUTCOME_RANK.get(b_res.outcome, 1)
    if ar != br:
        winner = "attacker" if ar > br else "defender"
    elif a_res.skill_value != b_res.skill_value:
        winner = "attacker" if a_res.skill_value > b_res.skill_value else "defender"
    else:
        winner = None

    winner_name = a_name if winner == "attacker" else (b_name if winner == "defender" else "")
    shown_winner = a_shown if winner == "attacker" else (b_shown if winner == "defender" else "")
    verdict = f"{shown_winner} 胜" if shown_winner else "平局"
    # 私有回执给 KP（人类 KP 的操作回执 / AI KP 的回灌），一律真名——
    # 守秘人得知道自己在裁定谁，喂它「不明存在」只会把它自己也绕晕。
    private_content = (
        f"对抗骰　{a_name}（{a_skill}）{a_res.description}　vs　"
        f"{b_name}（{b_skill}）{b_res.description}　→　"
        + (f"{winner_name} 胜" if winner_name else "平局")
    )
    public_content = (
        f"对抗骰　{a_shown}（{a_skill}）{a_res.description}　vs　"
        f"{b_shown}（{b_skill}）{b_res.description}　→　{verdict}"
    )
    opposed = {
        "attacker": {
            "name": a_shown, "skill": a_skill, "roll": a_res.roll,
            "target": a_res.target, "outcome": a_res.outcome,
        },
        "defender": {
            "name": b_shown, "skill": b_skill, "roll": b_res.roll,
            "target": b_res.target, "outcome": b_res.outcome,
        },
        "winner": winner,
        "result": verdict,
    }
    blind = (kv.get("visibility") or "open").strip().lower() == "blind"
    if blind:
        dice_content = f"KP 进行了一次对抗暗投：{a_shown} vs {b_shown}（结果仅 KP 可见）"
        dice_meta = {"opposed": True, "blind": True, "kp_manual": True}
    else:
        dice_content = public_content
        dice_meta = {
            "opposed": opposed,
            "a": {**opposed["attacker"], "actor": a_shown, "dice": _check_dice_detail(a_res)},
            "b": {**opposed["defender"], "actor": b_shown, "dice": _check_dice_detail(b_res)},
            "winner": shown_winner or "平局",
            "kp_manual": True,
        }
    ev = session_service.add_event(
        db, session_id, "dice", dice_content, actor_name="系统", metadata=dice_meta,
    )
    yield _make_chunk("dice", dice_content, metadata=dice_meta, event_id=ev.id)
    dice_descriptions.append(
        f"【对抗暗投，仅 KP 可见】{private_content}" if blind else private_content
    )
