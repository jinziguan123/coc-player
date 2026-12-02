"""事后叙事润色器：落库前去掉 AI 口癖、删减跨回合环境复读并理顺单人局人称/主语。

事前纠偏（context.py 的「文风纠偏」）靠模型自觉，小模型经常管不住手。这一层不靠自觉：
流式播完之后、落库之前，用确定性规则挑出问题句段（AI 口癖、重复前文的环境描写、单人局
人称错乱/撞代词），交给编辑器定点精修、其余句子尽量原样保留。前端收到 done 会用落库版本
替换流式文本（GameSessionPage 的 resyncHistory），玩家最终看到的是更清爽易读的版本。

判据与 turn_validator 共用同一套口癖正则（比喻、否定对比、破折号补充、含混指代、口癖目录），
不另写一份。

fail-open：未检出任何问题不调用；调用失败、改完未见改善、长度失真、引入新口癖或标签残留
→ 保留原文。
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable

from app.ai import call_budget
from app.application.narration_marks import remap_marks_after_rewrite

from app.ai.turn_validator import (
    _ANTITHESIS_RE, _SIMILE_RE, _VAGUE_RE, TIC_CATALOG,
)
from app.services import agent_trace

logger = logging.getLogger(__name__)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？])|\n")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_DASH = "——"
# 只用目录里按次数判的那些（议论文腔）；引号、顿号按密度判，单句上没意义。
_CATALOG_COUNT_TICS = tuple(t for t in TIC_CATALOG if not t.by_density)

#: 仅去口癖时的长度区间；涉及删环境复读时允许缩得更短（删掉大段凑字数的重复景物），但至少留 10 字防截断。
_LEN_RATIO = (0.6, 1.25)
_LEN_RATIO_TRIM = (0.15, 1.25)
_TRIM_MIN_CHARS = 10

#: 跨回合环境复读的中文 2-gram 阈值：单句对任一前文句重合 ≥ 0.36，或对最近几轮并集重合 ≥ 0.52。
_REP_MIN_CJK = 12
_REP_SINGLE_RATIO = 0.36
_REP_UNION_RATIO = 0.52
_REP_STRONG_SINGLE = 0.42
_REP_STRONG_UNION = 0.60

# 单人局切第三人称 / 与同性别 NPC 撞代词的确定性特征：
# 仅在 solo_player_name 非空（确认单人局）时启用，绝不误伤多人局或合法的「你看着青年，他抬起手」。
_SOLO_THIRD_PERSON_RE = re.compile(
    r"[他她](?:自己|这才觉|这才意识|刚觉得|觉得|感到|试着|点开|退回|直起身|蹲下|屏住|快了|慢了)"
)
_COLLIDING_PRONOUN_RE = re.compile(
    r"他[^。！？\n]{1,35}(?:看着|盯着|对着|朝|问|越过|落在|跟在|迎着)他"
    r"|照他说的[^。！？\n]{0,40}他"
    r"|她[^。！？\n]{1,35}(?:看着|盯着|对着|朝|问|越过|落在|跟在|迎着)她"
    r"|照她说的[^。！？\n]{0,40}她"
)

EDITOR_SYSTEM_PROMPT = (
    "你是一位跑团叙事文字编辑。下面是一段 KP 旁白，另附系统标出的问题清单"
    "（可能包含 AI 口癖、重复前文的环境描写，或单人局人称与主语混乱）。\n"
    "编辑要求：\n"
    "1. 去 AI 口癖与八股腔：改掉标出的揣测性套话（如像、像是、仿佛、如同、宛如引出的替玩家猜心理或猜意图）、"
    "否定对比（不是A而是B）、破折号后追加的解释、含混指代（某种、有什么东西）和议论文腔；"
    "破折号后的内容编进句子或另起一句；否定对比直接写是什么；「某种」「什么东西」换成具体名物，换不出就删。\n"
    "2. 保持画面清晰好懂：绝不要为了删词而把清楚的画面改成让人摸不着头脑的零件谜语；"
    "若删掉揣测后意思变糊，用平实直白的话把整体轮廓、声音、形状、方位和变化写实。\n"
    "3. 删掉环境复读：若清单标出了「重复前文的环境描写」，只要没有新变化，直接删掉或精简为半句过渡，"
    "绝不换词再抄一遍；保留真正的新变化、新线索与人物动作。\n"
    "4. 理顺人称与主语：若清单标出了单人局人称或主语问题，把指代玩家的「他/她」或玩家姓名统一改为「你」，"
    "NPC 保留姓名或第三人称，让每句话一眼看得出主语是谁。\n"
    "5. 最小改动、守住事实：没标出问题的句子逐字保留；绝不加新剧情、新线索或替玩家新增动作，"
    "不改专名，不解释，不加引号或括号备注。"
    "只输出改好的正文本身：不要输出任何标题、标签、说明，也不要把清单抄回来。"
)

# 我们在用户消息里用这些标签分隔正文与清单；模型有时把第一个标签当正文开头一起吐回来
# （实测 2026-09-06：落库旁白以「【旁白全文】」开头）。清洗时剥掉，校验时若还残留就拒绝。
_INPUT_LABELS = (
    "【旁白全文】",
    "【带口癖的句子】",
    "【重复前文的环境句】",
    "【人称与主语问题】",
    "【最近旁白参考】",
)
_LEADING_LABEL_RE = re.compile(r"^(?:【[^】]{1,12}】|(?:改写后|改好的全文|修改后|正文)\s*[:：])\s*")


def tic_score(text: str) -> int:
    """一段文本里口癖标记的总数，用来判断改写是否真的减少了口癖。"""
    body = text or ""
    n = len(_SIMILE_RE.findall(body)) + len(_ANTITHESIS_RE.findall(body))
    n += len(_VAGUE_RE.findall(body)) + body.count(_DASH)
    n += sum(len(t.pattern.findall(body)) for t in _CATALOG_COUNT_TICS)
    return n


def flagged_sentences(text: str) -> list[str]:
    """挑出带口癖的句子（按句号/问叹号/换行切分）。"""
    out: list[str] = []
    for s in _SENTENCE_SPLIT_RE.split(text or ""):
        s = s.strip()
        if s and tic_score(s):
            out.append(s)
    return out


def _cjk_bigrams(text: str) -> tuple[set[str], int]:
    chars = "".join(_CJK_RE.findall(text or ""))
    if len(chars) < 2:
        return set(), len(chars)
    return {chars[i:i + 2] for i in range(len(chars) - 1)}, len(chars)


def repeated_sentences(
    text: str, recent_narrations: list[str] | None,
) -> list[str]:
    """挑出明显在复读最近几轮已知环境描写的句子（中文 2-gram 重合检测）。"""
    if not text or not recent_narrations:
        return []
    prev_bgs: list[set[str]] = []
    for prev in recent_narrations[-3:]:
        for ps in _SENTENCE_SPLIT_RE.split(prev or ""):
            bg, n = _cjk_bigrams(ps)
            if n >= 6 and bg:
                prev_bgs.append(bg)
    if not prev_bgs:
        return []
    all_prev = set().union(*prev_bgs)
    candidates: list[tuple[str, float, float]] = []
    for s in _SENTENCE_SPLIT_RE.split(text):
        s = s.strip()
        bg, n = _cjk_bigrams(s)
        if n < _REP_MIN_CJK or not bg:
            continue
        max_single = max(len(bg & pb) / len(bg) for pb in prev_bgs)
        union_ratio = len(bg & all_prev) / len(bg)
        if max_single >= _REP_SINGLE_RATIO or union_ratio >= _REP_UNION_RATIO:
            candidates.append((s, max_single, union_ratio))
    if not candidates:
        return []
    # 单句轻度呼应不误触发：至少 2 句重复，或单句达到强重复阈值才算环境复读。
    if len(candidates) >= 2 or any(
        ms >= _REP_STRONG_SINGLE or ur >= _REP_STRONG_UNION
        for _s, ms, ur in candidates
    ):
        return [s for s, _ms, _ur in candidates]
    return []


def detect_pronoun_issues(text: str, solo_player_name: str = "") -> list[str]:
    """单人局人称/主语问题检测：切第三人称称呼玩家，或与同性别 NPC 撞代词。"""
    name = (solo_player_name or "").strip()
    body = (text or "").strip()
    if not name or not body:
        return []
    issues: list[str] = []
    short = name.split("·")[0].strip()
    if name in body or (len(short) >= 2 and short in body):
        issues.append(
            f"单人局旁白出现了玩家角色姓名「{name}」，请统一用「你」指代玩家，不要切第三人称。"
        )
    if "你" not in body:
        m = _SOLO_THIRD_PERSON_RE.search(body)
        if m:
            issues.append(
                f"单人局旁白未用「你」，疑似用「{m.group(0)}」把玩家写成了第三人称；"
                "指代玩家处请统一改为「你」（NPC 保留姓名或他/她）。"
            )
    m_col = _COLLIDING_PRONOUN_RE.search(body)
    if m_col:
        issues.append(
            f"句中同性别代词相撞（「{m_col.group(0)[:24]}」），读者分不清指谁；"
            "请把指代玩家处改为「你」，NPC 用姓名或明确主语区分。"
        )
    return issues


def _clean_output(raw: str) -> str:
    text = (raw or "").strip()
    # 去掉可能包上来的代码栏
    text = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", text).strip()
    # 模型把清单也抄回来了：从任一清单标签起整段砍掉
    cuts = [
        idx for label in _INPUT_LABELS[1:]
        if (idx := text.find(label)) >= 0
    ]
    if cuts:
        text = text[:min(cuts)].rstrip()
    # 开头的标签/「改写后：」一类前缀（可能叠着来，循环剥）
    while True:
        stripped = _LEADING_LABEL_RE.sub("", text, count=1).strip()
        if stripped == text:
            break
        text = stripped
    return text


def _acceptable(
    old: str,
    new: str,
    *,
    has_repetition: bool = False,
    has_pronoun_issue: bool = False,
    recent_narrations: list[str] | None = None,
) -> bool:
    if not new:
        return False
    lo, hi = _LEN_RATIO_TRIM if has_repetition else _LEN_RATIO
    ratio = len(new) / max(1, len(old))
    if not (lo <= ratio <= hi):
        return False
    if has_repetition and len(new) < _TRIM_MIN_CHARS and len(old) >= _TRIM_MIN_CHARS:
        return False
    old_t, new_t = tic_score(old), tic_score(new)
    if not has_repetition and not has_pronoun_issue:
        # 纯去口癖模式：口癖必须实打实减少
        if new_t >= old_t:
            return False
    else:
        # 复合润色模式：不得引入新口癖，且文本确有实质改动
        if new_t > old_t or new.strip() == old.strip():
            return False
        if has_repetition and old_t == 0 and not has_pronoun_issue:
            old_reps = len(repeated_sentences(old, recent_narrations))
            new_reps = len(repeated_sentences(new, recent_narrations))
            if new_reps >= old_reps and len(new) >= len(old) * 0.92:
                return False
    # 输入里的分隔标签绝不能出现在正文里
    if any(label in new for label in _INPUT_LABELS):
        return False
    # 原文没有方括号标记，改写也不该凭空多出来（模型有时会把指令格式或我们的标签学进去）
    for bracket in ("[", "【"):
        if bracket not in old and bracket in new:
            return False
    return True


async def _polish_once(
    llm,
    narration: str,
    flagged: list[str],
    *,
    repeated: list[str] | None = None,
    pronoun_issues: list[str] | None = None,
    recent_narrations: list[str] | None = None,
) -> str | None:
    """调一次编辑器；改写没通过确定性校验就返回 None，由调用方决定是否回退。"""
    sections = [f"【旁白全文】\n{narration}"]
    if flagged:
        sections.append("【带口癖的句子】\n" + "\n".join(f"- {s}" for s in flagged))
    if repeated:
        sections.append("【重复前文的环境句】\n" + "\n".join(f"- {s}" for s in repeated))
        if recent_narrations:
            refs = "\n".join(f"- {(r or '').strip()[:160]}" for r in recent_narrations[-2:] if (r or "").strip())
            if refs:
                sections.append(f"【最近旁白参考】\n{refs}")
    if pronoun_issues:
        sections.append("【人称与主语问题】\n" + "\n".join(f"- {s}" for s in pronoun_issues))
    messages = [
        {"role": "system", "content": EDITOR_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]
    try:
        raw = await llm.complete(messages, temperature=0)
    except Exception:
        logger.exception("叙事润色编辑器调用失败")
        return None
    new = _clean_output(raw)
    if not _acceptable(
        narration, new,
        has_repetition=bool(repeated),
        has_pronoun_issue=bool(pronoun_issues),
        recent_narrations=recent_narrations,
    ):
        logger.info(
            "叙事润色改写未通过校验（口癖 %d → %d，长度比 %.2f）",
            tic_score(narration), tic_score(new), len(new) / max(1, len(narration)),
        )
        return None
    return new


async def polish_narration(
    llm,
    narration: str,
    *,
    on_start: Callable[[], None] | None = None,
    recent_narrations: list[str] | None = None,
    solo_player_name: str = "",
) -> str | None:
    """返回润色后的旁白（去口癖 + 删环境复读 + 理顺单人局人称）；无需改或改不好时返回 None。

    **模型选择**：默认先用快模型（``check_llm_pair``）；调用失败、或改写没通过
    ``_acceptable``（长度失真、口癖没减少、标签残留等）才回退叙事模型重跑一次。
    没单独配快模型或 ``CHECKS_USE_FAST_MODEL=false`` 时只跑一次叙事模型，不会发两遍。
    """
    flagged = flagged_sentences(narration)
    repeated = repeated_sentences(narration, recent_narrations)
    pronoun_issues = detect_pronoun_issues(narration, solo_player_name)
    if not flagged and not repeated and not pronoun_issues:
        return None
    if on_start is not None:
        on_start()

    with agent_trace.span("style", "去口癖改写"):
        from app.ai.llm_factory import check_llm_pair

        first_llm, fallback_llm = check_llm_pair(llm)
        kwargs = {
            "repeated": repeated,
            "pronoun_issues": pronoun_issues,
            "recent_narrations": recent_narrations,
        }
        if fallback_llm is None:
            t0 = time.monotonic()
            new = await _polish_once(first_llm, narration, flagged, **kwargs)
            logger.info(
                "耗时|去口癖 %.1fs（%s）",
                time.monotonic() - t0, "已改写" if new is not None else "未通过，保留原文",
            )
            return new

        t0 = time.monotonic()
        new = await _polish_once(first_llm, narration, flagged, **kwargs)
        first_s = time.monotonic() - t0
        if new is not None:
            logger.info("耗时|去口癖 快模型 %.1fs（已改写）", first_s)
            return new

        logger.info("耗时|去口癖 快模型 %.1fs 未通过校验，回退叙事模型重跑", first_s)
        t1 = time.monotonic()
        new = await _polish_once(fallback_llm, narration, flagged, **kwargs)
        logger.info(
            "耗时|去口癖 叙事模型回退 %.1fs（%s）",
            time.monotonic() - t1, "已改写" if new is not None else "仍未通过，保留原文",
        )
        return new


async def polish_result(
    llm,
    result: list,
    event_order: list | None = None,
    *,
    on_start: Callable[[], None] | None = None,
    recent_narrations: list[str] | None = None,
    solo_player_name: str = "",
) -> bool:
    """就地替换 result[0]（落库/展示用的旁白）并重映射交错偏移；返回是否改了。

    ``llm`` 可以是 Provider，也可以是包着它的 agent（KPAgent.llm）。任何异常都吞掉：
    这一层只负责文风与可读性，绝不能让一轮叙事因为它落不了库。
    """
    if not call_budget.allow_optional():
        return False
    try:
        provider = llm if hasattr(llm, "complete") else getattr(llm, "llm", None)
        if provider is None or not result or not (result[0] or "").strip():
            return False
        new = await polish_narration(
            provider, result[0], on_start=on_start,
            recent_narrations=recent_narrations,
            solo_player_name=solo_player_name,
        )
        if new is None:
            return False
        old = result[0]
        result[0] = new
        remap_marks_after_rewrite(result, old, event_order)
        logger.info("叙事润色器已改写落库旁白：口癖 %d → %d，字数 %d → %d",
                    tic_score(old), tic_score(new), len(old), len(new))
        return True
    except Exception:
        logger.exception("叙事润色器异常，保留原文")
        return False
