"""消息朗读端点。

- ``POST /api/sessions/{sid}/events/{eid}/tts``：合成（或命中缓存）后返回音频 URL；
  没配朗读时回 ``{"mode": "browser"}``，前端改用浏览器自带朗读——这是正常分支，不是错误。
- ``POST /api/sessions/{sid}/tts/live``：KP 生成过程中按段朗读（只认本次生成已广播的字）；
- ``GET /api/tts/{name}``：取音频（合成中则边收边转）。文件名是内容哈希、不可猜，与配图同样免鉴权
  （``<audio src>`` 带不了 X-Player-Token 头）。
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai.tts import SpeechError
from app.api.deps import is_keeper_view, player_token, require_session_viewer
from app.database import get_db
from app.services import tts_service
from app.services.rate_limit import exempt_local, limiter

router = APIRouter(tags=["tts"])

_MEDIA_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg"}


@router.post("/api/sessions/{session_id}/events/{event_id}/tts")
@limiter.limit("30/minute", exempt_when=exempt_local)
async def speak_event(
    request: Request,
    response: Response,  # noqa: ARG001 — 返回 dict 时 slowapi 往它上面写 X-RateLimit-* 头
    session_id: str,
    event_id: str,
    db: Session = Depends(get_db),
    token: str | None = Depends(player_token),
):
    require_session_viewer(db, session_id, token)
    keeper = is_keeper_view(request, db, session_id, token)
    try:
        name = await tts_service.synthesize_event(db, session_id, event_id, keeper_view=keeper)
    except tts_service.NotConfigured:
        return {"mode": "browser"}
    except tts_service.NotSpeakable as e:
        raise HTTPException(404, str(e)) from e
    except SpeechError as e:
        # 502：上游朗读服务的问题。前端拿 detail 提示一句，然后退回浏览器朗读
        raise HTTPException(502, str(e)) from e
    return {"mode": "server", "url": f"/api/tts/{name}"}


class LiveSegment(BaseModel):
    text: str


@router.post("/api/sessions/{session_id}/tts/live")
@limiter.limit("60/minute", exempt_when=exempt_local)
async def speak_live_segment(
    request: Request,  # noqa: ARG001 — slowapi 要求端点显式声明才能取到请求
    response: Response,  # noqa: ARG001 — 返回 dict 时 slowapi 往它上面写 X-RateLimit-* 头
    session_id: str,
    body: LiveSegment,
    db: Session = Depends(get_db),
    token: str | None = Depends(player_token),
):
    """KP 生成过程中按段朗读：前端把流式旁白切成句 / 段逐段请求，后端核对这段字确实是
    本局这次生成已广播出去的内容。返回形状与按消息朗读一致。"""
    require_session_viewer(db, session_id, token)
    try:
        name = await tts_service.synthesize_live(session_id, body.text)
    except tts_service.NotConfigured:
        return {"mode": "browser"}
    except tts_service.NotSpeakable as e:
        raise HTTPException(404, str(e)) from e
    except SpeechError as e:
        raise HTTPException(502, str(e)) from e
    return {"mode": "server", "url": f"/api/tts/{name}"}


@router.get("/api/tts/{name}")
async def get_audio(name: str, full: bool = False):
    """已缓存的给文件（支持 Range，可拖动）；还在合成的边收边转。

    ``full=1``：等合成完再给整个文件——给那些播不了「长度未知的流式 WAV」的内核兜底
    （前端在流式播放出错时用它重试一次）。
    """
    if not tts_service.AUDIO_NAME_RE.fullmatch(name):
        raise HTTPException(404, "音频不存在")
    media_type = _MEDIA_TYPES[name.rsplit(".", 1)[1]]
    path = tts_service.TTS_CACHE_DIR / name
    job = tts_service.get_job(name)
    if job is not None and not path.is_file():
        if not full:
            return StreamingResponse(
                job.follow(), media_type=media_type, headers={"Cache-Control": "no-store"},
            )
        await job.wait()
    if not path.is_file():
        raise HTTPException(404, "音频不存在")
    return FileResponse(
        path, media_type=media_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
