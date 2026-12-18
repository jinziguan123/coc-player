import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { getServerUrl, ServerUnreachableError, setServerUrl } from '@/api/client'
import { LoadError } from './LoadError'

afterEach(() => {
  cleanup()
  localStorage.clear()
})

describe('LoadError', () => {
  it('远程主机连不上：显示原因，并提供「切回本机」', async () => {
    setServerUrl('http://10.0.0.9:8000')
    const onRetry = vi.fn()
    render(<LoadError error={new ServerUnreachableError('http://10.0.0.9:8000')} what="模组列表" onRetry={onRetry} />)

    expect(screen.getByRole('alert')).toHaveTextContent('没能取到模组列表')
    expect(screen.getByRole('alert')).toHaveTextContent('http://10.0.0.9:8000')

    await userEvent.click(screen.getByRole('button', { name: /切回本机/ }))
    expect(getServerUrl()).toBe('')
    expect(onRetry).toHaveBeenCalledTimes(1)
  })

  it('本机后端连不上：只给重试，不给「切回本机」', async () => {
    const onRetry = vi.fn()
    render(<LoadError error={new ServerUnreachableError('')} what="角色名录" onRetry={onRetry} />)
    expect(screen.queryByRole('button', { name: /切回本机/ })).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })

  it('页面给了自己的切回动作时用它，不再自行重试', async () => {
    const onRetry = vi.fn()
    const onBackToLocal = vi.fn()
    render(<LoadError error={new ServerUnreachableError('http://x:1')} what="房间列表"
      onRetry={onRetry} onBackToLocal={onBackToLocal} />)
    await userEvent.click(screen.getByRole('button', { name: /切回本机/ }))
    expect(onBackToLocal).toHaveBeenCalledTimes(1)
    expect(onRetry).not.toHaveBeenCalled()
  })

  it('其他错误显示「加载失败」与原始信息', () => {
    render(<LoadError error={new Error('数据库被锁')} what="模组列表" onRetry={() => {}} />)
    expect(screen.getByRole('alert')).toHaveTextContent('模组列表加载失败')
    expect(screen.getByRole('alert')).toHaveTextContent('数据库被锁')
  })
})
