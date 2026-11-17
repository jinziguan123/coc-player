"""消息朗读：把一条事件的正文合成为语音，按内容寻址落盘缓存。

**为什么按事件 id 请求、而不是让前端直接传文字。** 合成花的是房主的额度；若接口收任意
文字，客人就能把房主的密钥当成通用 TTS 代理用。按事件取正文，朗读范围就收敛在
「本局里他本来就能看到的消息」，KP 专属内容也在这里一并挡掉。

**为什么边合成边播。** 上游是流式返回的：一段 380 字旁白整段合成要 14 秒，首包只要 1 秒。
POST 先把上游连上、等到第一个音频块（这一步就能暴露鉴权失败、内容审核这类错误，
好让前端立刻退回浏览器朗读），随即返回 URL；GET 从这个进行中的合成任务里边收边转。
合成完写进缓存，之后同一个 URL 直接给文件。

**为什么按内容哈希缓存。** 同桌每个人点同一条旁白，只该花一次钱；事件被编辑/重生成后
正文变了，哈希跟着变，自然重新合成，不需要失效逻辑。缓存文件名是 sha256 的十六进制，
不可猜测，所以音频本身可以像配图一样免鉴权 GET（``<audio src>`` 带不了自定义头）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import AsyncIterator

from sqlalchemy.orm import Session

from app.ai import profile_store
from app.ai.tts import (
    MAX_BILLED_CHARS,
    SpeechError,
    SpeechSynthesizer,
    billed_chars,
    finalize_wav,
    plain_text,
    speech_synthesizer_from_profile,
)
from app.config import settings
from app.models.event_log import EventLog
from app.services.event_store import is_kp_only_event

logger = logging.getLogger(__name__)

TTS_CACHE_DIR = settings.db_path.parent / "tts_cache"

#: 能朗读的事件类型：旁白与角色发言。骰子 / 系统 / OOC 读出来只是噪音。
SPEAKABLE_TYPES = ("narration", "dialogue", "action")

AUDIO_NAME_RE = re.compile(r"^[a-f0-9]{64}\.(wav|mp3)$")


class NotConfigured(Exception):
    """没有激活的朗读配置——前端据此改用浏览器朗读。"""


class NotSpeakable(Exception):
    """事件不存在、不可见或不是可朗读的类型。"""


def _cache_key(identity: str, text: str) -> str:
    return hashlib.sha256(f"{identity}\n{text}".encode()).hexdigest()


def speakable_text(db: Session, session_id: str, event_id: str, *, keeper_view: bool) -> str:
    ev = db.get(EventLog, event_id)
    if ev is None or ev.session_id != session_id:
        raise NotSpeakable("消息不存在")
    if ev.event_type not in SPEAKABLE_TYPES:
        raise NotSpeakable("这类消息不朗读")
    if is_kp_only_event(ev) and not keeper_view:
        raise NotSpeakable("消息不存在")
    text = plain_text(ev.content or "")
    if not text:
        raise NotSpeakable("这条消息没有可朗读的文字")
    if ev.event_type == "dialogue" and ev.actor_name:
        # 发言单读一句话分不清是谁说的；带上名字，和桌上 KP 转述的习惯一致
        text = f"{ev.actor_name}：{text}"
    return text


class SynthesisJob:
    """一次进行中的合成：上游的音频块攒在内存里，任意多个 GET 都能从头回放、再跟着收新块。"""

    def __init__(self, name: str):
        self.name = name
        self.chunks: list[bytes] = []
        self.done = False
        self.failed = False
        self._changed = asyncio.Condition()

    async def _notify(self):
        async with self._changed:
            self._changed.notify_all()

    async def follow(self) -> AsyncIterator[bytes]:
        i = 0
        while True:
            while i < len(self.chunks):
                yield self.chunks[i]
                i += 1
            if self.done:
                return
            async with self._changed:
                if i >= len(self.chunks) and not self.done:
                    await self._changed.wait()

    async def wait(self) -> None:
        async with self._changed:
            await self._changed.wait_for(lambda: self.done)


#: 进行中的合成，键为音频文件名。合成完、文件落盘后移除。
_jobs: dict[str, SynthesisJob] = {}
#: 后台泵任务的强引用，免得被 GC 回收
_tasks: set[asyncio.Task] = set()


def get_job(name: str) -> SynthesisJob | None:
    return _jobs.get(name)


async def _pump(job: SynthesisJob, first: bytes, rest: AsyncIterator[bytes], ext: str) -> None:
    job.chunks.append(first)
    await job._notify()
    try:
        async for chunk in rest:
            job.chunks.append(chunk)
            await job._notify()
        data = b"".join(job.chunks)
        if ext == "wav":
            data = finalize_wav(data)
        TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = TTS_CACHE_DIR / f"{job.name}.part"
        tmp.write_bytes(data)
        tmp.replace(TTS_CACHE_DIR / job.name)   # 原子落盘：读到的永远是完整文件
    except Exception:
        # 中途断了：已经在听的人听到截断处为止；不落缓存，下次点重新合成
        job.failed = True
        logger.warning("朗读合成中途失败（不缓存）: %s", job.name, exc_info=True)
    finally:
        job.done = True
        await job._notify()
        _jobs.pop(job.name, None)


async def _start_job(synth: SpeechSynthesizer, text: str, name: str) -> None:
    """连上游并等到首个音频块——错误在这里抛出（SpeechError），成功则后台继续收。"""
    stream = synth.stream(text).__aiter__()
    try:
        first = await stream.__anext__()
    except StopAsyncIteration as e:
        raise SpeechError("朗读服务没有返回音频") from e
    job = SynthesisJob(name)
    _jobs[name] = job
    task = asyncio.create_task(_pump(job, first, stream, synth.ext))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# 同一段文字被几个人同时点、首块还没到：只连一次上游，其余等同一个结果
_starting: dict[str, asyncio.Future] = {}


async def synthesize_event(
    db: Session, session_id: str, event_id: str, *, keeper_view: bool,
) -> str:
    """确保这条消息的音频「已缓存或正在合成」，返回音频文件名（``{sha256}.{ext}``）。

    抛 NotConfigured / NotSpeakable / SpeechError。
    """
    profile = profile_store.load_active_speech_profile()
    if profile is None:
        raise NotConfigured()
    text = speakable_text(db, session_id, event_id, keeper_view=keeper_view)
    if billed_chars(text) > MAX_BILLED_CHARS:
        raise SpeechError("这条消息太长，超出单次朗读上限")

    synth = speech_synthesizer_from_profile(profile)
    name = f"{_cache_key(synth.cache_identity(), text)}.{synth.ext}"
    if (TTS_CACHE_DIR / name).is_file() or name in _jobs:
        return name
    pending = _starting.get(name)
    if pending is not None:
        await asyncio.shield(pending)
        return name

    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _starting[name] = fut
    try:
        await _start_job(synth, text, name)
        fut.set_result(None)
        return name
    except BaseException as e:
        fut.set_exception(e)
        fut.exception()   # 已取走异常，没人等时不报 "never retrieved"
        raise
    finally:
        _starting.pop(name, None)
