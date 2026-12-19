import { describe, expect, it } from 'vitest'
import { pickCoverModule } from './useHomeInventory'

describe('首页空门的封面模组', () => {
  it('取书架上第一本首个场景有配图的模组', () => {
    expect(pickCoverModule([
      { title: '无图', scenes: [{}] },
      { title: '陵墓', description: '古墓', scenes: [{ image: '/assets/a.png' }] },
      { title: '晚到', scenes: [{ image: '/assets/b.png' }] },
    ])).toEqual({ title: '陵墓', cover: '/assets/a.png', description: '古墓' })
  })

  it('没有任何封面时返回 null，拱门退回日芒纹', () => {
    expect(pickCoverModule([{ title: 'x', scenes: [] }, { title: 'y' }])).toBeNull()
  })
})
