import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.fn()
vi.mock('@/api/client', () => ({
  api: { post: (...a: unknown[]) => post(...a) },
  getServerUrl: () => 'http://host:8000',
}))
vi.mock('sonner', () => ({ toast: { info: vi.fn(), error: vi.fn() } }))

import {
  enqueueSpeech, isAutoSpeak, setAutoSpeak, shouldAutoSpeak, stopSpeech, toSpeakable, toggleSpeech,
} from './speech'
import type { ChatMessage } from '@/stores/sessionStore'

const speak = vi.fn()
const cancel = vi.fn()

class FakeUtterance {
  text: string
  lang = ''
  voice: unknown = null
  onend: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor(text: string) { this.text = text }
}

beforeEach(() => {
  post.mockReset(); speak.mockReset(); cancel.mockReset()
  vi.stubGlobal('SpeechSynthesisUtterance', FakeUtterance)
  Object.defineProperty(window, 'speechSynthesis', {
    configurable: true,
    value: { speak, cancel, getVoices: () => [{ lang: 'zh-CN', name: 'Tingting' }] },
  })
})

afterEach(() => {
  stopSpeech()
  vi.unstubAllGlobals()
})

describe('toSpeakable', () => {
  it('去掉 Markdown 记号', () => {
    expect(toSpeakable('**他**说：`快走`，[地图](x.png)')).toBe('他说：快走，地图')
  })
})

describe('toggleSpeech', () => {
  it('后端没配朗读时退回浏览器朗读', async () => {
    post.mockResolvedValue({ mode: 'browser' })
    await toggleSpeech('s1', 'e1', '雨下得**更大**了。')
    expect(post).toHaveBeenCalledWith('/sessions/s1/events/e1/tts')
    expect(speak).toHaveBeenCalledTimes(1)
    const u = speak.mock.calls[0][0] as FakeUtterance
    expect(u.text).toBe('雨下得更大了。')
    expect(u.lang).toBe('zh-CN')
  })

  it('服务端合成失败（如内容审核）也退回浏览器朗读', async () => {
    post.mockRejectedValue(new Error('这段内容没通过朗读服务的内容审核'))
    await toggleSpeech('s1', 'e2', '血')
    expect(speak).toHaveBeenCalledTimes(1)
  })

  it('服务端有音频时播放它，不走浏览器朗读', async () => {
    post.mockResolvedValue({ mode: 'server', url: '/api/tts/abc.wav' })
    const play = vi.fn().mockResolvedValue(undefined)
    const created: string[] = []
    vi.stubGlobal('Audio', class {
      src: string
      constructor(src: string) { this.src = src; created.push(src) }
      play = play
      pause() {}
      addEventListener() {}
    })
    await toggleSpeech('s1', 'e3', 'x')
    expect(created).toEqual(['http://host:8000/api/tts/abc.wav'])
    expect(play).toHaveBeenCalled()
    expect(speak).not.toHaveBeenCalled()
  })
})

const flush = () => new Promise((r) => setTimeout(r, 0))

describe('自动朗读队列', () => {
  it('依次读：前一条读完才读下一条', async () => {
    post.mockResolvedValue({ mode: 'browser' })
    enqueueSpeech('s1', 'a', '第一段')
    enqueueSpeech('s1', 'b', '第二段')
    await flush(); await flush()
    expect(speak).toHaveBeenCalledTimes(1)
    const first = speak.mock.calls[0][0] as FakeUtterance
    expect(first.text).toBe('第一段')
    first.onend?.()
    await flush(); await flush()
    expect(speak).toHaveBeenCalledTimes(2)
    expect((speak.mock.calls[1][0] as FakeUtterance).text).toBe('第二段')
  })

  it('手动点一条会清空队列', async () => {
    post.mockResolvedValue({ mode: 'browser' })
    enqueueSpeech('s1', 'a', '第一段')
    enqueueSpeech('s1', 'b', '第二段')
    await flush(); await flush()
    await toggleSpeech('s1', 'c', '手动这条')
    const manual = speak.mock.calls.at(-1)![0] as FakeUtterance
    expect(manual.text).toBe('手动这条')
    manual.onend?.()
    await flush(); await flush()
    expect(speak.mock.calls.map((c) => (c[0] as FakeUtterance).text)).not.toContain('第二段')
  })

  it('只自动读 KP 旁白与 NPC 台词', () => {
    const msg = (m: Partial<ChatMessage>) => ({ id: 'x', type: 'narration', content: '正文', actor_name: 'KP', ...m }) as ChatMessage
    expect(shouldAutoSpeak(msg({}))).toBe(true)
    expect(shouldAutoSpeak(msg({ type: 'dialogue', actor_name: '管家' }))).toBe(true)
    expect(shouldAutoSpeak(msg({ type: 'dialogue', metadata: { is_player: true } }))).toBe(false)
    expect(shouldAutoSpeak(msg({ type: 'action' }))).toBe(false)
    expect(shouldAutoSpeak(msg({ id: 'stream-1' }))).toBe(false)
  })

  it('开关存进本机偏好', () => {
    setAutoSpeak(true)
    expect(isAutoSpeak()).toBe(true)
    expect(localStorage.getItem('trpg_auto_speak')).toBe('1')
    setAutoSpeak(false)
    expect(localStorage.getItem('trpg_auto_speak')).toBe('0')
  })
})
