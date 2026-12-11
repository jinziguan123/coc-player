// 真歧义确认卡：玩家的行动对象或是否立刻执行确实不明时，KP 挂出的一句轻量确认。
//
// 与 CheckRequestCard 同一视觉层次（左侧强调色竖条 + 矢量图标）。这一轮没有推进剧情、
// 没有消耗回合——玩家点一个选项，就把它当作本回合的行动送出；也可以不点，直接在输入框里打字补充。
import { GiCompass } from 'react-icons/gi'

export function ClarifyIntentCard({
  question, options, actionable, answered, disabled, onPick, animClass,
}: {
  /** KP 的确认问题 */
  question: string
  /** 可一键点选的选项（至多 4 个；为空时只显示问题） */
  options: string[]
  /** 这句问的是我（或未指定对象）→ 才给按钮 */
  actionable: boolean
  /** 已经回答过（点过选项，或之后已有玩家行动）→ 置灰 */
  answered: boolean
  disabled?: boolean
  onPick: (option: string) => void
  animClass?: string
}) {
  const showButtons = actionable && !answered && options.length > 0
  return (
    <div data-testid="clarify-intent" className={`chat-msg py-1 flex justify-center ${animClass || ''}`}>
      <div
        className="rounded-md px-3 py-2 text-sm"
        style={{
          background: 'var(--color-bg-tertiary)',
          borderLeft: '3px solid var(--color-accent)',
          maxWidth: '100%',
          opacity: answered ? 0.7 : 1,
        }}
      >
        <div className="flex items-center gap-3">
          <GiCompass style={{ color: 'var(--color-accent)', fontSize: '1.1rem', flexShrink: 0 }} />
          <span className="whitespace-pre-wrap">{question}</span>
          {answered && (
            <span
              className="text-xs flex-shrink-0"
              style={{ color: 'var(--color-text-secondary)', opacity: 0.6 }}
            >
              已回复
            </span>
          )}
        </div>
        {showButtons && (
          <div className="flex flex-wrap gap-1.5 mt-2 pl-[1.85rem]">
            {options.map((opt) => (
              <button
                key={opt}
                onClick={() => onPick(opt)}
                disabled={disabled}
                className="btn-secondary text-xs !px-2.5 !py-1"
                style={disabled ? { opacity: 0.5 } : undefined}
                title="把这个选择作为你本回合的行动"
              >
                {opt}
              </button>
            ))}
          </div>
        )}
        {actionable && !answered && (
          <div
            className="text-xs mt-1.5 pl-[1.85rem]"
            style={{ color: 'var(--color-text-secondary)' }}
          >
            {options.length > 0 ? '点一个选项，或直接在输入框里说明。' : '直接在输入框里说明你的打算。'}
          </div>
        )}
      </div>
    </div>
  )
}
