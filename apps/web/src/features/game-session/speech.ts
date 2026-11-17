/**
 * 消息朗读播放器：全局只读一条，点另一条就换，点正在读的那条就停。
 *
 * 先问后端要音频（房主配了 DeepSeek / OpenAI 兼容朗读时由后端合成并缓存）；
 * 后端回 `{mode: 'browser'}`（没配）或合成失败（内容审核、额度、网络），就退回浏览器自带的
 * Web Speech 朗读——功能不能因为一家服务出问题就整个没了。
 *
 * 自动朗读（每台设备各自的偏好，存 localStorage）：新到的 KP 旁白与 NPC 台词排进队列依次读；
 * 手动点任何一条都会清空队列、改读那一条——手动操作永远优先。
 *
 * 读的时候背景音乐要让路（见 useBgm 订阅的 `speaking`），否则配乐盖过人声。
 * 状态放模块级而不是组件里：消息行会随列表重渲染、甚至卸载，播放不能跟着断。
 */
import { useSyncExternalStore } from 'react'
import { toast } from 'sonner'

import { api, getServerUrl } from '@/api/client'
import type { ChatMessage } from '@/stores/sessionStore'

import { stripCommandTags } from './derive'

export interface SpeechState {
  /** 正在合成（等后端）的消息 id */
  loadingId: string | null
  /** 正在出声的消息 id */
  playingId: string | null
}

let state: SpeechState = { loadingId: null, playingId: null }
const listeners = new Set<() => void>()
let audio: HTMLAudioElement | null = null
// 每次开始/停止 +1：等后端期间玩家又点了别的，晚到的结果作废
let gen = 0
// 待读队列（自动朗读用）。手动点 / 停止都会清空它。
// live：生成过程中切出来的段（还没落库、没有事件 id），走按段朗读接口
interface QueueItem {
  sessionId: string
  eventId: string
  text: string
  live?: boolean
  /** 排队时已经让后端开始合成：轮到它时直接用这次的结果，不再请求一遍 */
  prefetched?: Promise<string | null>
}
let queue: QueueItem[] = []
// 同一种失败原因只提示一次，免得每点一条都弹同样的话
const warned = new Set<string>()

function set(next: Partial<SpeechState>) {
  state = { ...state, ...next }
  listeners.forEach((l) => l())
}

function subscribe(l: () => void) {
  listeners.add(l)
  return () => { listeners.delete(l) }
}

export function useSpeechState(): SpeechState {
  return useSyncExternalStore(subscribe, () => state, () => state)
}

/** 背景音乐据此压低音量。 */
export function useSpeaking(): boolean {
  const s = useSpeechState()
  return s.playingId !== null
}

/**
 * 这条消息能不能朗读；能则返回浏览器兜底用的正文，否则 null。
 * 只读已落库（流式中的临时 stream-* 不行）的旁白 / 台词 / 行动；配图卡、导语卡、
 * 检定卡这类带 kind 的系统性卡片不读。发言带上说话人，与后端口径一致。
 */
export function speakableText(m: ChatMessage): string | null {
  if (!m.id || m.id.startsWith('stream-')) return null
  if (m.type !== 'narration' && m.type !== 'dialogue' && m.type !== 'action') return null
  if (m.metadata?.kind || m.metadata?.check_request) return null
  const body = stripCommandTags(m.content || '')
  if (!body.trim()) return null
  return m.type === 'dialogue' && m.actor_name ? `${m.actor_name}：${body}` : body
}

function browserSupported(): boolean {
  return typeof window !== 'undefined' && 'speechSynthesis' in window
}

// ── 自动朗读偏好 ─────────────────────────────────────────────

const AUTO_KEY = 'trpg_auto_speak'
let autoOn = (() => { try { return localStorage.getItem(AUTO_KEY) === '1' } catch { return false } })()
const autoListeners = new Set<() => void>()

export function isAutoSpeak(): boolean {
  return autoOn
}

export function setAutoSpeak(on: boolean) {
  autoOn = on
  try { localStorage.setItem(AUTO_KEY, on ? '1' : '0') } catch { /* 隐私模式：只在本次会话生效 */ }
  if (!on && queue.length) {
    // 关掉自动朗读：排着队的不读了，正在读的那条读完（或点停止）为止
    queue = []
  }
  autoListeners.forEach((l) => l())
}

export function useAutoSpeak(): boolean {
  return useSyncExternalStore(
    (l) => { autoListeners.add(l); return () => { autoListeners.delete(l) } },
    () => autoOn,
    () => autoOn,
  )
}

/**
 * 自动朗读该不该读这条：KP 旁白与 NPC 台词。玩家自己（以及队友）的发言与行动不读——
 * 那是刚打出来的字，读一遍只是噪音。
 */
export function shouldAutoSpeak(m: ChatMessage): boolean {
  if (m.metadata?.is_player) return false
  if (m.type !== 'narration' && m.type !== 'dialogue') return false
  return speakableText(m) !== null
}

// ── 播放 ─────────────────────────────────────────────────────

export function stopSpeech() {
  gen += 1
  queue = []
  if (audio) {
    audio.pause()
    audio.src = ''
    audio = null
  }
  if (browserSupported()) window.speechSynthesis.cancel()
  set({ loadingId: null, playingId: null })
}

/** 浏览器朗读也要去 Markdown：不然会一本正经地念「星号星号」。 */
export function toSpeakable(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/<[^>]+>/g, '')
    .replace(/^[ \t]{0,3}(#{1,6}|>)[ \t]*/gm, '')
    .replace(/(\*\*|__|\*|_|~~|`)/g, '')
    .trim()
}

/** 这一条读完（或彻底失败）：轮到队列里的下一条。 */
function finish(myGen: number) {
  if (gen !== myGen) return
  audio = null
  set({ loadingId: null, playingId: null })
  const next = queue.shift()
  if (next) void play(next)
}

function speakInBrowser(id: string, text: string, myGen: number) {
  if (!browserSupported()) {
    toast.error('当前浏览器不支持朗读')
    finish(myGen)
    return
  }
  const synth = window.speechSynthesis
  const u = new SpeechSynthesisUtterance(toSpeakable(text))
  u.lang = 'zh-CN'
  const zh = synth.getVoices().find((v) => v.lang.toLowerCase().startsWith('zh'))
  if (zh) u.voice = zh
  u.onend = () => finish(myGen)
  u.onerror = () => finish(myGen)
  synth.cancel()
  set({ loadingId: null, playingId: id })
  synth.speak(u)
}

/** 向后端要这条的音频 URL；没配朗读或失败时返回 null（调用方改用浏览器朗读）。 */
async function fetchAudioUrl(item: QueueItem, quiet = false): Promise<string | null> {
  try {
    const res = item.live
      ? await api.post<{ mode: 'server' | 'browser'; url?: string }>(
        `/sessions/${item.sessionId}/tts/live`, { text: item.text },
      )
      : await api.post<{ mode: 'server' | 'browser'; url?: string }>(
        `/sessions/${item.sessionId}/events/${item.eventId}/tts`,
      )
    return res.mode === 'server' && res.url ? res.url : null
  } catch (e) {
    const reason = e instanceof Error ? e.message : '朗读服务出错'
    if (!quiet && !warned.has(reason)) {
      warned.add(reason)
      toast.info(`${reason}，改用浏览器朗读`)
    }
    return null
  }
}

async function play(item: QueueItem) {
  gen += 1
  const myGen = gen
  const { eventId, text } = item
  set({ loadingId: eventId, playingId: null })
  const url = await (item.prefetched ?? fetchAudioUrl(item))
  if (gen !== myGen) return
  if (!url) {
    speakInBrowser(eventId, text, myGen)
    return
  }
  const abs = /^https?:\/\//i.test(url) ? url : `${getServerUrl()}${url}`
  const a = new Audio(abs)
  audio = a
  // 音频是边合成边传的（长度未知的流式 WAV）。个别内核播不了这种流，就等合成完拿整个文件
  // 重试一次；还不行才退回浏览器朗读。
  let retried = false
  a.addEventListener('ended', () => finish(myGen))
  a.addEventListener('error', () => {
    if (gen !== myGen) return
    if (!retried) {
      retried = true
      set({ loadingId: eventId, playingId: null })
      a.src = `${abs}?full=1`
      a.play().then(() => { if (gen === myGen) set({ loadingId: null, playingId: eventId }) }).catch(() => {})
      return
    }
    audio = null
    speakInBrowser(eventId, text, myGen)
  })
  try {
    await a.play()
    if (gen === myGen) set({ loadingId: null, playingId: eventId })
  } catch (e) {
    // 媒体错误由上面的 error 监听接手（含整文件重试）；这里只处理被拦截
    if (gen !== myGen || (e as { name?: string })?.name !== 'NotAllowedError') return
    // 浏览器不许无交互出声（刚刷新页面就来了一条自动朗读）：这次不读了，别连环弹错
    queue = []
    if (!warned.has('autoplay')) {
      warned.add('autoplay')
      toast.info('浏览器拦下了自动播放：点一下页面任意处，之后的消息就能自动朗读')
    }
    audio = null
    set({ loadingId: null, playingId: null })
  }
}

/**
 * 点了某条消息的朗读按钮：手动优先，清空自动朗读队列。
 * @param fallbackText 浏览器朗读用的正文（发言带上说话人，与后端一致）
 */
export async function toggleSpeech(sessionId: string, eventId: string, fallbackText: string) {
  if (state.playingId === eventId || state.loadingId === eventId) {
    stopSpeech()
    return
  }
  stopSpeech()
  await play({ sessionId, eventId, text: fallbackText })
}

/**
 * 自动朗读：把新到的消息排进队列。空闲就立刻读；正在读就排队，并顺手让后端先开始合成
 * 这一条（合成结果按内容缓存，轮到它时直接就有）。
 */
export function enqueueSpeech(sessionId: string, eventId: string, text: string) {
  enqueue({ sessionId, eventId, text })
}

let liveSeq = 0

/** 生成过程中切出来的一段旁白 / 台词（见 liveSpeech.ts）。 */
export function enqueueLiveSpeech(sessionId: string, text: string) {
  liveSeq += 1
  enqueue({ sessionId, eventId: `live-${liveSeq}`, text, live: true })
}

function enqueue(item: QueueItem) {
  const { eventId } = item
  if (state.loadingId === null && state.playingId === null) {
    void play(item)
    return
  }
  if (queue.some((q) => q.eventId === eventId) || state.playingId === eventId) return
  item.prefetched = fetchAudioUrl(item, true)
  queue.push(item)
}
