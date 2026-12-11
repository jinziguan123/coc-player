// 真歧义确认卡的纯逻辑：选项容错、「已回复」推断。与卡片组件分文件，保持组件文件只导出组件。

/** 从消息元数据里取出确认卡的选项（容错：非数组 / 非字符串项一律丢弃）。 */
export function clarifyOptions(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  return raw.filter((x): x is string => typeof x === 'string' && x.trim() !== '').slice(0, 4)
}

/**
 * 哪些确认卡已经「被回答」：卡片之后只要出现过玩家的行动/发言，就视为已回复
 * （玩家可能没点按钮，而是直接在输入框里补充了意思）。
 */
export function answeredClarifyIds(
  messages: { id?: string; type: string; metadata?: Record<string, unknown> | null }[],
): Set<string> {
  const answered = new Set<string>()
  let open: string[] = []
  for (const m of messages) {
    if (m.type === 'system' && m.metadata?.kind === 'clarify_intent' && m.id) {
      open.push(m.id)
    } else if ((m.type === 'action' || m.type === 'dialogue') && open.length) {
      for (const id of open) answered.add(id)
      open = []
    }
  }
  return answered
}
