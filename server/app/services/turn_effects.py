"""回合中的确定性角色、检定、场景和手书副作用。"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import uuid

from sqlalchemy.orm import Session

from app.ai import call_budget
from app.ai.image_gen import get_image_llm
from app.models.character import Character
from app.models.module import Module
from app.models.session import GameSession
from app.models.session_ledger import SessionLedger
from app.rules import Ruleset, ruleset_for
from app.services import (
    character_service,
    check_gating,
    effect_channel,
    dice_runtime,
    human_kp_service,
    illustration_service,
    npc_identity,
    rule_options_service,
    session_service,
    turn_context,
    world_memory,
)
from app.services.event_protocol import make_chunk as _make_chunk

logger = logging.getLogger(__name__)

ALWAYS_BLIND_SKILLS = dice_runtime.ALWAYS_BLIND_SKILLS
TIER_LABEL = dice_runtime.TIER_LABEL
_check_prompt_text = dice_runtime._check_prompt_text
_resolve_check_actor = dice_runtime._resolve_check_actor
_parse_bonus_penalty = dice_runtime._parse_bonus_penalty
_check_dice_detail = dice_runtime._check_dice_detail
_pool_dice_detail = dice_runtime._pool_dice_detail
_scene_requires_group_check = dice_runtime._scene_requires_group_check
_resolve_san_targets = dice_runtime._resolve_san_targets
_canonical_san_source = dice_runtime._canonical_san_source
_resolve_dice_group_targets = dice_runtime._resolve_dice_group_targets
_ALL_TOKENS = dice_runtime._ALL_TOKENS
_resolve_scene_ref = turn_context._resolve_scene_ref
_scene_name = turn_context._scene_name
_apply_world_memory = turn_context._apply_world_memory
_match_single_npc = turn_context._match_single_npc
_maybe_scene_illustration = illustration_service._maybe_scene_illustration
_illustrate_handout = illustration_service._illustrate_handout


def _update_character_stat(db: Session, char: Character, path: str, value, *, commit: bool = True) -> None:
    """更新角色 system_data 中的嵌套字段并持久化"""
    sd = dict(char.system_data or {})
    parts = path.split(".")
    target = sd
    for p in parts[:-1]:
        if p not in target or not isinstance(target[p], dict):
            target[p] = {}
        target[p] = dict(target[p])
        target = target[p]
    target[parts[-1]] = value
    char.system_data = sd
    db.add(char)
    db.commit() if commit else db.flush()
    db.refresh(char)


def _apply_madness_status(
    db: Session, char: Character, new_san: int, went_insane: bool,
    rs: Ruleset | None = None, *, commit: bool = True,
) -> str | None:
    """据 SAN 结果落疯狂状态（确定性）：SAN 归零→永久疯狂；一次损失≥当前SAN/5→临时疯狂。

    只在新状态比既有更严重时升级（不把昏迷/死亡/永久疯狂降级为临时疯狂）。返回落定的状态或 None。
    """
    if new_san <= 0:
        target = "permanent_insanity"
    elif went_insane:
        target = "temporary_insanity"
    else:
        return None
    rs = rs or ruleset_for(rule_options_service.DEFAULT_RULE_SYSTEM)
    severity = rs.wound.STATUS_SEVERITY
    cur = char.status or "active"
    if severity.get(target, 0) <= severity.get(cur, 0):
        return None  # 既有状态已同等或更严重，不降级
    char.status = target
    if target == "temporary_insanity":
        # 一阵疯狂：掷 1D10 随机症状 + 1D10 回合时长，存进角色卡（影响检定与言行，到期自动解除）。
        sd = dict(char.system_data or {})
        sd["madness"] = rs.madness.make_bout()
        char.system_data = sd
    db.add(char)
    db.commit() if commit else db.flush()
    return target


def _tick_madness_recovery(
    db: Session, session_id: str, chars: list[Character | None],
) -> list[str]:
    """每个玩家行动回合开始时，给在场角色进行中的『一阵疯狂』各减 1 回合；减到 0 → 解除
    （status 回 active、清 system_data.madness），广播恢复消息 + 角色卡刷新。返回待广播 chunks。"""
    out: list[str] = []
    for char in chars:
        if char is None or char.status != "temporary_insanity":
            continue
        sd = dict(char.system_data or {})
        bout = sd.get("madness")
        if not bout:
            continue
        left = int(bout.get("turns_left") or 0) - 1
        if left > 0:
            bout = dict(bout); bout["turns_left"] = left
            sd["madness"] = bout
            char.system_data = sd
            db.add(char); db.commit()
            continue
        sd.pop("madness", None)                 # 到期解除
        char.system_data = sd
        char.status = "active"
        db.add(char); db.commit()
        line = f"{char.name} 从『{bout.get('label')}』的疯狂发作中缓过神来，重新恢复了神智。"
        ev = session_service.add_event(
            db, session_id, "system", line, actor_name="系统",
            metadata={"madness_recovered": True, "actor": char.name},
        )
        out.append(_make_chunk("system", line, event_id=ev.id))
        out.append(_make_chunk("character_update", metadata={"char_id": char.id}))
    return out


# ── 指令执行器（工具循环、真人 KP 共用的单一实现）─────────────────────────────
# 每个函数执行一条指令并返回「待广播的 chunks（事件已落库）」+ 路径各自需要的信息。
# 工具循环的执行器（_build_kp_tool_executor）按工具调用分发；文本指令经 Provider 适配层
# 转成同样的工具调用（app.ai.text_tool_adapter）——执行逻辑只此一份，不复制。


#: 仅后端结算与幂等使用的 pending 字段，不下发进公开事件元数据或 SSE 广播，防止浏览器端剧透。
#: condition_plan 是玩家事先声明的条件分支（「丢到1走大路，否则走小路」），只回灌 KP 续写。
_PRIVATE_PENDING_KEYS = frozenset({
    "source", "beat", "san_key", "san_results", "check_results", "condition_plan",
})


def _condition_plan(kv: dict) -> dict:
    """工具参数里的条件方案 → 可并入 pending 的私有字段（空则不并）。"""
    text = str(kv.get("condition_plan") or "").strip()
    return {"condition_plan": text} if text else {}


def _public_check_meta(pending: dict) -> dict:
    return {
        "check_request": True,
        **{k: v for k, v in pending.items() if k not in _PRIVATE_PENDING_KEYS},
    }


#: 澄清卡选项上限：多了就不是「一键点选」，而是又一次开放式提问。
MAX_CLARIFY_OPTIONS = 4


def _exec_clarify_intent(
    db: Session, session_id: str, game_session: GameSession, module: Module | None,
    kv: dict, player_char: Character, *, extra_prose: str = "",
) -> tuple[list, str]:
    """落一张真歧义确认卡（system 事件，metadata.kind=clarify_intent），返回 (chunks, 回注说明)。

    卡片只问一句、给至多 4 个一键选项；问题与选项都过一遍防剧透清洗（同投骰卡缘由）。
    本轮随即收束，编排层见到这张卡会跳过全部后置副作用——澄清不耗回合。
    """
    question = npc_identity.sanitize_player_check_text(
        db, session_id, game_session, module, str(kv.get("question") or "").strip(),
        extra_prose=extra_prose,
    )
    if not question:
        if str(kv.get("question") or "").strip():
            return [], "确认问题里含有玩家尚未得知的信息，已拦下。请只用玩家已知的事物重新发问，或直接继续叙述。"
        return [], "参数缺失：question 为必填。若玩家意图其实清楚，直接继续叙述。"
    raw_options = kv.get("options") or ""
    if isinstance(raw_options, str):
        raw_options = [x for x in re.split(r"[|｜;；]", raw_options)]
    options: list[str] = []
    for opt in raw_options:
        text = npc_identity.sanitize_player_check_text(
            db, session_id, game_session, module, str(opt or "").strip(), extra_prose=extra_prose,
        )
        if text and text not in options:
            options.append(text)
    options = options[:MAX_CLARIFY_OPTIONS]
    scope = str(kv.get("scope") or "").strip()
    meta = {
        "kind": "clarify_intent",
        "clarify_intent": True,
        "question": question,
        "options": options,
        "scope": scope if scope in ("target", "commitment", "custom_rule") else "target",
        "actor_id": player_char.id if player_char is not None else None,
        "actor": player_char.name if player_char is not None else "",
    }
    ev = session_service.add_event(
        db, session_id, "system", question, actor_name="KP", metadata=meta,
    )
    _mark_clarify_pending(db, game_session)
    chunk = _make_chunk("system", question, actor_name="KP", metadata=meta, event_id=ev.id)
    return [chunk], "已向玩家发出确认问题。本轮就此收束：不要再写推进剧情的旁白，等玩家回答。"


#: 本轮因澄清挂起：下一轮（玩家回答）开头不再推进疯狂计时，澄清不耗回合。
CLARIFY_PENDING_KEY = "clarify_pending"


def _mark_clarify_pending(db: Session, game_session: GameSession) -> None:
    ts = dict(game_session.turn_state or {})
    ts[CLARIFY_PENDING_KEY] = True
    game_session.turn_state = ts
    db.add(game_session)
    db.commit()


def consume_clarify_pending(db: Session, game_session: GameSession) -> bool:
    """读一次即清：上一轮是不是以澄清卡收束的。"""
    ts = dict(game_session.turn_state or {})
    if not ts.pop(CLARIFY_PENDING_KEY, False):
        return False
    game_session.turn_state = ts
    db.add(game_session)
    db.commit()
    return True


async def _exec_san_check(
    db: Session, session_id: str, game_session: GameSession, kv: dict,
    player_char: Character, teammates: list[Character] | None,
    scope: list[Character] | None = None,
    pre_gen_seq: int | None = None,
    extra_prose: str = "",
) -> tuple[list[str], list[str], bool]:
    """执行一条理智检定：真人挂待投请求，AI 角色自动结算。

    返回 (chunks, 已结算结果描述, 是否存在待玩家投骰)。同一角色对同一恐怖源只检定一次。
    ``scope`` 给定时（分头行动：这条指令出自哪一组）限定目睹者候选域；``pre_gen_seq``
    给定时，KP 没写 chars 就退回「本轮真正行动过的人」而非在场全体（在场≠目睹）。
    """
    chunks: list[str] = []
    descs: list[str] = []
    success_loss = (kv.get("success_loss") or "0").strip()
    failure_loss = (kv.get("failure_loss") or "1d6").strip()
    source = (kv.get("source") or "").strip()
    module = db.get(Module, game_session.module_id)
    source = _canonical_san_source(module, game_session.current_scene_id, source)
    # 玩家投骰前唯一能看到的解释就是这张卡：不给缘由，屏幕上就只剩一句「请你投个理智」。
    # KP 没写 reason 时退回恐怖源文本（幂等键先还原成模组写的 trigger），再统一过防剧透守卫——
    # 若命中未揭示怪物名/事件标题/线索名则宁可隐藏该行，也不在投骰卡上剧透。
    raw_reason = (kv.get("reason") or "").strip() or dice_runtime._san_source_label(module, source)
    reason = npc_identity.sanitize_player_check_text(
        db, session_id, game_session, module, raw_reason, extra_prose=extra_prose,
    )
    targets = _resolve_san_targets(
        kv.get("chars"), player_char, teammates, game_session, scope,
        default_targets=turn_context.turn_actor_chars(
            db, session_id, [player_char] + list(teammates or []), pre_gen_seq,
        ),
    )

    # KP 没写恐怖源时，用「本轮玩家行动锚点」顶上幂等键：同一轮里同一个人至多被这种
    # 无名 SAN 扣一次——重新生成时 KP 再发一遍，不会再扣。
    anchor = _turn_anchor_seq(db, session_id, [player_char, *(teammates or [])])
    # san_key：调用方自带的幂等键。真人 KP 没有「重新生成」，每次手动发起都是一次新的
    # 恐怖遭遇，按轮去重只会吞掉同一轮里第二次真不同的无名 SAN。
    key_source = source or str(kv.get("san_key") or "").strip() or f"turn:{anchor}"
    _sync_san_turn(db, game_session, anchor)
    # 同一角色对同一恐怖源只检定一次：用 session_ledger.san_checked 记 "source|char_id"。
    led = game_session.ledger
    san_checked = set((led.san_checked if led else []) or [])
    canonical_checked: set[str] = set()
    for item in san_checked:
        stored_source, separator, stored_char_id = str(item).rpartition("|")
        if not separator:
            canonical_checked.add(str(item))
            continue
        canonical_checked.add(
            f"{_canonical_san_source(module, game_session.current_scene_id, stored_source)}"
            f"|{stored_char_id}"
        )
    human_targets: list[Character] = []

    for tchar in targets:
        key = f"{key_source}|{tchar.id}"
        if key in canonical_checked:
            _consume_san_credit(db, game_session, tchar.id, key_source, exact=True)
            continue  # 该角色已对此恐怖源检定过，不重复
        if session_service.find_pending_san_check(db, session_id, tchar.id, key_source):
            continue
        if _consume_san_credit(db, game_session, tchar.id, key_source):
            canonical_checked.add(key)
            continue  # 重新生成时换了说法的同一恐怖源：被回滚那版已经扣过
        if session_service.is_human_controlled(db, session_id, tchar.id):
            human_targets.append(tchar)
            continue
        auto_chunks, auto_desc = _settle_san_target(
            db, session_id, game_session, tchar, success_loss, failure_loss, key_source,
        )
        chunks.extend(auto_chunks)
        descs.append(auto_desc)
        canonical_checked.add(key)

    if not human_targets:
        return chunks, descs, False

    batch_id = uuid.uuid4().hex
    for tchar in human_targets:
        check_id = uuid.uuid4().hex
        pending = {
            "id": check_id,
            "kind": "san_check",
            "skill": "SAN",
            "difficulty": "normal",
            "char_ref": tchar.name,
            "char_id": tchar.id,
            "actor_name": tchar.name,
            "source": source,
            "san_key": key_source,   # 幂等键（KP 没写 source 时是本轮锚点）；source 留作展示
            "reason": reason,
            "success_loss": success_loss,
            "failure_loss": failure_loss,
            "san_batch_id": batch_id,
            "san_results": list(descs),
        }
        session_service.add_pending_check(db, session_id, pending)
        # 走同一张映射表而不是再硬编码一次「理智」：两条路径各写各的，
        # 迟早会出现一边显示「理智」、另一边显示「SAN」这种对不上的情况。
        prompt_text = _check_prompt_text(
            tchar.name, rule_options_service.ruleset(db, game_session).check.display_skill_name("SAN"),
            "normal",
        )
        meta = _public_check_meta(pending)
        ev = session_service.add_event(
            db, session_id, "system", prompt_text, actor_name="系统", metadata=meta,
        )
        chunks.append(_make_chunk(
            "check_request", prompt_text, metadata=meta,
            event_id=ev.id, actor_id=tchar.id,
        ))
    return chunks, descs, True


def _turn_anchor_seq(db: Session, session_id: str, party: list[Character]) -> int:
    """本轮锚点：最后一条玩家方（真人 + AI 队友）行动/发言的序号；重新生成不会动它。"""
    ids = {c.id for c in party if c is not None}
    return max(
        (
            ev.sequence_num or 0 for ev in session_service.get_session_events(db, session_id)
            if ev.event_type in ("action", "dialogue") and ev.actor_id in ids
        ),
        default=0,
    )


# ── 本轮 SAN 结算簿（turn_state.san_turn）──────────────────────────────────
# 账本按「恐怖源|角色」去重，挡不住重新生成时 KP 换个说法（「床下的尸体」→「床底那具
# 尸体」）。模糊匹配措辞又会误合并同场景里真不同的恐怖源，所以改从「重新生成」这个
# 事实入手：本轮已结算的 SAN 记在 settled；回滚 KP 输出时整体转成 credit。重生成的
# KP 再给同一角色下 SAN、账本又认不出时，先抵掉该角色一条 credit 不再扣——每次生成
# 内部的不同恐怖源照常各扣各的，换轮（锚点变化）则整簿清空。


def _sync_san_turn(db: Session, game_session: GameSession, anchor: int) -> None:
    """锚点变了（玩家方又行动了）就开一本新的结算簿。"""
    ts = dict(game_session.turn_state or {})
    book = ts.get("san_turn")
    if isinstance(book, dict) and book.get("anchor") == anchor:
        return
    ts["san_turn"] = {"anchor": anchor, "settled": [], "credit": []}
    game_session.turn_state = ts
    db.commit()


def _consume_san_credit(
    db: Session, game_session: GameSession, char_id: str, source: str, *, exact: bool = False,
) -> bool:
    """抵掉该角色一条回滚留下的 credit（同措辞的优先），抵上了就记账并视同已检定。

    ``exact``：账本已认出同一恐怖源时只销同措辞那条——否则它留着，会被同一版里
    另一处真不同的恐怖源错抵。抵掉的条目经 _mark_san_checked 回到 settled，
    再次重新生成仍能抵。
    """
    book = dict((game_session.turn_state or {}).get("san_turn") or {})
    credit = [list(item) for item in book.get("credit") or []]
    mine = [item for item in credit if item and item[0] == char_id]
    hit = next((item for item in mine if item[1:] == [source]), None)
    if hit is None and not exact and mine:
        hit = mine[0]
    if hit is None:
        return False
    credit.remove(hit)
    book["credit"] = credit
    ts = dict(game_session.turn_state or {})
    ts["san_turn"] = book
    game_session.turn_state = ts
    # 抵扣与记账同一次提交：抵掉了却没记上，下一次重新生成就会再扣一次。
    _mark_san_checked(db, game_session, source, char_id, commit=False)
    db.commit()
    return True


def _mark_san_checked(
    db: Session, game_session: GameSession, source: str, char_id: str, *, commit: bool = True,
) -> None:
    """在结算完成后记录恐怖源幂等键；待投路径须在 housekeeping 收尾后调用。"""
    if not source:
        return
    led = db.get(SessionLedger, game_session.id)
    if led is None:
        led = SessionLedger(session_id=game_session.id)
        db.add(led)
    checked = set(led.san_checked or [])
    checked.add(f"{source}|{char_id}")
    led.san_checked = sorted(checked)
    book = (game_session.turn_state or {}).get("san_turn")
    if isinstance(book, dict):
        book = dict(book)
        book["settled"] = [*(book.get("settled") or []), [char_id, source]]
        ts = dict(game_session.turn_state or {})
        ts["san_turn"] = book
        game_session.turn_state = ts
    db.commit() if commit else db.flush()


def _settle_san_target(
    db: Session,
    session_id: str,
    game_session: GameSession,
    tchar: Character,
    success_loss: str,
    failure_loss: str,
    source: str,
    *,
    mark_checked: bool = True,
    consume_check_id: str | None = None,
) -> tuple[list[str], str]:
    """掷出并结算单个角色的 SAN；自动路径与玩家点击后的路径共用。

    ``consume_check_id``（玩家点投骰）：待投卡的消费也并进同一笔事务——结算与消费要么都发生、
    要么都不发生，不会出现「SAN 已扣、卡还挂着、再点一次又扣」。卡已被消费则视为重复，不结算。

    经效果通道：SAN 数值、疯狂状态、骰子事件与（``mark_checked`` 时）恐怖源台账同一次提交，
    中途失败整笔回滚——不会出现「已经扣了 SAN、台账却没记上，重新生成再扣一次」。
    """
    rs = rule_options_service.ruleset(db, game_session)

    def apply(receipt: dict) -> tuple[list[str], str]:
        if consume_check_id:
            session_service.pop_pending_check(db, session_id, consume_check_id, commit=False)
        return _apply_san_settlement(
            db, session_id, game_session, tchar, success_loss, failure_loss, source, rs,
            receipt=receipt, mark_checked=mark_checked,
        )

    return effect_channel.execute(
        db, session_id,
        effect_channel.EffectProposal(effect_channel.SanChange(tchar.id, source), "system", 0),
        apply, duplicate=([], ""),
        already=lambda: bool(consume_check_id) and session_service.get_pending_check(
            db, session_id, consume_check_id,
        ) is None,
    )


def _apply_san_settlement(
    db: Session, session_id: str, game_session: GameSession, tchar: Character,
    success_loss: str, failure_loss: str, source: str, rs: Ruleset,
    *, receipt: dict, mark_checked: bool,
) -> tuple[list[str], str]:
    char_data = {
        "base_attributes": tchar.base_attributes,
        "skills": tchar.skills,
        "system_data": tchar.system_data,
    }
    result = rs.sanity.san_check(char_data, success_loss, failure_loss)
    check = result["check"]
    _update_character_stat(db, tchar, "sanity.current", result["new_san"], commit=False)

    outcome_text = "成功" if check.outcome in (
        "critical_success", "hard_success", "success",
    ) else "失败"
    dice_content = (
        f"{tchar.name}｜理智检定：{check.description}\n"
        f"SAN 损失：{result['san_loss']}（{result['old_san']} → {result['new_san']}）"
    )
    madness = _apply_madness_status(
        db, tchar, result["new_san"], result["went_insane"], rs, commit=False,
    )
    if madness == "permanent_insanity":
        dice_content += "\n永久疯狂！SAN 归零，调查员就此永远失常。"
    elif madness == "temporary_insanity":
        bout = (tchar.system_data or {}).get("madness") or {}
        symptom = f"：【{bout.get('label')}】{bout.get('manifest')}" if bout else ""
        dice_content += (
            f"\n临时疯狂发作{symptom}"
            f"（约 {bout.get('turns_left', '?')} 回合内影响其检定与言行）"
        )

    dice_meta = {
        "skill": "SAN",
        "actor": tchar.name,
        "skill_value": result["old_san"],
        "old_san": result["old_san"],
        "roll": check.roll,
        "target": check.target,
        "outcome": outcome_text,
        "san_loss": result["san_loss"],
        "new_san": result["new_san"],
        "went_insane": result["went_insane"],
        "check_dice": _check_dice_detail(check),
    }
    loss_roll = result.get("loss_roll")
    if loss_roll is not None:
        dice_meta["dice"] = _pool_dice_detail(loss_roll)
    else:
        dice_meta["dice"] = {
            "kind": "pool", "notation": "0", "dice": [],
            "modifier": result["san_loss"], "total": result["san_loss"],
        }
    # 执行凭据只进库（随事件审计），不随广播下发给玩家端。
    ev = session_service.add_event(
        db, session_id, "dice", dice_content,
        actor_name="系统", metadata={**dice_meta, "effect": receipt}, commit=False,
    )
    chunks = [
        _make_chunk("dice", dice_content, metadata=dice_meta, event_id=ev.id),
        _make_chunk("character_update", metadata={"char_id": tchar.id}),
    ]
    # 临时疯狂：症状与时长各掷 1D10，单独落一条骰子事件——玩家看到点数，而不是凭空出现症状。
    if madness == "temporary_insanity":
        bout = (tchar.system_data or {}).get("madness") or {}
        symptom_roll = int(bout.get("symptom_roll") or 0)
        duration_roll = int(bout.get("duration_roll") or bout.get("turns_left") or 0)
        if symptom_roll:
            mad_meta = {
                "skill": "疯狂发作",
                "actor": tchar.name,
                "dice": {
                    "kind": "pool", "notation": "1d10",
                    "dice": [{"sides": 10, "value": symptom_roll}],
                    "modifier": 0, "total": symptom_roll,
                },
                "madness": {
                    "symptom_roll": symptom_roll,
                    "label": bout.get("label"),
                    "duration_roll": duration_roll,
                },
            }
            mad_content = (
                f"{tchar.name}｜疯狂症状 1D10 = {symptom_roll} → {bout.get('label')}；"
                f"持续 1D10 = {duration_roll} 回合"
            )
            mad_ev = session_service.add_event(
                db, session_id, "dice", mad_content, actor_name="系统",
                metadata=mad_meta, commit=False,
            )
            chunks.append(
                _make_chunk("dice", mad_content, metadata=mad_meta, event_id=mad_ev.id),
            )
    desc = (
        f"{tchar.name} 理智检定（{outcome_text}）：损失 {result['san_loss']} SAN"
        f"（{result['old_san']}→{result['new_san']}）"
    )
    if mark_checked:
        _mark_san_checked(db, game_session, source, tchar.id, commit=False)
    return chunks, desc


def _resolve_hp_target(
    target_str: str, player_char: Character, teammates: list[Character] | None,
) -> Character | None:
    """把 HP_CHANGE 的 target= 解析成玩家方角色：空/player/主角/主角名→主角；队友名→该队友。

    NPC 或匹配不到 → None（NPC 的 HP 本系统不逐一追踪，维持不结算）。
    """
    name = (target_str or "").strip()
    if not name or name.lower() == "player" or name in ("主角", "玩家", player_char.name):
        return player_char
    # 先精确再模糊：「李」与「李四」同队时，按子串先撞上谁全看排序
    exact = next((t for t in (teammates or []) if t.name == name), None)
    if exact is not None:
        return exact
    for t in (teammates or []):
        if t.name and (name in t.name or t.name in name):
            return t
    return None


# ── 规则固定的治疗效果确定性结算（不依赖 KP 自觉发 HP_CHANGE）──
_HEAL_SUCCESS_OUTCOMES = ("critical_success", "hard_success", "success")


def _heal_kind(skill: str) -> str | None:
    """技能名 → 治疗类型：急救 / 医学 / None（非治疗技能）。"""
    s = skill or ""
    if "急救" in s:
        return "first_aid"
    if "医学" in s:
        return "medicine"
    return None


def _infer_heal_target(
    medic_id: str | None, player_char: Character, teammates: list[Character] | None,
) -> Character | None:
    """治疗检定没显式给 target 时推断被治疗者：排除施救者后，优先唯一的濒死者，否则唯一的受伤者。

    多人濒死/多人受伤（且无唯一濒死）时不猜——宁可不治也不治错人（要求 KP 明确 target）。
    这样急救不再依赖 KP 记得写 target：施救对象通常就是那个倒下/流血的队友。
    """
    def _hp(c: Character) -> tuple[int, int]:
        hp = (c.system_data or {}).get("hitPoints") or {}
        return int(hp.get("current") or 0), int(hp.get("max") or 0)

    cands = [c for c in ([player_char] + list(teammates or [])) if c and c.id != medic_id]
    dying = [c for c in cands if _hp(c)[0] <= 0 or c.status in ("dying", "unconscious")]
    if dying:
        return dying[0] if len(dying) == 1 else None
    wounded = [c for c in cands if _hp(c)[0] < _hp(c)[1]]
    return wounded[0] if len(wounded) == 1 else None


def _apply_heal_on_success(
    db: Session, session_id: str, target: Character | None, skill: str, outcome: str,
) -> list[str]:
    """急救/医学检定成功 → 引擎确定性给目标回血（规则固定效果，KP 不必也不该再发 HP_CHANGE）。

    急救：回 1 点，濒死（HP≤0/昏迷）则稳住并唤醒；医学：回 1D3。每处伤只成功处理一次
    （system_data.firstAidUsed，受新伤时由 _exec_hp_change 清零）。失败/非治疗技能/无目标不结算。
    返回可读结算 chunks（system 事件，已落库）。
    """
    kind = _heal_kind(skill)
    if kind is None or outcome not in _HEAL_SUCCESS_OUTCOMES or target is None:
        return []
    sd = dict(target.system_data or {})
    if sd.get("firstAidUsed"):
        line = f"{target.name} 这处伤已被成功处理过（每处伤急救/医学各只能成功一次），本次不叠加。"
        ev = session_service.add_event(db, session_id, "system", line, actor_name="系统",
                                       metadata={"heal": 0, "actor": target.name})
        return [_make_chunk("system", line, event_id=ev.id)]
    hp = dict(sd.get("hitPoints") or {})
    old = int(hp.get("current") or 0)
    max_hp = int(hp.get("max") or old or 1)
    dying = old <= 0 or target.status in ("dying", "unconscious")
    heal = 1 if kind == "first_aid" else random.randint(1, 3)
    new_hp = min(max_hp, max(old, 0) + heal)
    if dying:
        new_hp = max(new_hp, 1)   # 濒死稳住：至少留 1 点临时生命

    _update_character_stat(db, target, "hitPoints.current", new_hp)
    sd = dict(target.system_data or {})
    sd["firstAidUsed"] = True          # once-per-wound：直到受新伤才清
    target.system_data = sd
    if dying and new_hp > 0 and target.status in ("dying", "unconscious"):
        target.status = "active"        # 成功急救稳住濒死 / 唤醒昏迷
    db.add(target)
    db.commit()
    # 规则钩子的急救后效果（如止血）：与战斗内的急救动作同一个出口
    effects = rule_options_service.ruleset_by_id(db, session_id).wound.after_first_aid(
        {"conditions": list(sd.get("conditions") or [])},
    )
    stanched = character_service.change_conditions(db, target, remove=effects["conditions_remove"])

    label = "急救" if kind == "first_aid" else "医学"
    gained = new_hp - max(old, 0)
    line = f"{target.name} 经{label}恢复 {gained} 点生命（HP {old} → {new_hp}）"
    if dying:
        line += "，伤势稳住、脱离濒死"
    if stanched:
        line += "".join(f"\n{target.name} {t}" for t in effects["lines"])
    ev = session_service.add_event(db, session_id, "system", line, actor_name="系统",
                                   metadata={"heal": gained, "old_hp": old, "new_hp": new_hp,
                                             "actor": target.name})
    return [
        _make_chunk("system", line, event_id=ev.id),
        _make_chunk("character_update", metadata={"char_id": target.id}),  # 刷新角色卡 HP
    ]


async def _exec_hp_change(
    db: Session, session_id: str, player_char: Character,
    target_str: str, delta_str: str, reason: str,
    module: Module | None = None,
    teammates: list[Character] | None = None,
    target: Character | None = None,
    *, source: effect_channel.EffectSource = "manual",
) -> list[str]:
    """所有 HP 来源共用效果通道；自动提案同轮去重，真人重复操作保持独立。"""
    char = target or _resolve_hp_target(target_str, player_char, teammates)
    if char is None:
        return []
    try:
        delta = int(str(delta_str).strip())
    except ValueError:
        return []
    proposal = effect_channel.EffectProposal(
        effect_channel.HpChange(char.id, delta, reason or ""), source,
        _turn_anchor_seq(db, session_id, [player_char, *(teammates or [])]),
    )
    return effect_channel.execute(
        db, session_id, proposal,
        lambda receipt: _apply_hp_change(
            db, session_id, player_char, target_str, delta_str, reason,
            module, teammates, char, receipt=receipt,
        ), duplicate=[],
    )


def _apply_hp_change(
    db: Session, session_id: str, player_char: Character,
    target_str: str, delta_str: str, reason: str,
    module: Module | None = None,
    teammates: list[Character] | None = None,
    target: Character | None = None,
    *, receipt: dict | None = None,
) -> list[str]:
    """执行一条 HP 变化结算（target=player/主角 或队友名；NPC/匹配不到则不结算）。返回 chunks。

    确定性规则钩子（CoC 7e，不依赖 KP 自觉）：单次伤害 ≥ 最大 HP 一半即重伤（阈值随本局村规
    major_wound_divisor，与战斗结算 rs.wound.is_major_wound 同一口径）——
    落 major_wound 状态并**系统自动**过一次体质（CON）检定，失败则昏迷（unconscious）。
    昏迷判定是被动生理反应而非玩家主动行动，故不走「待玩家投骰」、直接自动掷。
    队友受伤同样结算（多人局队友也会重伤/昏迷）。
    ``target`` 给定时（真人 KP 从下拉里点了具体角色）不再按名字解析。
    """
    char = target or _resolve_hp_target(target_str, player_char, teammates)
    if char is None:
        return []
    try:
        delta = int(str(delta_str).strip())
    except ValueError:
        return []
    reason = (reason or "").strip()
    hp_data = char.system_data.get("hitPoints", {})
    old_hp = hp_data.get("current", 0)
    # 撤销台账：「重新生成」回滚本轮 KP 产物时据此把角色卡复原（见 rollback_last_kp_output），
    # 否则重生成的 KP 再判一次同一处伤害，就成了双扣。
    old_status = char.status
    old_first_aid = (char.system_data or {}).get("firstAidUsed")
    old_conditions = list((char.system_data or {}).get("conditions") or [])
    max_hp = hp_data.get("max", old_hp)
    new_hp = max(0, min(max_hp, old_hp + delta))

    _update_character_stat(db, char, "hitPoints.current", new_hp, commit=False)
    if delta < 0 and (char.system_data or {}).get("firstAidUsed"):
        # 受新伤 = 新的急救机会：清 once-per-wound 标记，否则之前被急救过的人再受伤后救不了。
        sd = dict(char.system_data or {}); sd["firstAidUsed"] = False
        char.system_data = sd; db.add(char); db.flush()

    chunks: list[str] = []
    rs = rule_options_service.ruleset_by_id(db, session_id)
    if delta < 0:
        dmg = abs(delta)
        hp_content = f"{char.name} 受到 {dmg} 点伤害（HP {old_hp} → {new_hp}）"
        if reason:
            hp_content += f"——{reason}"
        major_wound = max_hp > 0 and rs.wound.is_major_wound(dmg, max_hp)
        already_major = char.status == "major_wound"
        if max_hp > 0 and dmg > max_hp:
            # 单次伤害 > 最大 HP → 当场毙命（CoC 7e）
            char.status = "dead"; db.add(char); db.flush()
            hp_content += "\n单次伤害超过最大生命值，当场毙命！"
        elif new_hp <= 0:
            # 归零：受过重伤（本击重伤 或 已带重伤标记）→ 濒死；只受轻伤 → 昏迷（稳定、不致死）
            if major_wound or already_major:
                char.status = "dying"
                hp_content += "\n濒死！需急救稳住，否则每轮体质检定失败即死。"
            else:
                char.status = "unconscious"
                hp_content += "\n昏迷倒地（生命值归零，但只受轻伤、伤势稳定、不致死）。"
            db.add(char); db.flush()
            major_wound = False   # 已按归零结算，不再走下方「未归零重伤体质检定」
        elif major_wound:
            hp_content += "\n重伤！"
        # 规则钩子（如流血）：与战斗的 resolve_wound 同一个出口。体质检定在下面单独落骰子事件，
        # 这里给钩子的 status 是「检定之前」的——流血只看人死没死，与昏迷与否无关。
        status = char.status if char.status in ("dead", "dying", "unconscious") else (
            "major_wound" if major_wound else "ok")
        effects = rs.wound.wound_effects(
            {"new_hp": new_hp, "status": status, "lines": []}, dmg, max_hp,
            {"base_attributes": char.base_attributes, "skills": char.skills,
             "system_data": char.system_data},
        )
        if character_service.change_conditions(db, char, add=effects["conditions_add"], commit=False):
            hp_content += "".join(f"\n{line}" for line in effects["lines"])
    else:
        hp_content = f"{char.name} 恢复 {delta} 点生命（HP {old_hp} → {new_hp}）"
        if reason:
            hp_content += f"——{reason}"
        major_wound = False

    ev = session_service.add_event(
        db, session_id, "system", hp_content,
        actor_name="系统", commit=False,
        metadata={
            "effect": receipt or {},
            "hp_change": delta, "old_hp": old_hp, "new_hp": new_hp, "actor": char.name,
            "undo": {
                "char_id": char.id, "hp": old_hp, "status": old_status,
                "first_aid_used": old_first_aid,
                "conditions_added": [
                    c for c in (char.system_data or {}).get("conditions") or []
                    if c not in old_conditions
                ],
            },
        },
    )
    chunks.append(_make_chunk("system", hp_content, event_id=ev.id))

    # 重伤（未至濒死）→ 状态落库 + 自动体质检定判昏迷。与 HP 同事务，失败则整次伤害回滚。
    if major_wound and new_hp > 0 and module is not None:
        char.status = "major_wound"
        db.add(char)
        db.flush()
        cdata = {
            "base_attributes": char.base_attributes,
            "skills": char.skills,
            "system_data": char.system_data,
        }
        result = rs.check.resolve_skill_check(cdata, "体质", "normal")
        con_content = (
            f"{char.name}｜重伤体质检定（判定是否昏迷）：{result.description}"
        )
        if result.outcome in ("failure", "fumble"):
            char.status = "unconscious"
            db.add(char)
            db.flush()
            con_content += f"\n{char.name} 眼前一黑，昏迷倒地！"
        dev = session_service.add_event(
            db, session_id, "dice", con_content,
            actor_name="系统", commit=False, metadata={
                "skill": "体质", "roll": result.roll, "target": result.target,
                "outcome": result.outcome, "actor": char.name,
                "major_wound_check": True, "dice": _check_dice_detail(result),
                "undo_of": ev.id,   # 随这次扣血一起回滚
            },
        )
        chunks.append(_make_chunk("dice", con_content, event_id=dev.id))
    # 通知前端刷新角色卡（HP/状态已变）——与 inventory_update 同一套刷新机制。
    chunks.append(_make_chunk("character_update", metadata={"char_id": char.id}))
    chunks.extend(_sync_combatant_hp(db, session_id, char, commit=False))
    return chunks


def _sync_combatant_hp(db: Session, session_id: str, char: Character, *, commit: bool = True) -> list[str]:
    """兼容入口：实际实现归属 ``combat_service.sync_combatant_hp``。"""
    from app.services import combat_service

    return combat_service.sync_combatant_hp(db, session_id, char, commit=commit)


def _normalized_dice_pool(
    rs, char_data: dict, actor: str, skill_name: str, difficulty: str,
    bonus: int, penalty: int, modifier_reason: str,
) -> tuple[int, int]:
    """KP/规划器给的奖惩骰经 rs.check 渠道归一（同一事实只计一次），被丢掉的记日志备查。"""
    ch = rs.check.normalize_channels(
        char_data, skill_name, difficulty, bonus, penalty, modifier_reason,
    )
    for d in ch.dropped:
        logger.info(
            "检定渠道归一：%s·%s（%s）丢弃%s骰×%d——%s",
            actor, skill_name, difficulty, "奖励" if d["kind"] == "bonus" else "惩罚", d["n"], d["reason"],
        )
    return ch.bonus, ch.penalty


async def _exec_dice_check(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    kv: dict, player_char: Character, teammates: list[Character] | None,
    scope: list[Character] | None = None,
    extra: dict | None = None,
    extra_prose: str = "",
) -> tuple[list[str], list[str], bool, bool | None]:
    """执行一条技能检定。返回 (chunks, 回灌 KP 的结果描述, 是否挂成「待玩家投骰」)。

    真人控制、非暗投 → 不自动掷，挂 pending 并广播检定提示（pending=True，本轮就此收束）；
    NPC 暗骰 / AI 队友 / 暗投 → 系统自动掷，结果回灌。
    ``scope`` 给定时（分头行动：这条指令出自哪一组）限定群检候选域，缺省为在场全体。
    """
    chunks: list[str] = []
    descs: list[str] = []
    # 英文属性键（KP 偶尔写 skill=STR）在这里换回中文：取值那层认得英文键，
    # 但检定提示与结果卡都直接拿它示人，不换就成了「STR 检定」这种机器话。
    rs = rule_options_service.ruleset(db, game_session)
    skill_name = rs.check.display_skill_name((kv.get("skill") or "").strip())
    if not skill_name:
        return chunks, descs, False, None
    difficulty = (kv.get("difficulty") or "normal").strip() or "normal"
    char_ref = (kv.get("char") or "").strip()
    # 兼容旧模组：planner/旧 KP 没有携带 chars 时，只有明确唯一的场景群检机制点才补全。
    # 显式 char/chars 永远优先，多个同技能机制点则不猜。
    if not char_ref and not (kv.get("chars") or "").strip():
        if _scene_requires_group_check(module, game_session, player_char, skill_name):
            char_ref = "在场"
    blind = (kv.get("visibility") or "open").strip().lower() == "blind"
    # 心理学等技能一律强制暗投：即使 KP 写了 visibility=open 或没写，也不挂「待玩家投骰」、
    # 不广播达成等级——结果只回灌 KP，玩家永远看不到成败。
    if any(s in skill_name for s in ALWAYS_BLIND_SKILLS):
        blind = True
    source = (kv.get("source") or "").strip()
    bonus, penalty = _parse_bonus_penalty(kv)
    # 奖惩骰的理由：奖惩骰实打实地改了成败概率，玩家有权知道凭什么加。
    # 原始文案留给规则渠道归一（判断是否与疯狂/升档重复），展示前过防剧透守卫。
    modifier_reason = (kv.get("modifier_reason") or "").strip()
    public_modifier_reason = npc_identity.sanitize_player_check_text(
        db, session_id, game_session, module, modifier_reason, extra_prose=extra_prose,
    )
    # 「凭什么要我投这个骰」：只认 KP 明写的 reason，并过防剧透守卫。source 是**检定针对的对象**
    # （「书桌暗格」），玩家还没发现它时把它印在卡上就等于替 KP 剧透，不做兜底。
    reason = npc_identity.sanitize_player_check_text(
        db, session_id, game_session, module, (kv.get("reason") or "").strip(),
        extra_prose=extra_prose,
    )

    # 群检：char=在场/全体 或 chars=<名单> → 在场成员各自检定。公开骰遵守控制权：
    # AI 席立即自动投，真人席逐人挂待投；暗投仍全部自动结算，避免无人可见却卡住流程。
    group_ref = (kv.get("chars") or "").strip()
    if char_ref in _ALL_TOKENS or group_ref:
        targets = _resolve_dice_group_targets(
            char_ref, group_ref, game_session, player_char, teammates, scope,
        )
        human_targets = [
            c for c in targets
            if not blind and session_service.is_human_controlled(db, session_id, c.id)
        ]
        # 同一群检已挂过待投时整批视为重复，不让 AI 成员再次自动掷一遍。
        if any(
            session_service.find_pending_check(
                db, session_id, c.id, skill_name, difficulty,
            )
            for c in human_targets
        ):
            return chunks, descs, True, None

        def _pool(c: Character) -> tuple[int, int]:
            cdata = {
                "base_attributes": c.base_attributes, "skills": c.skills, "system_data": c.system_data,
            }
            return _normalized_dice_pool(
                rs, cdata, c.name, skill_name, difficulty, bonus, penalty, modifier_reason,
            )

        group_any_success = False
        group_any_fumble = False
        last_event_id = None
        for c in targets:
            if c in human_targets:
                continue
            cdata = {
                "base_attributes": c.base_attributes,
                "skills": c.skills,
                "system_data": c.system_data,
            }
            c_bonus, c_penalty = _pool(c)
            rc, rd, succeeded, fumbled = await _auto_roll_check(
                db, session_id, game_session, module, cdata, c.name, False,
                skill_name, difficulty, blind, source, c_bonus, c_penalty, public_modifier_reason,
                gate=False, char_id=c.id,
            )
            last_event_id = next(
                (getattr(ch, "id", None) for ch in rc if getattr(ch, "type", "") == "dice"),
                None,
            ) or last_event_id
            chunks += rc
            descs += rd
            group_any_success = group_any_success or succeeded
            group_any_fumble = group_any_fumble or fumbled
        if not human_targets:
            # 群检全部自动结算：任一成功即算通过，与手动群检的汇总口径一致。
            if last_event_id:
                chunks += check_gating.record_auto_check(
                    db, session_id, game_session, event_id=last_event_id, skill=skill_name,
                    succeeded=group_any_success, module=module,
                    on_first_clue=illustration_service._maybe_clue_illustration,
                )
            return chunks, descs, False, group_any_success

        batch_id = uuid.uuid4().hex
        for c in human_targets:
            check_id = uuid.uuid4().hex
            c_bonus, c_penalty = _pool(c)
            pending = {
                "id": check_id,
                "kind": "group_check",
                "skill": skill_name,
                "difficulty": difficulty,
                "char_ref": f"character:{c.id}",
                "char_id": c.id,
                "actor_name": c.name,
                "source": source,
                "reason": reason,
                "bonus": c_bonus,
                "penalty": c_penalty,
                "modifier_reason": public_modifier_reason,
                "check_batch_id": batch_id,
                "check_results": list(descs),
                "check_any_success": group_any_success,
                "check_any_fumble": group_any_fumble,
                **_condition_plan(kv),
            }
            if extra:
                pending.update(extra)
            session_service.add_pending_check(db, session_id, pending)
            prompt_text = _check_prompt_text(
                c.name, skill_name, difficulty, c_bonus, c_penalty, public_modifier_reason,
            )
            meta = _public_check_meta(pending)
            ev = session_service.add_event(
                db, session_id, "system", prompt_text, actor_name="系统", metadata=meta,
            )
            chunks.append(_make_chunk(
                "check_request", prompt_text, metadata=meta,
                event_id=ev.id, actor_id=c.id,
            ))
        return chunks, descs, True, None

    char_data, disp_name, is_npc, char_id = _resolve_check_actor(
        char_ref, skill_name, player_char, teammates, module,
    )
    # 检定卡是玩家可见面：玩家还没认出来的 NPC 用对外称呼。真名留给回灌 KP 的描述——
    # KP 得知道自己在给谁投骰，喂它「不明存在」只会把它自己也绕晕。
    shown_name = npc_identity.build_masker(db, session_id, module).with_prose(extra_prose)(disp_name)
    bonus, penalty = _normalized_dice_pool(
        rs, char_data, disp_name, skill_name, difficulty, bonus, penalty, modifier_reason,
    )

    # req 1/2：真人控制、且非暗投的检定 → 不自动掷，挂成「待玩家投骰」并给出提示；
    # NPC 暗骰 / AI 队友 / 暗投 仍由系统自动掷（无人点投骰，避免卡住）。
    if (
        not is_npc and not blind
        and session_service.is_human_controlled(db, session_id, char_id)
    ):
        # 去重：分头行动下同一 plan 被注入每个分组，多组常各自吐出同一条 [DICE_CHECK]，
        # 合并文本后逐条处理会重复挂 pending、弹出两张相同的投骰卡。已存在等价（同角色+技能+
        # 难度）待投检定则跳过——不重复挂、不再广播 check_request（仍返回 True 收束本轮）。
        if session_service.find_pending_check(db, session_id, char_id, skill_name, difficulty):
            return chunks, descs, True, None
        check_id = uuid.uuid4().hex
        pending = {
            "id": check_id, "skill": skill_name, "difficulty": difficulty,
            "char_ref": char_ref, "char_id": char_id, "actor_name": shown_name,
            "source": source, "reason": reason, "bonus": bonus, "penalty": penalty,
            "modifier_reason": public_modifier_reason,
            **_condition_plan(kv),
        }
        if extra:
            pending.update(extra)
        # 治疗类检定：确定被治疗者（KP 显式 target 优先；缺失/误写成施救者自己 → 推断濒死/受伤队友），
        # 投骰成功后由系统确定性回血——不再依赖 KP 记得写 target。
        if _heal_kind(skill_name):
            tgt_str = (kv.get("target") or "").strip()
            heal_target = _resolve_hp_target(tgt_str, player_char, teammates) if tgt_str else None
            if heal_target is None or heal_target.id == char_id:
                heal_target = _infer_heal_target(char_id, player_char, teammates) or heal_target
            if heal_target is not None:
                pending["heal_target_id"] = heal_target.id
        session_service.add_pending_check(db, session_id, pending)
        prompt_text = _check_prompt_text(
            shown_name, skill_name, difficulty, bonus, penalty, public_modifier_reason,
        )
        meta = _public_check_meta(pending)
        ev = session_service.add_event(
            db, session_id, "system", prompt_text, actor_name="系统", metadata=meta,
        )
        chunks.append(_make_chunk(
            "check_request", prompt_text, metadata=meta,
            event_id=ev.id, actor_id=char_id,
        ))
        return chunks, descs, True, None  # 等玩家 /roll，本轮不掷、不续写

    rc, rd, _succeeded, _fumbled = await _auto_roll_check(
        db, session_id, game_session, module, char_data, disp_name, is_npc,
        skill_name, difficulty, blind, source, bonus, penalty, public_modifier_reason,
        public_name=shown_name, char_id=None if is_npc else char_id,
    )
    return chunks + rc, descs + rd, False, _succeeded


async def _exec_roll_dice(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    kv: dict, player_char: Character, teammates: list[Character] | None,
    *, extra_prose: str = "",
) -> tuple[list[str], list[str], bool, str]:
    """执行一次自定义/随机决定骰（如 1d2、1d6、2d6+1）。

    返回 ``(chunks, 回灌 KP 的结果描述, 是否挂成待玩家投骰, 错误说明)``：
    - 真人控制且明骰 → 挂 pending（kind=generic_roll）并广播投骰卡，等待玩家点投骰；
    - KP / AI 队友 / NPC / 暗投 → 系统立即掷出并把结果回灌 KP。
    """
    chunks: list[str] = []
    descs: list[str] = []
    raw_notation = (kv.get("notation") or "").strip()
    notation = dice_runtime.normalize_dice_notation(raw_notation)
    if not notation:
        return (
            chunks, descs, False,
            f"骰式无效：{raw_notation!r}。请使用标准骰式（如 1d2、1d3、1d6、2d6+1；数量 1–20，面数 2–1000）。",
        )
    reason = npc_identity.sanitize_player_check_text(
        db, session_id, game_session, module, (kv.get("reason") or "").strip(),
        extra_prose=extra_prose,
    )
    char_ref = (kv.get("char") or "").strip()
    blind = (kv.get("visibility") or "open").strip().lower() == "blind"
    is_kp = char_ref.lower() in ("kp", "守秘人", "系统")
    if is_kp:
        disp_name, shown_name, is_npc, char_id = "KP", "KP", False, None
    else:
        _cdata, disp_name, is_npc, char_id = _resolve_check_actor(
            char_ref, "", player_char, teammates, module,
        )
        shown_name = npc_identity.build_masker(db, session_id, module).with_prose(extra_prose)(disp_name)

    if (
        not is_kp and not is_npc and not blind
        and session_service.is_human_controlled(db, session_id, char_id)
    ):
        if session_service.find_pending_generic_roll(db, session_id, char_id, notation):
            return chunks, descs, True, ""
        check_id = uuid.uuid4().hex
        pending = {
            "id": check_id,
            "kind": "generic_roll",
            "notation": notation,
            "skill": notation,
            "difficulty": "normal",
            "char_ref": char_ref,
            "char_id": char_id,
            "actor_name": shown_name,
            "reason": reason,
            **_condition_plan(kv),
        }
        session_service.add_pending_check(db, session_id, pending)
        prompt_text = dice_runtime._generic_roll_prompt_text(shown_name, notation)
        meta = _public_check_meta(pending)
        ev = session_service.add_event(
            db, session_id, "system", prompt_text, actor_name="系统", metadata=meta,
        )
        chunks.append(_make_chunk(
            "check_request", prompt_text, metadata=meta,
            event_id=ev.id, actor_id=char_id,
        ))
        return chunks, descs, True, ""

    rs = rule_options_service.ruleset(db, game_session)
    roll_res = rs.dice.roll(notation)
    rolls_text = "、".join(str(v) for v in roll_res.rolls)
    expr = f"[{rolls_text}]"
    if roll_res.modifier:
        expr += f" {roll_res.modifier:+d}"
    expr += f" = {roll_res.total}"
    reason_suffix = f"（{reason}）" if reason else ""

    if blind:
        public_content = f"{shown_name} 进行了一次暗投{reason_suffix}（结果仅 KP 可见）"
        dice_meta = {
            "generic_roll": True, "blind": True, "reason": reason, "actor": shown_name,
        }
        desc = f"【暗投·{disp_name}·{notation}{reason_suffix}，仅你（KP）可见】：{expr}"
    else:
        public_content = f"{shown_name}｜掷骰 {notation}{reason_suffix}：{expr}"
        dice_meta = {
            "generic_roll": True,
            "notation": notation,
            "rolls": list(roll_res.rolls),
            "modifier": roll_res.modifier,
            "total": roll_res.total,
            "reason": reason,
            "actor": shown_name,
            "dice": _pool_dice_detail(roll_res),
        }
        desc = f"{disp_name} 掷骰 {notation}{reason_suffix}：{expr}"

    ev = session_service.add_event(
        db, session_id, "dice", public_content, actor_name="系统", metadata=dice_meta,
    )
    chunks.append(_make_chunk("dice", public_content, metadata=dice_meta, event_id=ev.id))
    descs.append(desc)
    return chunks, descs, False, ""


async def _auto_roll_check(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    char_data: dict, disp_name: str, is_npc: bool,
    skill_name: str, difficulty: str, blind: bool, source: str,
    bonus: int, penalty: int, modifier_reason: str = "",
    public_name: str = "",
    gate: bool = True,
    char_id: str | None = None,
) -> tuple[list[str], list[str], bool, bool]:
    """系统自动掷一次检定并落库（不挂 pending）。单人自动路径与群检各成员共用。

    ``char_id``：玩家方掷骰者。门控移动按**他自己**的成败结算——群检的「任一成功」汇总
    只用于物品/线索门控，绝不拿来替每个人决定能不能过去。

    返回 (chunks, 回灌 KP 的结果描述, 是否成功, 是否大失败)。
    暗投不落 dice 明细（会反推成败）。

    ``disp_name`` 是真名，只进**回灌 KP 的描述**——KP 得知道自己在给谁投骰；
    ``public_name`` 是对外称呼，进落库内容与广播，玩家还没认出这东西时不能报真名。
    """
    shown = public_name or disp_name
    chunks: list[str] = []
    descs: list[str] = []
    result = rule_options_service.ruleset(db, game_session).check.resolve_skill_check(
        char_data, skill_name, difficulty, bonus=bonus, penalty=penalty,
    )
    tier_cn = TIER_LABEL.get(result.tier, result.tier)

    if blind:
        kind_word = "暗骰" if is_npc else "暗投"
        dice_content = f"{shown} 进行了一次{kind_word}·{skill_name}（结果仅 KP 可见）"
        dice_meta = {"skill": skill_name, "actor": shown, "blind": True}
        descs.append(
            f"【{kind_word}·{disp_name}·{skill_name}（{difficulty}），结果仅你（KP）可见，"
            f"绝不可直接把成败告诉玩家】：达成 {tier_cn}；{result.description}"
        )
    else:
        dice_content = (
            f"{shown}｜{skill_name} 检定（{difficulty}）：{tier_cn}（{result.description}）"
        )
        dice_meta = {
            "skill": skill_name,
            "skill_value": result.skill_value,
            "roll": result.roll,
            "target": result.target,
            "outcome": result.outcome,
            "tier": result.tier,
            "actor": shown,
            "dice": _check_dice_detail(
                result,
                dice_runtime.modifier_notes(bonus, penalty, modifier_reason) + result.modifiers,
            ),
        }
        descs.append(
            f"{disp_name} {skill_name}（{difficulty}），达成 {tier_cn}"
            + (f"（针对：{source}）" if source else "")
            + f"：{result.description}"
        )

    ev = session_service.add_event(
        db, session_id, "dice", dice_content,
        actor_name="系统", metadata=dice_meta,
    )
    chunks.append(_make_chunk("dice", dice_content, metadata=dice_meta, event_id=ev.id))

    # 世界记忆钩子 d：暗投（玩家/队友对 NPC 的心理学等）若能经 source= 确定性归属到
    # 唯一 NPC，记录其「被看穿/未被看穿」；NPC 自己的暗骰或归属不成立则跳过。
    if blind and not is_npc:
        target = _match_single_npc(module, source)
        if target:
            seen_through = result.outcome in (
                "critical_success", "hard_success", "success",
            )
            verdict = "看穿" if seen_through else "试探，但未被看穿"
            _apply_world_memory(
                db, game_session,
                lambda ws: world_memory.record_npc_interaction(
                    ws, target[0], ev.sequence_num,
                    f"被 {disp_name} 用{skill_name}{verdict}",
                ),
            )
    succeeded = result.outcome not in ("failure", "fumble")
    if char_id and not is_npc:
        chunks += _settle_moves_for(db, session_id, game_session, module, char_id, skill_name, succeeded)
    # 玩家方的自动掷（AI 队友 / 暗投）同样是门控收益的结算点；群检由调用方汇总后统一记录。
    if gate and not is_npc:
        chunks += check_gating.record_auto_check(
            db, session_id, game_session, event_id=ev.id, skill=skill_name,
            succeeded=succeeded, module=module, on_first_clue=illustration_service._maybe_clue_illustration,
        )
    return chunks, descs, succeeded, result.outcome == "fumble"


def _settle_moves_for(
    db: Session, session_id: str, game_session: GameSession, module: Module | None,
    char_id: str, skill: str, succeeded: bool,
) -> list[str]:
    """某个玩家方角色的一次检定落地 → 结算他那份门控移动（其他人照旧待投）。"""
    from app.services import movement

    if not movement.has_pending_moves(game_session):
        return []
    party = session_service.get_party_members(db, session_id)
    host = db.get(Character, game_session.player_character_id) if game_session.player_character_id else None
    if host is not None and host not in party:
        party.insert(0, host)
    return movement.settle_pending_moves(
        db, session_id, game_session, module, party, skill=skill, succeeded=succeeded,
        char_ids={char_id},
    )


async def _exec_scene_change(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    ref: str, player_char: Character, teammates: list[Character] | None,
    movers: list[Character] | None = None,
) -> tuple[list[str], str | None, str]:
    """执行一次场景切换。返回 (chunks, 发生切换的 scene_id 或 None, 未切换的原因说明)。

    ``movers`` 给定：只搬这些人（KP 点名、或本轮移动裁定的那批），其余人留在原处。
    缺省：按本轮原话推定（``movement.default_movers``）——谁宣告了移动谁是带头人，「抛下队友」
    「你们留在这」只走他自己；没人宣告时回落到主角带上默认跟随的 AI 队友（旧语义）。

    确定性连通校验：目标须沿 connections 连通图从出发场景可达（模组没建图时不启用，
    行为与从前一致）——KP/planner 说「玩家到了X」也搬不动不连通的场景，杜绝叙事瞬移。
    """
    from app.services import movement

    sid = _resolve_scene_ref(module, ref)
    # 只接受能对应到真实场景的 id/名字；解析不到就不动，
    # 避免写入脏值后地图回退到「第一个场景」造成「玩家换图了地图却没切」。
    if not sid:
        logger.warning("SCENE_CHANGE 无法解析场景引用：%r（保持当前场景）", ref)
        return [], None, "场景引用无法解析（保持当前场景）。"
    party = [player_char, *(teammates or [])]
    if not movers:
        movers = movement.default_movers(
            db, session_id, game_session, module, sid, party, fallback_leader=player_char,
        )
    old = session_service.get_char_location(game_session, movers[0].id)
    if sid == old:
        return [], None, "已身处该场景，未发生切换。"
    if session_service.find_scene_path(module, old, sid) is None:
        reachable = "、".join(
            _scene_name(module, n) for n in session_service.scene_neighbors(module, old)
        )
        note = (
            f"{_scene_name(module, sid)} 与当前场景不连通，无法直接前往"
            + (f"（由此可直达：{reachable}）" if reachable else "")
            + "。请让玩家分步移动或说明为何到不了，不要叙述其已抵达。"
        )
        logger.warning("SCENE_CHANGE 目标不连通，拒绝切换：%s -> %s", old, sid)
        return [], None, note
    # 只搬与带头人同处的人（各在别处的人另有各自的路）；一笔事务、主角走时写实留守者位置。
    moving = [m for m in movers if session_service.get_char_location(game_session, m.id) == old]
    chunks = movement.move_characters(db, session_id, game_session, module, moving, sid, party)
    return chunks, sid, ""


#: world_state 键：已就「离场前登场事件未演」提醒过 KP 的 (出发地:事件id)。
LEAVE_WARNED_KEY = "flow_leave_warned"


def pending_entrances_at(
    module: Module | None, game_session: GameSession, scene_id: str | None,
) -> list[tuple[dict, list[str]]]:
    """绑在 ``scene_id`` 上、尚未发生的 NPC 登场事件：[(事件, [等它登场的 npc_id…])]。

    只认「登场事件」（让一个仍蛰伏的 NPC 现身）——它们是模组的必经桥段：被一步跳过，
    这个 NPC 就再也不会出场（《闇暗山》小路上的香澄即此）。可选的调查桥段不在此列。
    """
    from app.services import entity_state, scene_kind

    if module is None or not scene_id:
        return []
    dormant = scene_kind.module_dormant_npcs(
        module, entity_state.active_flags(game_session), game_session.world_state,
    )
    out: dict[str, tuple[dict, list[str]]] = {}
    for nid, evs in dormant.items():
        for ev in evs:
            eid = str(ev.get("id") or "")
            # expr 正常是 dict/None；旧库或手写数据可能是字符串，这里别让它把整条路径炸掉
            when = ev.get("when")
            expr = when.get("expr") if isinstance(when, dict) else None
            at = str(ev.get("at") or (expr.get("at") if isinstance(expr, dict) else "") or "")
            if not eid or at != scene_id:
                continue
            out.setdefault(eid, (ev, []))[1].append(nid)
    return list(out.values())


#: world_state 键：玩家用大地图/旅行离开时跳过的登场桥段（供 KP 上下文提醒补演）。
MISSED_ENTRANCES_KEY = "flow_leave_missed"


def missed_entrance_records(
    module: Module | None, game_session: GameSession, origin: str | None, target: str | None,
) -> list[dict]:
    """大地图/旅行离开时仍未演出的登场桥段，记下来供 KP 上下文提醒。

    与离场软闸不同：玩家主动点「前往」是确定性位置同步，不该驳回——但桥段不能因此
    无声消失，所以记一条「遗漏」，让 KP 知道还能补演。
    """
    if not origin or not target or origin == target:
        return []
    records: list[dict] = []
    for ev, nids in pending_entrances_at(module, game_session, origin):
        records.append({
            "from": origin,
            "event_id": str(ev.get("id") or ""),
            "title": str(ev.get("title") or ev.get("id") or ""),
            "npcs": sorted(str(n) for n in nids),
        })
    return records


def _unresolved_entrance_refusal(
    db: Session, game_session: GameSession, module: Module | None,
    origin: str | None, target: str | None,
) -> str:
    """离场兜底（软闸）：出发地还有没演的登场事件时，**第一次**切换先退回给 KP 说明；
    KP 判断它确实不成立而再次切换，同一 (出发地, 事件) 就放行，不会卡死。"""
    if not origin or origin == target:
        return ""
    pending = pending_entrances_at(module, game_session, origin)
    if not pending:
        return ""
    warned = [str(x) for x in (game_session.world_state or {}).get(LEAVE_WARNED_KEY) or []]
    fresh = [(ev, nids) for ev, nids in pending if f"{origin}:{ev.get('id')}" not in warned]
    if not fresh:
        return ""
    from app.services import world_state

    world_state.set_key(
        db, game_session, LEAVE_WARNED_KEY,
        warned + [f"{origin}:{ev.get('id')}" for ev, _ in fresh],
    )
    names = {
        str(n.get("id")): n.get("name") or n.get("id")
        for n in (module.npcs or []) if isinstance(n, dict) and n.get("id")
    }
    lines = []
    for ev, nids in fresh:
        when = str((ev.get("when") or {}).get("text") or "").strip() or "见事件描述"
        who = "、".join(names.get(n, n) for n in nids)
        lines.append(
            f"「{ev.get('title') or ev.get('id')}」（条件：{when}；{who} 要靠它登场）"
            f"→ [BEAT: {ev.get('id')}]"
        )
    return (
        "未切换场景：离开这里之前，模组规定在此发生的登场桥段还没演——"
        + "；".join(lines)
        + "。这是必经桥段，跳过它这些 NPC 就再也不会出场。请顺着玩家此刻的行动把它引出来"
        "（玩家正要离开、走向别处，也正是桥段发生的好时机），在本轮演出并发对应的 BEAT；"
        "若你判断玩家的行动确实让它不可能成立，再调用一次 scene_change 即可放行。"
    )


async def exec_tool_scene_change(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    ref: str, raw_movers: str, player_char: Character, teammates: list[Character] | None,
    *, scope_ids: set[str] | None = None, evidence: str = "",
) -> tuple[list[str], str | None, str]:
    """KP 的 scene_change（原生工具 / 文本指令适配层 / 分头协调器共用）。

    返回 ``(chunks, 切换到的 scene_id 或 None, 说明)``：切换成功时说明是给 KP 的抵达说明
    （``movement.arrival_note``），未切换时是拒绝或失败原因。

    - ``movers`` 写了：必须全部认得出，认不出的名字直接拒绝——绝不静默回退成主角或整队；
    - ``movers`` 没写：按本轮原话推定移动者（独行、「我们一起」、默认跟随都在这里判）；
    - 分头协调器给 ``scope_ids``：只能动本组的人；本组没人宣告移动、也不含主角时拒绝；
    - 本轮移动裁定（待检定、受阻、商量、去向不明…）按人把关：漏写字段绕不过门控。
    """
    from app.services import movement

    party = [player_char, *(teammates or [])]
    if scope_ids is not None:
        party = [c for c in party if c.id in scope_ids]
    target = _resolve_scene_ref(module, ref) if module else None
    if not target:
        return [], None, "场景引用无法解析（保持当前场景）。"
    if str(raw_movers or "").strip():
        movers, unknown = movement.resolve_tool_movers(raw_movers, party)
        if unknown or not movers:
            names = "、".join(unknown) or str(raw_movers)
            return [], None, (
                f"movers 里有认不出的角色：{names}，未切换场景。请用队伍名册里的角色名重试，"
                "或省略 movers 让系统按玩家原话判断谁在移动。"
            )
    else:
        fallback = player_char if any(c.id == player_char.id for c in party) else None
        movers = movement.default_movers(
            db, session_id, game_session, module, target, party, fallback_leader=fallback,
        )
        if not movers:
            return [], None, "本组没有人宣告要移动，未切换场景。"
    refusal, settled = movement.tool_guard(game_session, target, movers, evidence=evidence)
    if refusal:
        return [], None, refusal
    if (evidence or "").strip():
        logger.info("scene_change 携带移动证据放行：session=%s 证据=%s", session_id, evidence.strip()[:80])
    origin = session_service.get_char_location(game_session, movers[0].id)
    leave_note = _unresolved_entrance_refusal(db, game_session, module, origin, target)
    if leave_note:
        return [], None, leave_note
    chunks, sid, note = await _exec_scene_change(
        db, session_id, game_session, module, ref, player_char, teammates, movers=movers,
    )
    if sid:
        everyone = [player_char, *(teammates or [])]
        moved = [c for c in everyone if session_service.get_char_location(game_session, c.id) == sid
                 and c in movers]
        return chunks, sid, movement.arrival_note(module, game_session, everyone, moved, sid, origin)
    if settled is not None and note.startswith("已身处"):
        return [], None, "本轮移动已由系统落位，无需再切换。"
    return chunks, None, note


def travel_suggest_event(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    ref: str, reason: str = "",
) -> tuple[list[str], str]:
    """建议前往某地：**不搬人**，只落一张「要不要去」的卡片，玩家点了才进他自己的暂存动作。

    返回 (chunks, 给 KP 的结果说明)。校验不过就只回说明、不落卡——宁可不问，也不要
    给玩家挂一个点了会 400 的按钮。

    与 _exec_scene_change 的分工：那个是「玩家已经动了，把人搬过去」，这个是「玩家还没
    表态，问一句」。所以这里**刻意不做任何状态变更**，连 visited_scenes 都不碰。

    去重按「本局至今」而非「本回合」：同一个地方反复弹卡是最烦人的形态，而玩家真想去时
    大地图一直都在。玩家自己去过之后卡片自然失去意义（目标即当前场景，下面第一道就挡掉）。
    """
    sid = turn_context._resolve_scene_ref(module, ref)
    if not sid:
        logger.warning("TRAVEL_SUGGEST 无法解析场景引用（跳过）：%r", ref)
        return [], f"场景引用无法解析：{ref!r}，未给出建议。"
    here = game_session.current_scene_id
    if sid == here:
        return [], "玩家已身处该场景，无需建议前往。"
    if session_service.find_scene_path(
        module, here, sid, via_allowed=session_service.passable_scene_ids(game_session),
    ) is None:
        blocker = session_service.travel_blocker(module, game_session, here, sid)
        if blocker:
            bid, why = blocker
            return [], (
                f"去{_scene_name(module, sid)}得先经过{_scene_name(module, bid)}（{why}）"
                "——未给出建议。要引导他们过去，请改成建议先去中间那一处。"
            )
        return [], (
            f"{_scene_name(module, sid)} 与当前位置不连通，未给出建议。"
            "别让玩家看到一个走不通的去处。"
        )
    if world_memory.travel_suggested(game_session.world_state or {}, sid):
        return [], f"本局已经建议过前往 {_scene_name(module, sid)}，不再重复问。"

    name = _scene_name(module, sid)
    why = (reason or "").strip()
    meta = {
        "kind": "travel_suggest",
        "scene_id": sid,
        "scene_name": name,
        "reason": why,
    }
    content = f"要前往【{name}】吗？" + (f"（{why}）" if why else "")
    ev = session_service.add_event(
        db, session_id, "system", content, actor_name="系统", metadata=meta,
    )
    _apply_world_memory(
        db, game_session,
        lambda ws, _sid=sid: world_memory.record_travel_suggestion(ws, _sid),
    )
    chunks = [_make_chunk("system", content, metadata=meta, event_id=ev.id)]
    return chunks, (
        f"已给玩家挂出「前往 {name}」的建议卡（去不去由他们自己点，你不要替他们决定，"
        "也不要在叙述里追问）。"
    )


def set_path_block(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    ref: str, reason: str, blocked: bool,
) -> tuple[list[str], str]:
    """标记/解除某场景「此刻过不去」。返回 (chunks, 给 KP 的结果说明)。

    只改状态、不搬人、不出卡片：这是给寻路看的一条事实，玩家在叙事里已经知道路被堵了。
    """
    sid = turn_context._resolve_scene_ref(module, ref)
    if not sid:
        logger.warning("BLOCK_PATH 无法解析场景引用（跳过）：%r", ref)
        return [], f"场景引用无法解析：{ref!r}。"
    name = _scene_name(module, sid)
    why = (reason or "").strip()
    _apply_world_memory(
        db, game_session,
        lambda ws, _sid=sid, _why=why: (
            world_memory.record_block(ws, _sid, _why) if blocked
            else world_memory.record_unblock(ws, _sid)
        ),
    )
    if blocked:
        return [], (
            f"已记下{name}此刻过不去（{why or '未说明原因'}）：玩家的『前往』会绕开它，"
            "但仍可以直接去那儿。威胁解除后记得 unblock_path。"
        )
    return [], f"已恢复{name}的通行。"


def _exec_flag(
    db: Session, session_id: str, game_session: GameSession, flag: str, value: bool,
) -> list[str]:
    """置/清剧情标志，并刷新内存里的 world_state 使后续处理立即可见。

    **不向全桌播报标志名。** 标志是模组作者写给 KP 的剧情结构（``butler_exposed``、
    ``cult_revealed``），念给玩家听就是把真相的骨架报了出去；剧情推进本身由叙事交代。
    KP 那一侧的回执由调用方自己写（AI 的工具结果 / 真人 KP 的动作回执）。

    如果当前场景的视觉状态因此发生变化，立即落一张状态配图卡；没有视觉影响的
    flag 不会产生额外图片。
    """
    session_service.set_flag(db, session_id, flag, value)
    return _after_flags_changed(db, session_id, game_session)


def _after_flags_changed(db: Session, session_id: str, game_session: GameSession) -> list[str]:
    """标志提交之后的联动：刷新内存态，场景视觉状态若因此变化则落一张状态配图卡。"""
    db.refresh(game_session)
    module = db.get(Module, game_session.module_id)
    if module is None:
        return []
    return list(_maybe_scene_illustration(db, session_id, module, game_session.current_scene_id))


def exec_set_mood(
    db: Session, session_id: str, game_session: GameSession, raw_mood: str,
) -> tuple[list[str], str]:
    """KP 改当前场景的配乐氛围。返回 (chunks, 给 KP 的结果说明)。

    覆盖绑定在**房主锚点场景**（current_scene_id）上：分头行动时 KP 的叙述本来就以它为主线，
    别处的人继续听各自场景的默认。不落聊天事件——玩家听得到，不需要再看一行「氛围切换」。
    广播 map_update 而不是新造一种事件：前端收到它会重取地点列表，mood 就在里面。
    """
    from app.services import bgm

    mood_raw = (raw_mood or "").strip().lower()
    sid = game_session.current_scene_id
    if not sid:
        return [], "当前没有所在场景，未改变配乐。"
    if mood_raw in ("auto", "default", "自动", "默认"):
        mood = None
    else:
        mood = bgm.normalize_mood(mood_raw)
        if mood is None or mood not in bgm.KP_MOODS:
            return [], (
                f"无效的氛围：{raw_mood!r}。可选 " + "/".join(bgm.KP_MOODS)
                + "，或 auto 回到场景默认；战斗与追逐由系统自动切换。"
            )
    _apply_world_memory(
        db, game_session, lambda ws: bgm.apply_override(ws, sid, mood),
    )
    chunks = [_make_chunk("map_update", metadata={"reason": "bgm"})]
    if mood is None:
        return chunks, "ok：配乐已回到场景默认。"
    return chunks, f"ok：配乐氛围已切换为 {bgm.MOODS[mood]}。"


async def _exec_handout(
    db: Session, session_id: str, game_session: GameSession, module: Module,
    hid: str, player_char: Character, teammates: list[Character] | None,
) -> tuple[list[str], str]:
    """发放一份手书（幂等：同 id 只发一次；未知 id 静默跳过）。返回 (chunks, 结果说明)。"""
    handout = next(
        (
            h for h in (getattr(module, "handouts", None) or [])
            if isinstance(h, dict) and str(h.get("id") or "").strip() == hid
        ),
        None,
    )
    if handout is None:
        logger.warning("HANDOUT 指令引用了未知手书 id（跳过）：%r", hid)
        return [], f"未知手书 id：{hid}（只发可发放清单里列出的 id）。"
    db.refresh(game_session)
    if world_memory.handout_issued(game_session.world_state or {}, hid):
        return [], f"手书 {hid} 已发放过（每份只发一次），不再重复。"
    title = str(handout.get("title") or "").strip()
    meta = {
        "kind": "handout",
        "handout_id": hid,
        "title": title,
        "handout_kind": str(handout.get("kind") or "").strip(),
    }
    ev = session_service.add_event(
        db, session_id, "system", str(handout.get("content") or ""),
        actor_name="系统", metadata=meta,
    )
    chunks = [_make_chunk("system", ev.content, metadata=meta, event_id=ev.id)]
    # 世界记忆：记入 handouts_issued（幂等真源）+ 线索台账（status=known，kind=handout），
    # 已发放的手书经台账自然进入后续 KP 上下文、并从「可发放清单」里消失。
    present = [player_char.id] + [t.id for t in (teammates or [])]
    _apply_world_memory(
        db, game_session,
        lambda ws, _hid=hid, _title=title, _seq=ev.sequence_num: (
            world_memory.record_handout_issue(ws, _hid, _title, present, _seq)
        ),
    )
    # 手书配图（可选增强）：激活配置具备生图能力（OpenAI Images 或 ComfyUI）才起后台任务；
    # 卡片即时发出（文字先读），图片生成完经 event_patch 增量补挂，失败静默保持纯文字。
    try:
        if game_session.kp_mode == "human":
            human_kp_service.queue_image_suggestion(
                db, game_session,
                key=f"handout:{module.id}:{hid}",
                title=title or "手书配图",
                prompt=(
                    f"标题：{title}\n类型：{str(handout.get('kind') or '')}\n"
                    f"正文：\n{str(handout.get('content') or '')[:600]}"
                ),
                image_kind="handout",
                image_item_id=hid,
                image_field="image",
                source_event_id=str(ev.id),
            )
            return chunks, f"手书 {hid} 已发放（配图已进入真人 KP 审核队列）。"
        if get_image_llm().supports_image_gen():
            asyncio.create_task(call_budget.detached(_illustrate_handout(
                session_id, ev.id, title,
                str(handout.get("kind") or ""), ev.content or "",
            )))
    except Exception:  # noqa: BLE001 — 配图判定失败不影响发放
        logger.exception("手书配图任务启动失败（忽略）")
    return chunks, f"手书 {hid} 已发放（正文已由系统以卡片呈现给玩家，续写时不要复述正文）。"


def _find_scene_event(module: Module, scene_ids: list[str], ref: str) -> tuple[str, int, str] | None:
    """按 trigger 原文在给定场景里找机制点，返回 (scene_id, index, trigger)。

    KP 引用的是上下文清单里印着的那行原文，所以先精确相等，再退回包含匹配（它偶尔会
    只抄前半句或补个「时」字）。**刻意不按编号引用**：分组叙事里每组看的是自己场景的
    清单，而指令是对合并文本统一处理的，编号在那里必然指错场景。
    """
    ref = (ref or "").strip()
    if not ref:
        return None
    loose: tuple[str, int, str] | None = None
    for scene in module.scenes or []:
        sid = str(scene.get("id") or "")
        if sid not in scene_ids:
            continue
        for index, event in enumerate(scene.get("events") or []):
            if not isinstance(event, dict):
                continue
            trigger = str(event.get("trigger") or "").strip()
            if not trigger:
                continue
            if trigger == ref:
                return sid, index, trigger
            if loose is None and (ref in trigger or trigger in ref):
                loose = (sid, index, trigger)
    return loose


def _exec_mark_seen(
    db: Session,
    session_id: str,
    game_session: GameSession,
    module: Module,
    kv: dict,
    player_char: Character,
    teammates: list[Character] | None,
) -> str:
    """KP 主动声明「这条线索/这个桥段我已经给过玩家了」→ 记进世界记忆。返回结果说明。

    这是台账的第三条写入路径，补的是前两条各自的盲区：规划器要从叙事回推 clue_id
    （它整局一次都没填过），文本兜底只认字面（KP 把「被拖拽」写成「那只手猛地一拽」
    就抓不住）。而 KP 自己最清楚它刚给出了什么——上下文里就印着线索 id 与机制点原文，
    照着标一下即可，不必回推、不怕改写。

    未知 id / 对不上的机制点静默跳过（照 HANDOUT 范式，只记日志并在 note 里说明），
    绝不因为一次误标就中断叙事。
    """
    db.refresh(game_session)
    notes: list[str] = []
    seq = session_service.get_next_sequence_num(db, session_id) - 1
    party = [player_char, *(teammates or [])]
    anchor = session_service.get_char_location(game_session, player_char.id)
    present = [c.id for c in party if session_service.get_char_location(game_session, c.id) == anchor]
    scene_ids = [
        s for s in dict.fromkeys(
            [session_service.get_char_location(game_session, c.id) for c in party]
            + [str(game_session.current_scene_id or "")]
        ) if s
    ]

    cid = str(kv.get("clue") or "").strip()
    if cid:
        clue = next(
            (c for c in (module.clues or [])
             if isinstance(c, dict) and str(c.get("id") or "").strip() == cid),
            None,
        )
        if clue is None:
            logger.warning("MARK_SEEN 引用了未知线索 id（跳过）：%r", cid)
            notes.append(f"未知线索 id：{cid}（只标线索台账里列出的 id）。")
        else:
            # 默认 direct：KP 说「给过了」就是给过了。它只想标「提了一嘴」时自己写 level=hint。
            level = str(kv.get("level") or "direct").strip().lower()
            _apply_world_memory(
                db, game_session,
                lambda ws, _c=cid, _l=level: world_memory.record_clue_reveal(
                    ws, [_c], _l, present, seq, note="KP 标记已给出",
                ),
            )
            notes.append(f"线索 {cid} 已记入台账（后续不要再安排它的发现桥段）。")

    ref = str(kv.get("event") or "").strip()
    if ref:
        found = _find_scene_event(module, scene_ids, ref)
        if found is None:
            logger.warning("MARK_SEEN 引用了对不上的场景机制点（跳过）：%r", ref)
            notes.append(f"对不上的机制点：{ref}（照「本场景机制点进度」里的原文写）。")
        else:
            sid, index, trigger = found
            led = db.get(SessionLedger, game_session.id)
            if led is None:
                led = SessionLedger(session_id=game_session.id)
                db.add(led)
            led.scene_events_seen = world_memory.record_scene_event_seen(
                led.scene_events_seen, sid, index, seq, note=trigger,
            )
            db.commit()
            notes.append(f"机制点「{trigger}」已记为发生过（后续不要重演）。")

    if not notes:
        return "参数缺失：clue 与 event 至少填一个。"
    return "".join(notes)
