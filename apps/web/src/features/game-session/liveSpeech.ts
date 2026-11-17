/**
 * KP 一边生成一边朗读：把流式旁白切成句 / 段，逐段排进朗读队列。
 *
 * 切段规则（延迟与自然度的折中）：
 * - 段落结束（换行）立刻成段——旁白天然按段落停顿，读起来最顺；
 * - 段落太长时，攒够一定字数后在句末（。！？…，含收尾引号）切开，别让人干等一整段；
 * - 每轮的**第一段**门槛最低：第一句话写完就开读，等待只剩一句话的生成时间；
 * - NPC 台词、检定卡等插进来时，先把手里没切完的旁白读掉，保证顺序与屏幕一致；
 * - 生成结束（done）把剩下的全部读掉。
 *
 * 读过的内容记在 `spoken` 里：生成结束后正式落库的旁白 / 台词会作为新消息到达，
 * 自动朗读据 `alreadyReadLive` 跳过它们，不读第二遍。
 */
import { stripCommandTags } from './derive'
import { enqueueLiveSpeech, isAutoSpeak, toSpeakable } from './speech'

interface LiveChunk {
  type: string
  content?: string
  actor_name?: string
  actor_id?: string
}

const FIRST_SEGMENT_MIN = 12
const SEGMENT_MIN = 80
const SPOKEN_KEEP = 20000
const SENTENCE_END = /[。！？!?…]+[”」』）)"']*/g

let buffer = ''
let firstInTurn = true
let spoken = ''

/** 只留字与数字，与后端核对口径一致。 */
export function normalize(text: string): string {
  return text.replace(/[^\p{L}\p{N}]+/gu, '')
}

function emit(sessionId: string, raw: string) {
  const text = toSpeakable(stripCommandTags(raw)).trim()
  const norm = normalize(text)
  if (!norm) return
  spoken = (spoken + norm).slice(-SPOKEN_KEEP)
  firstInTurn = false
  enqueueLiveSpeech(sessionId, text)
}

/** 指令标签还没收完（有 `[` 没有对应的 `]`）时不能在这之后切，否则会把半截标签读出来。 */
function safeLimit(text: string): number {
  const open = text.lastIndexOf('[')
  return open > text.lastIndexOf(']') ? open : text.length
}

/** 从 buffer 里切出所有已完整的段。 */
export function takeSegments(text: string, first: boolean): { segments: string[]; rest: string } {
  const segments: string[] = []
  let rest = text
  for (;;) {
    const limit = safeLimit(rest)
    const nl = rest.slice(0, limit).search(/\n/)
    if (nl >= 0) {
      const seg = rest.slice(0, nl)
      rest = rest.slice(nl + 1)
      if (seg.trim()) { segments.push(seg); first = false }
      continue
    }
    const min = first ? FIRST_SEGMENT_MIN : SEGMENT_MIN
    if (limit < min) break
    let cut = -1
    for (const m of rest.slice(0, limit).matchAll(SENTENCE_END)) {
      const end = (m.index ?? 0) + m[0].length
      if (end >= min) { cut = end; break }
    }
    if (cut < 0) break
    segments.push(rest.slice(0, cut))
    rest = rest.slice(cut)
    first = false
  }
  return { segments, rest }
}

function flush(sessionId: string) {
  const { segments, rest } = takeSegments(buffer, firstInTurn)
  for (const s of segments) emit(sessionId, s)
  if (rest.trim()) emit(sessionId, rest)
  buffer = ''
}

/** 每个实时 chunk 都过一遍（在页面分发之前调用）。关着自动朗读时什么都不做。 */
export function onLiveSpeechChunk(sessionId: string | undefined, chunk: LiveChunk) {
  if (!sessionId || !isAutoSpeak()) {
    buffer = ''
    firstInTurn = true
    return
  }
  const t = chunk.type
  if (t === 'narration') {
    buffer += chunk.content || ''
    const { segments, rest } = takeSegments(buffer, firstInTurn)
    buffer = rest
    for (const s of segments) emit(sessionId, s)
    return
  }
  if (t === 'npc_dialogue' || (t === 'dialogue' && !chunk.actor_id)) {
    flush(sessionId)
    const line = stripCommandTags(chunk.content || '')
    if (line.trim()) emit(sessionId, chunk.actor_name ? `${chunk.actor_name}：${line}` : line)
    return
  }
  if (t === 'done') {
    flush(sessionId)
    firstInTurn = true
    return
  }
  // 其余持久事件（检定卡、骰子、系统提示…）插进来：先把手里的旁白读掉，保持顺序
  if (buffer && t !== 'typing' && t !== 'presence') flush(sessionId)
}

/**
 * 这条正式消息是否已经在生成过程中读过了。落库前会清理掉个别行，正式旁白不一定是
 * 读过内容的连续子串，所以按 10 字一片比对，大部分片都读过就算读过。
 */
export function alreadyReadLive(text: string): boolean {
  const norm = normalize(text)
  if (!norm || !spoken) return false
  if (spoken.includes(norm)) return true
  const size = 10
  let total = 0
  let hit = 0
  for (let i = 0; i < norm.length; i += size) {
    total += 1
    if (spoken.includes(norm.slice(i, i + size))) hit += 1
  }
  return total > 0 && hit / total >= 0.7
}

/** 测试用：清空切段状态。 */
export function resetLiveSpeech() {
  buffer = ''
  firstInTurn = true
  spoken = ''
}
