/**
 * 自动朗读的顶栏开关（入队逻辑见 features/game-session/useAutoSpeakNewMessages）。
 *
 * 开关是**每台设备**的偏好（同桌的人各自决定要不要听），与背景音乐一样存 localStorage。
 * 只读「本轮新到达」的消息（页面的 enterIds：已排除首屏历史、往前翻页与流式中的临时消息），
 * 所以打开存档、翻历史都不会突然念起一大段旧旁白。
 */
import { GiSpeaker, GiSpeakerOff } from 'react-icons/gi'
import { toast } from 'sonner'

import { setAutoSpeak, useAutoSpeak } from '@/features/game-session/speech'

export function AutoSpeakControl() {
  const on = useAutoSpeak()
  const label = on ? '自动朗读已开启：新的旁白与 NPC 台词会自动读出，点击关闭' : '开启自动朗读'
  return (
    <button
      type="button"
      onClick={() => {
        setAutoSpeak(!on)
        if (!on) toast.success('已开启自动朗读：之后新的旁白与 NPC 台词会自动读出')
      }}
      className="btn-secondary btn-xs flex items-center"
      title={label}
      aria-label={label}
      aria-pressed={on}
      style={on ? undefined : { opacity: 0.6 }}
    >
      {on ? <GiSpeaker size={14} /> : <GiSpeakerOff size={14} />}
    </button>
  )
}
