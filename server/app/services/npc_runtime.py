"""NPC 的统一出口：所有有名 NPC 的开口/行动都从这里走。

此前 NPC 有四条路径：npc_act、KP 的 say()、CombatAgent、BackstageAgent。它们各自
拼上下文、各自更新记忆，导致同一个 NPC 在不同场景下人格与知识边界不一致。本模块先把
**对话/行动出口**收成一个 NpcRuntime：只使用 NPC 自己的人设、私有记忆、可见事件与公开
场景，不接收 KP 的 TurnPlan/truth/线索台账。战斗战术与幕后推演仍是独立模式，但共享同一份
world_memory 中的 NPC 互动史。
"""
from __future__ import annotations

import asyncio
import logging
import re

from sqlalchemy.orm import Session

from app.ai.agents.npc_agent import NPCAgent
from app.ai.context import build_npc_context
from app.models.character import Character
from app.models.module import Module
from app.models.session import GameSession
from app.services import agent_runtime, agent_trace, illustration_service, intent_ledger, npc_identity, npc_state, object_registry, session_service, turn_context, world_intent, world_memory
from app.services.event_protocol import make_chunk as _make_chunk

_attach_npc_portrait = illustration_service._attach_npc_portrait
_apply_world_memory = turn_context._apply_world_memory


#: 单个 NPC 回应的墙钟上限。超时视为本回合没有回应，不阻塞 KP/工具循环。
NPC_RESPONSE_TIMEOUT_SECONDS = 30.0

# 独占一行的括号 / 星号舞台指示（如「（把手电光稍微偏开，眼睛缓了一下才看向他）」「*压低声音*」）。
_STAGE_DIR_LINE_RE = re.compile(
    r"(?m)^[ \t　]*(?:[（(][^）)\n]{1,80}[）)]|\*[^*\n]{1,60}\*)[ \t　]*(?:\n|$)"
)
# 行首紧贴台词的括号舞台指示（如「（压低声音）别往两边看。」）。
_LEADING_STAGE_DIR_RE = re.compile(
    r"^[ \t　]*(?:[（(][^）)\n]{1,60}[）)]|\*[^*\n]{1,40}\*)[ \t　]*"
)
_QUOTE_PAIRS = (("“", "”"), ('"', '"'), ("「", "」"), ("『", "』"))


def _clean_npc_dialogue(raw: str, speaker_name: str = "") -> str:
    """确定性清洗 NPC 台词：剥掉模型偷塞的括号舞台动作、名字前缀与多余外层引号。

    fail-open：如果清洗后把整句话掏空（例如 NPC 真的只回了一句括号内容），保留原文本。
    """
    orig = (raw or "").strip()
    if not orig:
        return ""
    text = _STAGE_DIR_LINE_RE.sub("", orig).strip()
    # 行首紧贴台词的括号/星号动作指示：循环剥（防连续两段括号）
    while True:
        nxt = _LEADING_STAGE_DIR_RE.sub("", text, count=1).strip()
        if not nxt or nxt == text:
            break
        text = nxt
    # 偶发带名字前缀（如「香澄澪：别走那边」）
    if speaker_name:
        prefix_re = re.compile(rf"^{re.escape(speaker_name)}\s*[:：]\s*")
        stripped = prefix_re.sub("", text, count=1).strip()
        if stripped:
            text = stripped
    # 剥成对的外层引号（气泡本身即引号）
    for left, right in _QUOTE_PAIRS:
        if len(text) >= 2 and text.startswith(left) and text.endswith(right):
            inner = text[1:-1].strip()
            if inner and right not in inner[:-1]:
                text = inner
                break
    # 压缩多余连续空行
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or orig


logger = logging.getLogger(__name__)


class NpcResponseTimeout(RuntimeError):
    """NPC 代理超时；调用方可以继续叙事，而不是无限等这一句。"""


class NpcRuntime:
    """一个会话内的 NPC 行动运行时；只暴露「让这个 NPC 按自己的视角回应」这一件事。"""

    def __init__(
        self, db: Session, session_id: str, game_session: GameSession,
        module: Module, llm, player_char: Character,
    ) -> None:
        self.db = db
        self.session_id = session_id
        self.game_session = game_session
        self.module = module
        self.llm = llm
        self.player_char = player_char

    async def generate(self, npc_id: str, trigger: str) -> tuple[str, str]:
        """只生成 NPC 台词与对外署名，不落库、不广播。

        旧 SAY 文本路径的守卫用它把 KP 代写的台词换掉，再交给原持久化流程按原偏移落库；
        这样不会出现「NPC 事件先落、KP 旁白后落」的顺序错位。
        """
        events = session_service.get_session_events(self.db, self.session_id)
        messages = build_npc_context(
            npc_id, self.game_session, self.module, events, trigger_context=trigger,
        )
        bundle = agent_runtime.ContextBundle.from_messages(
            messages, budget_tokens=8000, visibility=(npc_id,),
        ).fit()
        state = npc_state.NpcState.load(self.module, self.game_session, npc_id)
        trace = agent_trace.start(
            self.session_id, "npc", stage=f"NPC 代演 · {state.name}",
            db=self.db, npc_id=npc_id,
        )
        try:
            raw_line = await asyncio.wait_for(
                NPCAgent(self.llm, npc_id).respond(bundle.for_model()),
                timeout=NPC_RESPONSE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            agent_trace.finish(trace, outcome="timeout")
            raise NpcResponseTimeout("NPC 回应超时") from exc
        except Exception:
            agent_trace.finish(trace, outcome="error")
            raise
        line = _clean_npc_dialogue(raw_line, speaker_name=state.name)
        # 玩家还没认出这东西时，气泡不能替他报出真名；这句台词本身也要参与判据，
        # 因为他可能在这一句里自报家门。
        shown_name = npc_identity.build_masker(
            self.db, self.session_id, self.module,
        )(state.name, extra_prose=line)
        agent_trace.finish(trace)
        return shown_name, line

    async def reply(
        self, npc_id: str, trigger: str, *, target: str = "", verb: str = "",
    ) -> tuple[list[str], str]:
        """让 NPC 基于自己的可见上下文回应；台词落库、广播、写互动史。

        target/verb 给定时，把 NPC 的物理动作也记进对象账本；纯对话留空，不污染状态。
        """
        ws_before = dict(self.game_session.world_state or {})
        canonical = ""
        precondition_ok = True
        if target and verb:
            canonical = object_registry.resolve(self.module, self.game_session, target)
            if not intent_ledger.allows(ws_before, canonical, verb):
                logger.info(
                    "NPC 意图前置不满足：npc=%s target=%s verb=%s，仅生成台词、不落对象状态",
                    npc_id, canonical, verb,
                )
                precondition_ok = False
                canonical, verb = "", ""
        shown_name, line = await self.generate(npc_id, trigger)
        event = session_service.add_event(
            self.db, self.session_id, "dialogue", line,
            actor_id=npc_id, actor_name=shown_name,
            visibility=[npc_id, self.player_char.id],
        )
        _attach_npc_portrait(self.db, self.session_id, self.module, event)
        portrait = (event.metadata_ or {}).get("portrait")
        chunks = [_make_chunk(
            "dialogue", line, actor_name=shown_name,
            event_id=event.id, actor_id=npc_id,
            metadata={"portrait": portrait} if portrait else None,
        )]
        _apply_world_memory(
            self.db, self.game_session,
            lambda ws: world_memory.record_npc_interaction(
                ws, npc_id, event.sequence_num, f"受场景触发而行动/开口：{trigger}",
            ),
        )
        if canonical and verb:
            _apply_world_memory(
                self.db, self.game_session,
                lambda ws: intent_ledger.record(
                    ws, canonical, npc_id, verb, event.sequence_num,
                ),
            )
        world_intent.record(
            self.db, self.session_id,
            world_intent.from_npc(
                actor_id=npc_id, actor_name=shown_name,
                target=canonical,
                verb=verb,
                content=line, observes_seq=event.sequence_num,
                world_state=ws_before, precondition_ok=precondition_ok,
            ),
        )
        return chunks, line


class NpcDialogueGuard:
    """旧文本路径的 NPC 守卫：把有名 NPC 的 SAY 改写成 NpcRuntime 生成。

    只负责辨认与生成；落库仍由原路径按原偏移完成，避免事件顺序错位。
    """

    def __init__(self, runtime: NpcRuntime) -> None:
        self.runtime = runtime
        self._ids: dict[str, str] = {}
        for npc in (runtime.module.npcs or []):
            for key in ("id", "name"):
                value = str(npc.get(key) or "").strip()
                if value:
                    self._ids[value] = str(npc.get("id") or value)
        for card in world_memory.promoted_npc_cards(runtime.game_session.world_state or {}):
            for key in ("id", "name"):
                value = str(card.get(key) or "").strip()
                if value:
                    self._ids[value] = str(card.get("id") or value)

    def named_id(self, speaker: str) -> str | None:
        return self._ids.get((speaker or "").strip())

    async def rewrite(self, speaker: str, trigger: str) -> tuple[str, str] | None:
        npc_id = self.named_id(speaker)
        if not npc_id:
            return None
        return await self.runtime.generate(npc_id, trigger)
