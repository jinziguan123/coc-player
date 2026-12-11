import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ClarifyIntentCard } from './ClarifyIntentCard'
import { answeredClarifyIds, clarifyOptions } from './clarifyIntent'

const QUESTION = '眼前有两扇门，你是想先推开左边的铁门，还是右边的木门？'

describe('真歧义确认卡', () => {
  it('渲染问题与选项，点击选项把它交出去', async () => {
    const onPick = vi.fn()
    render(
      <ClarifyIntentCard
        question={QUESTION} options={['推开铁门', '推开木门']}
        actionable answered={false} onPick={onPick}
      />,
    )
    expect(screen.getByText(QUESTION)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: '推开木门' }))
    expect(onPick).toHaveBeenCalledWith('推开木门')
  })

  it('回复后置灰：按钮收起并标注已回复', () => {
    render(
      <ClarifyIntentCard
        question={QUESTION} options={['推开铁门', '推开木门']}
        actionable answered onPick={() => {}}
      />,
    )
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    expect(screen.getByText('已回复')).toBeInTheDocument()
  })

  it('不是问我的：只看得到问题，没有按钮', () => {
    render(
      <ClarifyIntentCard
        question={QUESTION} options={['推开铁门']}
        actionable={false} answered={false} onPick={() => {}}
      />,
    )
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('不含 emoji 或符号字符图标', () => {
    const { container } = render(
      <ClarifyIntentCard
        question={QUESTION} options={['推开铁门', '推开木门']}
        actionable answered={false} onPick={() => {}}
      />,
    )
    expect(container.textContent || '').not.toMatch(/\p{Extended_Pictographic}/u)
    expect(container.querySelector('svg')).not.toBeNull()
  })

  it('选项容错与已回复推断', () => {
    expect(clarifyOptions(['a', 3, '', 'b', 'c', 'd', 'e'])).toEqual(['a', 'b', 'c', 'd'])
    expect(clarifyOptions('a|b')).toEqual([])
    const ids = answeredClarifyIds([
      { id: 'q1', type: 'system', metadata: { kind: 'clarify_intent' } },
      { id: 'n1', type: 'narration' },
      { id: 'a1', type: 'action' },
      { id: 'q2', type: 'system', metadata: { kind: 'clarify_intent' } },
    ])
    expect([...ids]).toEqual(['q1'])
  })
})
