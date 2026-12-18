import { useState } from 'react'
import { GiBrokenShield, GiCycle, GiHouse } from 'react-icons/gi'
import { ServerUnreachableError, setServerUrl } from '@/api/client'

/**
 * 列表拉取失败时的占位——与 .empty-state 同一副骨架，但讲的是「没拿到」而不是「没有」。
 *
 * 之所以单独做一个而不是照常显示空态：主机地址残留、内置直连断开时，接口全部失败，
 * 页面却写着「书架上还空着 / 还没有开着的桌」，用户第一反应是存档丢了。这里把真实原因
 * 摆出来，并给两个出口——重试，或（连的是别人的主机时）切回本机。
 */
export function LoadError({ error, onRetry, what, onBackToLocal }: {
  error: unknown
  /** 重新拉取；返回 Promise 时按钮会显示「重试中…」 */
  onRetry: () => unknown
  /** 拉的是什么，用于标题：「模组列表」「角色名录」… */
  what: string
  /** 「切回本机」的完整动作；不给时只清主机地址再重试。页面若还缓存着别的远程数据，应自己传 */
  onBackToLocal?: () => void
}) {
  const [retrying, setRetrying] = useState(false)
  const unreachable = error instanceof ServerUnreachableError
  const remote = unreachable && !!error.serverUrl
  const message = error instanceof Error ? error.message : String(error ?? '未知错误')

  const retry = async () => {
    setRetrying(true)
    try { await onRetry() } finally { setRetrying(false) }
  }

  const backToLocal = () => {
    if (onBackToLocal) { onBackToLocal(); return }
    setServerUrl('')
    void retry()
  }

  return (
    <div className="empty-state load-error" role="alert">
      <span className="empty-state-icon"><GiBrokenShield aria-hidden="true" /></span>
      <span className="empty-state-title">{unreachable ? `没能取到${what}` : `${what}加载失败`}</span>
      <span className="empty-state-hint">{message}</span>
      <div className="load-error-actions">
        <button type="button" className="btn-secondary btn-sm" onClick={() => void retry()} disabled={retrying}>
          <GiCycle aria-hidden="true" className={retrying ? 'animate-spin' : undefined} />
          {retrying ? '重试中…' : '重试'}
        </button>
        {remote && (
          <button type="button" className="btn-secondary btn-sm" onClick={backToLocal} disabled={retrying}
            title="断开这台主机，改用你自己电脑上的数据">
            <GiHouse aria-hidden="true" /> 切回本机
          </button>
        )}
      </div>
    </div>
  )
}
