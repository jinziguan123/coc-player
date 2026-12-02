import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { InlineMd } from './InlineMd'

describe('InlineMd', () => {
  it('多段台词拆成独立段落块，不糊成无换行字墙', () => {
    const { container } = render(<InlineMd text={'第一段。\n\n第二段。'} />)
    const blocks = container.querySelectorAll('.inline-md-p')
    expect(blocks).toHaveLength(2)
    expect(blocks[0].textContent).toBe('第一段。')
    expect(blocks[1].textContent).toBe('第二段。')
  })

  it('保留行内加粗且不渲染块级 p 标签（可安全嵌套在气泡 span 内）', () => {
    const { container } = render(<InlineMd text={'别走**左边**那条路。'} />)
    expect(container.querySelector('p')).toBeNull()
    expect(container.querySelector('strong')?.textContent).toBe('左边')
  })
})
