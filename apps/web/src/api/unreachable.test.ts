import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api, localApi, ServerUnreachableError, setServerUrl } from './client'

/**
 * 连不上 ≠ 没有数据。
 *
 * 主机地址残留、内置直连断开时 fetch 直接 reject（TypeError: Failed to fetch）。此前这条
 * 异常原样冒出去，页面要么一直「加载中」，要么把空数组当成「书架空着」。现在请求层把它
 * 翻译成带主机地址的 ServerUnreachableError，页面据此显示「没拿到」与恢复出口。
 */
describe('网络层失败', () => {
  beforeEach(() => {
    localStorage.clear()
    setServerUrl('')
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('远程主机连不上时抛 ServerUnreachableError 并带上地址', async () => {
    setServerUrl('http://127.0.0.1:8010')
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('Failed to fetch') }))
    const err = await api.get('/modules').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ServerUnreachableError)
    expect((err as ServerUnreachableError).serverUrl).toBe('http://127.0.0.1:8010')
    expect((err as Error).message).toContain('http://127.0.0.1:8010')
  })

  it('本机后端连不上时 serverUrl 为空串', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('Failed to fetch') }))
    const err = await localApi.get('/characters').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ServerUnreachableError)
    expect((err as ServerUnreachableError).serverUrl).toBe('')
    expect((err as Error).message).toContain('本机后端')
  })

  it('主动取消的请求照原样抛出，不当成连不上', async () => {
    const abort = new DOMException('aborted', 'AbortError')
    vi.stubGlobal('fetch', vi.fn(async () => { throw abort }))
    await expect(api.get('/modules')).rejects.toBe(abort)
  })

  it('HTTP 错误仍是普通 Error，不混进网络层失败', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: false, status: 500, text: async () => '{"detail":"炸了"}',
    }) as unknown as Response))
    const err = await api.get('/modules').catch((e: unknown) => e)
    expect(err).not.toBeInstanceOf(ServerUnreachableError)
    expect((err as Error).message).toBe('炸了')
  })
})
