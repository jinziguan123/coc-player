import { beforeEach, describe, expect, it, vi } from 'vitest'

const enqueued: string[] = []
let auto = true
vi.mock('./speech', () => ({
  enqueueLiveSpeech: (_sid: string, text: string) => { enqueued.push(text) },
  isAutoSpeak: () => auto,
  toSpeakable: (t: string) => t.replace(/\*\*/g, ''),
}))

import { alreadyReadLive, onLiveSpeechChunk, resetLiveSpeech, takeSegments } from './liveSpeech'

const narr = (content: string) => onLiveSpeechChunk('s1', { type: 'narration', content })

beforeEach(() => {
  enqueued.length = 0
  auto = true
  resetLiveSpeech()
})

describe('takeSegments', () => {
  it('段落结束立即成段', () => {
    expect(takeSegments('第一段。\n第二段还没写完', false)).toEqual({ segments: ['第一段。'], rest: '第二段还没写完' })
  })

  it('每轮第一句写完就开读，之后攒够字数才在句末切', () => {
    const r = takeSegments('风从坡上下来，把草叶往下推。那道缝被压得更平', true)
    expect(r.segments).toEqual(['风从坡上下来，把草叶往下推。'])
    expect(takeSegments('短句。又一句。', false).segments).toEqual([])
  })

  it('指令标签没收完时不切', () => {
    expect(takeSegments('门开了。\n[DICE_CHECK:侦', false).rest).toBe('[DICE_CHECK:侦')
  })
})

describe('onLiveSpeechChunk', () => {
  it('流式旁白按句 / 段排队，done 时读完剩余', () => {
    narr('殿前的石阶**踩上去**有点松，')
    expect(enqueued).toEqual([])
    narr('缝里长出的小树晃了一下。台阶顶上')
    expect(enqueued).toEqual(['殿前的石阶踩上去有点松，缝里长出的小树晃了一下。'])
    narr('的门合着')
    onLiveSpeechChunk('s1', { type: 'done' })
    expect(enqueued).toEqual(['殿前的石阶踩上去有点松，缝里长出的小树晃了一下。', '台阶顶上的门合着'])
  })

  it('NPC 台词插进来时先读完手里的旁白，再读台词；玩家发言不读', () => {
    narr('他抬起头')
    onLiveSpeechChunk('s1', { type: 'npc_dialogue', content: '快走', actor_name: '管家' })
    onLiveSpeechChunk('s1', { type: 'dialogue', content: '好', actor_name: '沃什', actor_id: 'c1' })
    expect(enqueued).toEqual(['他抬起头', '管家：快走'])
  })

  it('关着自动朗读时什么都不读', () => {
    auto = false
    narr('第一段。\n')
    onLiveSpeechChunk('s1', { type: 'done' })
    expect(enqueued).toEqual([])
  })

  it('落库后的正式消息识别为已读过，即使中间删了一行', () => {
    narr('殿前的石阶踩上去有点松，缝里长出的小树被拐杖带得晃了一下。\n')
    narr('（多余的一行）\n')
    narr('台阶顶上的那两扇门合着，木面被雨水泡得发白，铁皮包边的地方全鼓起来。\n')
    onLiveSpeechChunk('s1', { type: 'done' })
    expect(alreadyReadLive(
      '殿前的石阶踩上去有点松，缝里长出的小树被拐杖带得晃了一下。\n\n台阶顶上的那两扇门合着，木面被雨水泡得发白，铁皮包边的地方全鼓起来。',
    )).toBe(true)
    expect(alreadyReadLive('完全不同的另一段旁白，讲的是另一件事情。')).toBe(false)
  })
})
