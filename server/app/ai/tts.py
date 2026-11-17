"""朗读（文本转语音）后端：与文本 / 生图 Provider 完全解耦，由独立的朗读配置装配。

和 ``image_gen`` 同一个形状：``speech_synthesizer_from_profile(profile)`` 造一个合成器，
设置页「测试朗读」与运行时共用这条装配路径，保证测的就是跑的。

兼容策略是「两个协议覆盖所有家」，而不是一家写一个适配：
- ``deepseek``：DeepSeek 自有的 ``POST /v1/tools/tts``（形状与别家都不同）；
- ``openai``：``POST {base}/audio/speech``——事实标准，OpenAI 本家、各类中转、
  Kokoro-FastAPI / openedai-speech 等本机开源 TTS 都实现了它。

失败一律抛 ``SpeechError``（带给人看的原因）：调用方据此回退浏览器朗读，绝不阻塞跑团。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

#: 单次朗读的正文上限（按 DeepSeek 计费口径：中文 2、其他 1）。DeepSeek 硬上限 10000，
#: 留出余量；一段旁白通常几百字，超过的多半是整段长文，交给浏览器朗读更合适。
MAX_BILLED_CHARS = 9000

DEEPSEEK_DEFAULT_BASE = "https://api.deepseek.com"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"

DEEPSEEK_VOICES = ("stella", "tide")


class SpeechError(RuntimeError):
    """合成失败。``message`` 是给人看的原因（设置页测试、前端提示都直接用）。"""


@dataclass
class SpeechAudio:
    data: bytes
    ext: str           # 文件扩展名，决定落盘名与 Content-Type
    media_type: str


def billed_chars(text: str) -> int:
    """按 DeepSeek 口径估算计费字符：CJK 记 2，其他记 1。"""
    return sum(2 if "⺀" <= ch <= "鿿" or "豈" <= ch <= "﫿" else 1 for ch in text)


_MD_PATTERNS = [
    # KP 指令标签（[DICE_CHECK…]、[SAY …][/SAY] 等）：与前端 derive.ts 的 CMD_TAG_RE 同口径
    (re.compile(r"\[(?:DICE_CHECK|NPC_ACT|SCENE_CHANGE|SAY|GROUP|MOVE|MAP_MARK|HANDOUT)[^\]]*\]|\[/SAY\]"), ""),
    (re.compile(r"</?[a-zA-Z][^>]*>"), ""),            # 残留 HTML 标签
    (re.compile(r"```.*?```", re.S), " "),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""),          # 图片
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),      # 链接只留文字
    (re.compile(r"^[ \t]{0,3}#{1,6}\s*", re.M), ""),       # 标题
    (re.compile(r"^[ \t]{0,3}>\s?", re.M), ""),            # 引用
    (re.compile(r"^[ \t]*[-*+][ \t]+", re.M), ""),            # 列表符
    (re.compile(r"(\*\*|__|\*|_|~~|`)"), ""),           # 强调 / 行内代码
]


def plain_text(text: str) -> str:
    """去掉常见 Markdown 记号，免得朗读出「星号星号」。DeepSeek 自带 filter_markdown，
    但 openai 兼容端点普遍没有，统一在这里先洗一遍。"""
    out = text or ""
    for pat, rep in _MD_PATTERNS:
        out = pat.sub(rep, out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _http_error(e: httpx.HTTPStatusError) -> SpeechError:
    resp = e.response
    detail = ""
    try:
        payload = resp.json()
        err = payload.get("error") if isinstance(payload, dict) else None
        detail = str((err.get("message") if isinstance(err, dict) else err) or payload.get("detail") or "")
    except Exception:
        detail = (resp.text or "")[:160]
    code = resp.status_code
    if code == 400 and "risk" in detail.lower():
        return SpeechError("这段内容没通过朗读服务的内容审核")
    if code in (401, 403):
        return SpeechError(f"鉴权失败（HTTP {code}）：检查 API Key")
    if code == 404:
        return SpeechError("朗读端点不存在（HTTP 404）：检查地址与模型名")
    if code == 429:
        return SpeechError("朗读请求过多（HTTP 429），稍后再试")
    return SpeechError(f"HTTP {code}: {detail or '朗读服务出错'}")


class SpeechSynthesizer:
    """朗读后端抽象：子类只描述「发什么请求、回来的是什么格式」，收流与校验在这里统一做。

    ``stream()`` 是主路径——上游边合成边回音频，转给浏览器能把等待从「整段合成完」
    压到「首包到达」（实测 DeepSeek 一段 380 字旁白：整段 14 秒，首包约 1 秒）。
    错误一律在**第一个音频块之前**抛出，调用方先取首块即可确认这次合成能不能成。
    """

    ext = ""
    media_type = ""

    #: 进缓存键：换了后端 / 模型 / 音色 / 语速，同一段文字要重新合成。
    def cache_identity(self) -> str:
        raise NotImplementedError

    def _request(self, text: str) -> tuple[str, dict, dict]:
        """返回 (url, headers, json)；配置不全时抛 SpeechError。"""
        raise NotImplementedError

    def _check_first(self, chunk: bytes, content_type: str) -> None:
        """校验首块确实是音频。"""

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        url, headers, payload = self._request(text)
        first = True
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        raise _http_error(httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}", request=resp.request, response=resp,
                        ))
                    ctype = resp.headers.get("content-type", "")
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if first:
                            self._check_first(chunk, ctype)
                            first = False
                        yield chunk
        except httpx.HTTPError as e:
            raise SpeechError(f"连不上朗读服务：{type(e).__name__}") from e
        if first:
            raise SpeechError("朗读服务没有返回音频")

    async def synthesize(self, text: str) -> SpeechAudio:
        """整段合成（设置页测试用）。"""
        data = b"".join([c async for c in self.stream(text)])
        if self.ext == "wav" and len(data) <= 44:
            # 只有 WAV 头没有采样 = 合成在出音频前就断了
            raise SpeechError("朗读服务返回的音频不完整")
        return SpeechAudio(data=data, ext=self.ext, media_type=self.media_type)


class DeepSeekSynthesizer(SpeechSynthesizer):
    """DeepSeek ``POST /v1/tools/tts``：WAV 流式返回（头里的长度字段是 0xFFFFFFFF 占位）；
    中途失败会截断，按失败处理。"""

    ext = "wav"
    media_type = "audio/wav"

    def __init__(self, api_key: str, voice: str = "", base_url: str = ""):
        self._api_key = api_key or ""
        self._voice = voice if voice in DEEPSEEK_VOICES else DEEPSEEK_VOICES[0]
        base = (base_url or DEEPSEEK_DEFAULT_BASE).rstrip("/")
        # 允许用户照抄文本配置里的 https://api.deepseek.com 或 .../v1
        base = base.removesuffix("/v1")
        self._url = f"{base}/v1/tools/tts"

    def cache_identity(self) -> str:
        return f"deepseek|{self._url}|{self._voice}"

    def _request(self, text: str) -> tuple[str, dict, dict]:
        if not self._api_key:
            raise SpeechError("未填写 API Key")
        payload = {"text": text, "voice_id": self._voice, "format": "wav", "filter_markdown": True}
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        return self._url, headers, payload

    def _check_first(self, chunk: bytes, content_type: str) -> None:
        if not chunk.startswith(b"RIFF"):
            raise SpeechError("朗读服务返回的不是 WAV 音频")


class OpenAISpeechSynthesizer(SpeechSynthesizer):
    """OpenAI 兼容 ``POST {base}/audio/speech``，取 mp3（体积小、浏览器都能边下边播）。"""

    ext = "mp3"
    media_type = "audio/mpeg"

    def __init__(self, model: str, api_key: str = "", voice: str = "", base_url: str = "",
                 speed: float = 1.0):
        self._model = (model or "").strip()
        self._api_key = api_key or ""
        self._voice = (voice or "").strip() or "alloy"
        self._speed = min(4.0, max(0.25, float(speed or 1.0)))
        base = (base_url or OPENAI_DEFAULT_BASE).rstrip("/")
        self._url = f"{base}/audio/speech"

    def cache_identity(self) -> str:
        return f"openai|{self._url}|{self._model}|{self._voice}|{self._speed:.2f}"

    def _request(self, text: str) -> tuple[str, dict, dict]:
        if not self._model:
            raise SpeechError("未填写朗读模型名")
        payload: dict = {
            "model": self._model, "input": text, "voice": self._voice, "response_format": "mp3",
        }
        if abs(self._speed - 1.0) > 1e-6:   # 默认值不下发：有的本机实现不认 speed
            payload["speed"] = self._speed
        headers = {"Content-Type": "application/json"}
        if self._api_key:   # 本机开源 TTS 多半不要密钥
            headers["Authorization"] = f"Bearer {self._api_key}"
        return self._url, headers, payload

    def _check_first(self, chunk: bytes, content_type: str) -> None:
        if content_type.startswith(("application/json", "text/")):
            raise SpeechError("朗读服务没有返回音频（检查地址是否为 /audio/speech 端点）")


def finalize_wav(data: bytes) -> bytes:
    """把流式 WAV 头里的 0xFFFFFFFF 长度占位改成实际值，落盘后的文件时长才显示得对、能拖动。"""
    if len(data) < 44 or data[:4] != b"RIFF" or data[36:40] != b"data":
        return data
    out = bytearray(data)
    out[4:8] = (len(data) - 8).to_bytes(4, "little")
    out[40:44] = (len(data) - 44).to_bytes(4, "little")
    return bytes(out)


def speech_synthesizer_from_profile(profile) -> SpeechSynthesizer:
    if getattr(profile, "backend", "") == "openai":
        return OpenAISpeechSynthesizer(
            getattr(profile, "model", ""),
            getattr(profile, "api_key", ""),
            getattr(profile, "voice", ""),
            getattr(profile, "base_url", ""),
            getattr(profile, "speed", 1.0),
        )
    return DeepSeekSynthesizer(
        getattr(profile, "api_key", ""),
        getattr(profile, "voice", ""),
        getattr(profile, "base_url", ""),
    )
