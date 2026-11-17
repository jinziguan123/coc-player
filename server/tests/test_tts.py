"""消息朗读：配置 CRUD、两种后端的请求形状、按事件朗读的权限与缓存。"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import profile_store, tts
from app.ai.profile_store import SpeechProfile
from app.database import get_db
from app.main import app
from app.models import Base, Character, Module, SessionParticipant
from app.services import net_access, session_service, tts_service

WAV = b"RIFF" + b"\x00" * 40 + b"\x01\x02" * 100


# ── 纯函数 ─────────────────────────────────────────────────────────

def test_plain_text_strips_markdown():
    assert tts.plain_text("**他**说：`快走`，[地图](x.png)\n\n\n# 标题") == "他说：快走，地图\n\n标题"


def test_plain_text_strips_command_tags():
    assert tts.plain_text("[SAY 管家]快走[/SAY]<br>[DICE_CHECK:侦查]门开了") == "快走门开了"


def test_billed_chars_counts_cjk_double():
    assert tts.billed_chars("你好ab") == 6


# ── 后端请求形状 ─────────────────────────────────────────────────────

class _FakeStream:
    def __init__(self, resp: httpx.Response, url: str):
        self.resp = resp
        self.status_code = resp.status_code
        self.headers = resp.headers
        self.request = httpx.Request("POST", url)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return self.resp.content

    def json(self):
        return self.resp.json()

    @property
    def text(self):
        return self.resp.text

    async def aiter_bytes(self):
        data = self.resp.content
        for i in range(0, len(data), 64):   # 切块，模拟流式
            yield data[i:i + 64]


class _FakeClient:
    """替换 httpx.AsyncClient，记下请求、回放预设响应。"""

    calls: list[dict] = []
    response: httpx.Response

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url, headers=None, json=None):
        _FakeClient.calls.append({"url": url, "headers": headers, "json": json})
        return _FakeStream(_FakeClient.response, url)


@pytest.fixture
def fake_http(monkeypatch):
    _FakeClient.calls = []
    _FakeClient.response = httpx.Response(200, headers={"content-type": "audio/wav"}, content=WAV)
    monkeypatch.setattr(tts.httpx, "AsyncClient", _FakeClient)
    return _FakeClient


def test_deepseek_request_shape(fake_http):
    synth = tts.speech_synthesizer_from_profile(
        SpeechProfile(backend="deepseek", api_key="sk", voice="tide",
                      base_url="https://api.deepseek.com/v1"),
    )
    audio = asyncio.run(synth.synthesize("你好"))
    call = fake_http.calls[0]
    assert call["url"] == "https://api.deepseek.com/v1/tools/tts"   # 抄来的 /v1 不叠加
    assert call["json"] == {"text": "你好", "voice_id": "tide", "format": "wav", "filter_markdown": True}
    assert call["headers"]["Authorization"] == "Bearer sk"
    assert audio.ext == "wav"


def test_deepseek_unknown_voice_falls_back_to_default(fake_http):
    synth = tts.DeepSeekSynthesizer("sk", voice="alloy")
    asyncio.run(synth.synthesize("x"))
    assert fake_http.calls[0]["json"]["voice_id"] == "stella"


def test_deepseek_truncated_audio_is_failure(fake_http):
    fake_http.response = httpx.Response(200, content=b"RIFF")
    with pytest.raises(tts.SpeechError):
        asyncio.run(tts.DeepSeekSynthesizer("sk").synthesize("x"))


def test_content_risk_gets_readable_message(fake_http):
    fake_http.response = httpx.Response(400, json={"error": {"message": "Content Exists Risk"}})
    with pytest.raises(tts.SpeechError, match="内容审核"):
        asyncio.run(tts.DeepSeekSynthesizer("sk").synthesize("x"))


def test_openai_compatible_request_shape(fake_http):
    fake_http.response = httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3...")
    synth = tts.speech_synthesizer_from_profile(SpeechProfile(
        backend="openai", model="kokoro", voice="zf_xiaobei",
        base_url="http://127.0.0.1:8880/v1", speed=1.2,
    ))
    audio = asyncio.run(synth.synthesize("你好"))
    call = fake_http.calls[0]
    assert call["url"] == "http://127.0.0.1:8880/v1/audio/speech"
    assert call["json"] == {"model": "kokoro", "input": "你好", "voice": "zf_xiaobei",
                            "response_format": "mp3", "speed": 1.2}
    assert "Authorization" not in call["headers"]   # 本机 TTS 不要密钥时不发空 Bearer
    assert audio.ext == "mp3"


def test_openai_json_body_is_not_audio(fake_http):
    fake_http.response = httpx.Response(200, json={"ok": True})
    with pytest.raises(tts.SpeechError, match="没有返回音频"):
        asyncio.run(tts.OpenAISpeechSynthesizer("tts-1").synthesize("x"))


# ── 配置 CRUD ────────────────────────────────────────────────────────

def test_speech_profile_crud_masks_key_and_keeps_other_sections():
    c = TestClient(app)
    profile_store._save_profiles([profile_store.AIProfile(id="t", name="文本", is_active=True)])
    a = c.post("/api/settings/ai/speech-profiles",
               json={"name": "DS", "api_key": "sk-1234567890abcdef"}).json()
    assert a["is_active"] is True and "****" in a["api_key"]
    b = c.post("/api/settings/ai/speech-profiles", json={"name": "本机", "backend": "openai"}).json()
    assert b["is_active"] is False

    # 掩码回传 = 没改，保留原密钥
    c.put(f"/api/settings/ai/speech-profiles/{a['id']}", json={"api_key": a["api_key"], "voice": "tide"})
    stored = profile_store._load_speech_profiles()[0]
    assert stored.api_key == "sk-1234567890abcdef" and stored.voice == "tide"

    c.post(f"/api/settings/ai/speech-profiles/{b['id']}/activate")
    assert profile_store.load_active_speech_profile().id == b["id"]
    c.post("/api/settings/ai/speech-profiles/deactivate")
    assert profile_store.load_active_speech_profile() is None
    # 文本配置没被朗读配置的写入冲掉
    assert [p.name for p in profile_store._load_profiles()] == ["文本"]


# ── 按事件朗读 ───────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(net_access, "SETTINGS_FILE", tmp_path / "net_settings.json")
    net_access.reset_cache()
    net_access.set_lan_enabled(True)
    monkeypatch.setattr(tts_service, "TTS_CACHE_DIR", tmp_path / "tts_cache")

    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    def override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    db = factory()
    module = Module(title="m", rule_system="coc", description="", world_setting={}, scenes=[])
    host = Character(name="房主", rule_system="coc", is_player=True)
    guest = Character(name="客人", rule_system="coc", is_player=True)
    db.add_all([module, host, guest])
    db.commit()
    s = session_service.create_session(
        db, module.id, [{"character_id": host.id, "role": "human", "is_primary": True}],
        creator_token="host-token",
    )
    db.add(SessionParticipant(session_id=s.id, character_id=guest.id, role="human",
                              seat_order=9, owner_token="guest-token", claimed=True, ready=True))
    db.commit()
    narr = session_service.add_event(db, s.id, "narration", "雨下得**更大**了。", actor_name="KP")
    line = session_service.add_event(db, s.id, "dialogue", "快走", actor_name="管家")
    secret = session_service.add_event(
        db, s.id, "narration", "幕后真相", actor_name="KP",
        visibility=[session_service.KP_ONLY_SENTINEL],
    )
    dice = session_service.add_event(db, s.id, "dice", "1d100=42", actor_name="KP")
    ids = {"s": s.id, "narr": narr.id, "line": line.id, "secret": secret.id, "dice": dice.id}
    db.close()
    yield ids
    app.dependency_overrides.clear()
    net_access.reset_cache()


def _guest() -> TestClient:
    c = TestClient(app, client=("192.168.1.50", 5555))
    c.headers["X-Player-Token"] = "guest-token"
    return c


class _CountingSynth(tts.SpeechSynthesizer):
    texts: list[str] = []
    ext = "wav"
    media_type = "audio/wav"

    def cache_identity(self):
        return "fake"

    async def stream(self, text):
        _CountingSynth.texts.append(text)
        yield WAV[:44]
        yield WAV[44:]


@pytest.fixture
def active_speech(monkeypatch):
    _CountingSynth.texts = []
    profile_store._save_speech_profiles([SpeechProfile(id="p", name="DS", is_active=True)])
    monkeypatch.setattr(tts_service, "speech_synthesizer_from_profile", lambda p: _CountingSynth())
    return _CountingSynth


def test_not_configured_tells_frontend_to_use_browser(env):
    r = _guest().post(f"/api/sessions/{env['s']}/events/{env['narr']}/tts")
    assert r.status_code == 200 and r.json() == {"mode": "browser"}


def test_speak_caches_by_content_and_serves_audio(env, active_speech):
    c = _guest()
    url = f"/api/sessions/{env['s']}/events/{env['narr']}/tts"
    first = c.post(url).json()
    second = c.post(url).json()
    assert first == second and first["mode"] == "server"
    assert active_speech.texts == ["雨下得更大了。"]       # 去了 Markdown，且只合成一次
    audio = c.get(first["url"])
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert audio.content == tts.finalize_wav(WAV)   # 缓存里的 WAV 头长度已改成实际值


def test_dialogue_is_prefixed_with_speaker(env, active_speech):
    _guest().post(f"/api/sessions/{env['s']}/events/{env['line']}/tts")
    assert active_speech.texts == ["管家：快走"]


def test_guest_cannot_speak_kp_only_or_dice(env, active_speech):
    c = _guest()
    assert c.post(f"/api/sessions/{env['s']}/events/{env['secret']}/tts").status_code == 404
    assert c.post(f"/api/sessions/{env['s']}/events/{env['dice']}/tts").status_code == 404
    assert active_speech.texts == []


def test_outsider_cannot_speak(env, active_speech):
    c = TestClient(app, client=("192.168.1.60", 5555))
    c.headers["X-Player-Token"] = "stranger"
    assert c.post(f"/api/sessions/{env['s']}/events/{env['narr']}/tts").status_code == 403


def test_upstream_failure_is_502_with_reason(env, monkeypatch):
    class Boom(_CountingSynth):
        async def stream(self, text):
            raise tts.SpeechError("这段内容没通过朗读服务的内容审核")
            yield b""

    profile_store._save_speech_profiles([SpeechProfile(id="p", name="DS", is_active=True)])
    monkeypatch.setattr(tts_service, "speech_synthesizer_from_profile", lambda p: Boom())
    r = _guest().post(f"/api/sessions/{env['s']}/events/{env['narr']}/tts")
    assert r.status_code == 502 and "内容审核" in r.json()["detail"]


def test_finalize_wav_fills_streaming_placeholders():
    raw = b"RIFF\xff\xff\xff\xffWAVEfmt " + b"\x00" * 20 + b"data\xff\xff\xff\xff" + b"\x01" * 10
    out = tts.finalize_wav(raw)
    assert int.from_bytes(out[4:8], "little") == len(raw) - 8
    assert int.from_bytes(out[40:44], "little") == 10


def test_job_streams_to_late_and_early_listeners(tmp_path, monkeypatch):
    """合成中的音频：先来的、后到的 GET 都能拿到完整字节，合成完落盘、任务移除。"""
    monkeypatch.setattr(tts_service, "TTS_CACHE_DIR", tmp_path)
    gate = asyncio.Event()

    class Slow(_CountingSynth):
        async def stream(self, text):
            yield b"RIFF" + b"\x00" * 40
            await gate.wait()
            yield b"tail"

    async def run():
        await tts_service._start_job(Slow(), "x", "a" * 64 + ".wav")
        job = tts_service.get_job("a" * 64 + ".wav")
        early = asyncio.create_task(_collect(job.follow()))
        await asyncio.sleep(0)
        gate.set()
        await job.wait()
        late = await _collect(job.follow())
        return await early, late

    early, late = asyncio.run(run())
    assert early == late == b"RIFF" + b"\x00" * 40 + b"tail"
    assert (tmp_path / ("a" * 64 + ".wav")).is_file()
    assert tts_service.get_job("a" * 64 + ".wav") is None


async def _collect(it):
    return b"".join([c async for c in it])


def test_audio_name_is_whitelisted():
    assert TestClient(app).get("/api/tts/..%2Fai_settings.json").status_code == 404


# ── 生成中的实时朗读 ─────────────────────────────────────────────────

@pytest.fixture
def live_room(env):
    from app.services.event_protocol import make_chunk
    from app.services.room_hub import room_hub

    sid = env["s"]
    room_hub.begin_generation(sid)
    room_hub.broadcast(sid, make_chunk("narration", "殿前的石阶**踩上去**有点松。"))
    room_hub.broadcast(sid, make_chunk("narration", "台阶顶上的门合着。\n\n"))
    room_hub.broadcast(sid, make_chunk("npc_dialogue", "快走", actor_name="管家"))
    yield sid
    room_hub.end_generation(sid)
    room_hub._last_generation.pop(sid, None)


def test_live_segment_must_come_from_current_generation(env, live_room, active_speech):
    c = _guest()
    url = f"/api/sessions/{live_room}/tts/live"
    ok = c.post(url, json={"text": "殿前的石阶踩上去有点松。台阶顶上的门合着。"})
    assert ok.status_code == 200 and ok.json()["mode"] == "server"
    assert c.post(url, json={"text": "管家：快走"}).status_code == 200
    # 不是这次生成播出去的字：拒绝，房主的额度不能被当通用 TTS 用
    assert c.post(url, json={"text": "随便一段别的话"}).status_code == 404
    assert active_speech.texts == ["殿前的石阶踩上去有点松。台阶顶上的门合着。", "管家：快走"]


def test_live_segment_still_valid_right_after_generation_ends(env, live_room, active_speech):
    """最后一段常在 done 之后才发来：生成刚结束时仍要认。"""
    from app.services.room_hub import room_hub

    room_hub.end_generation(live_room)
    r = _guest().post(f"/api/sessions/{live_room}/tts/live", json={"text": "台阶顶上的门合着。"})
    assert r.status_code == 200


def test_live_segment_requires_room_membership(env, live_room, active_speech):
    c = TestClient(app, client=("192.168.1.60", 5555))
    c.headers["X-Player-Token"] = "stranger"
    r = c.post(f"/api/sessions/{live_room}/tts/live", json={"text": "台阶顶上的门合着。"})
    assert r.status_code == 403
