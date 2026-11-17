/**
 * 自动朗读入队：只读「本轮新到达」的消息（页面的 enterIds：已排除首屏历史、往前翻页与
 * 流式中的临时消息），所以打开存档、翻历史都不会突然念起一大段旧旁白。
 */
import { useEffect, useRef } from 'react'

import type { ChatMessage } from '@/stores/sessionStore'

import { enqueueSpeech, shouldAutoSpeak, speakableText, useAutoSpeak } from './speech'

/** 开着自动朗读时，把本轮新到达的旁白 / NPC 台词按到达顺序排进朗读队列。 */
export function useAutoSpeakNewMessages(
  sessionId: string | undefined,
  messages: ChatMessage[],
  freshIds: Set<string>,
) {
  const on = useAutoSpeak()
  // 已经排过队的 id：enterIds 在下一次提交前会保持不变，同一条不能排两次
  const queued = useRef<Set<string>>(new Set())
  useEffect(() => {
    if (!on || !sessionId || freshIds.size === 0) return
    for (const m of messages) {
      if (!m.id || !freshIds.has(m.id) || queued.current.has(m.id)) continue
      if (!shouldAutoSpeak(m)) continue
      queued.current.add(m.id)
      enqueueSpeech(sessionId, m.id, speakableText(m) ?? '')
    }
  }, [on, sessionId, messages, freshIds])
}
