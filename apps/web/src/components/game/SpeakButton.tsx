/**
 * 消息行右上角的朗读按钮：点一下读，再点停；读的时候按钮常显（见 index.css 的
 * `.msg-actions:has([data-speech-active])`），方便随时停。不可朗读的消息渲染为空。
 */
import { GiHourglass, GiSpeaker, GiSpeakerOff } from 'react-icons/gi'

import { speakableText, toggleSpeech, useSpeechState } from '@/features/game-session/speech'
import type { ChatMessage } from '@/stores/sessionStore'

export function SpeakButton({ sessionId, msg }: { sessionId: string; msg: ChatMessage }) {
  const { loadingId, playingId } = useSpeechState()
  const text = speakableText(msg)
  if (text === null || !msg.id) return null
  const eventId = msg.id
  const loading = loadingId === eventId
  const playing = playingId === eventId
  const label = loading ? '正在准备朗读，点击取消' : playing ? '停止朗读' : '朗读这条消息'
  return (
    <button
      type="button"
      onClick={() => void toggleSpeech(sessionId, eventId, text)}
      title={label}
      aria-label={label}
      aria-pressed={playing}
      data-speech-active={loading || playing ? '' : undefined}
      className="p-1 rounded hover:opacity-80"
      style={{
        background: 'var(--color-bg-tertiary)',
        border: '1px solid var(--color-border)',
        color: playing ? 'var(--color-text-accent)' : 'var(--color-text-secondary)',
      }}
    >
      {loading
        ? <GiHourglass size={12} className="animate-pulse" />
        : playing ? <GiSpeakerOff size={12} /> : <GiSpeaker size={12} />}
    </button>
  )
}
