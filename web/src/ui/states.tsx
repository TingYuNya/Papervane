import type { ReactNode } from 'react'
import { Button } from './Button'
import { Icon, type IconName, type Tone } from './Icon'
import { Mascot } from './Mascot'

export function Notice({ tone = 'egg', icon = 'info', children, action, role }: { tone?: Tone; icon?: IconName; children: ReactNode; action?: ReactNode; role?: 'alert' | 'status' }) {
  return (
    <div className="notice" data-tone={tone} role={role}>
      <Icon name={icon} size={22} tint={tone === 'plain' ? undefined : `var(--${tone}-2)`} />
      <div className="notice-text">{children}</div>
      {action && <div className="notice-action">{action}</div>}
    </div>
  )
}

/** 操作失败提示。空字符串不占位。 */
export function Problem({ text, action }: { text: string; action?: ReactNode }) {
  return text ? (
    <Notice tone="sakura" icon="warning" role="alert" action={action}>
      {text}
    </Notice>
  ) : null
}

export function Empty({ title, note, action, mood = 'sleep', tone = 'peach' }: { title: string; note?: ReactNode; action?: ReactNode; mood?: 'smile' | 'sleep' | 'worry'; tone?: 'peach' | 'egg' | 'mint' | 'sakura' | 'matcha' }) {
  return (
    <div className="empty">
      <Mascot size={112} mood={mood} tone={tone} />
      <h2>{title}</h2>
      {note && <p>{note}</p>}
      {action && <div className="empty-action">{action}</div>}
    </div>
  )
}

export function Skeleton({ rows = 3, label = '正在读取' }: { rows?: number; label?: string }) {
  return (
    <div className="skeleton" role="status" aria-label={label}>
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} aria-hidden="true">
          <i />
          <span>
            <b />
            <b />
          </span>
        </div>
      ))}
    </div>
  )
}

/** 首次读取显示骨架，失败可重试；已有内容时后台更新不打断。 */
export function Load<T>({ live, rows, children }: { live: { data: T | undefined; error: string; loading: boolean; refresh: () => unknown }; rows?: number; children: (data: T) => ReactNode }) {
  if (live.data !== undefined) {
    return (
      <>
        {live.error && !live.loading && (
          <Problem
            text={live.error}
            action={
              <Button small kind="soft" onClick={() => void live.refresh()}>
                重试
              </Button>
            }
          />
        )}
        {children(live.data)}
      </>
    )
  }
  if (live.error && !live.loading) {
    return (
      <Empty
        mood="worry"
        tone="sakura"
        title="没能读取内容"
        note={live.error}
        action={
          <Button kind="soft" icon="refresh" onClick={() => void live.refresh()}>
            再试一次
          </Button>
        }
      />
    )
  }
  return <Skeleton rows={rows} />
}
