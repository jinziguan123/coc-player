// 消息流里的一行真歧义确认卡：从消息元数据取出问题与选项，判定这句是不是问我、答过没有。
// 单独成件，避免把这段判定逻辑堆进 GameSessionPage。
import { ClarifyIntentCard } from './ClarifyIntentCard'
import { clarifyOptions } from './clarifyIntent'

type Msg = { id?: string; content: string; metadata?: Record<string, unknown> | null }

export function ClarifyIntentMessage({
  msg, myCharId, isKp, streaming, answered, onPick, fresh,
}: {
  msg: Msg
  myCharId?: string | null
  isKp: boolean
  streaming: boolean
  /** 点过选项，或卡片之后已有玩家行动 */
  answered: boolean
  onPick: (eventId: string, option: string) => void
  fresh: boolean
}) {
  const md = msg.metadata || {}
  const askedId = String(md.actor_id || '')
  return (
    <ClarifyIntentCard
      question={String(md.question || msg.content || '')}
      options={clarifyOptions(md.options)}
      actionable={!!myCharId && !isKp && (!askedId || askedId === myCharId)}
      answered={answered}
      disabled={streaming}
      onPick={(opt) => onPick(msg.id || '', opt)}
      animClass={fresh ? 'anim-enter' : ''}
    />
  )
}
