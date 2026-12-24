import type { CSSProperties } from 'react'
import { useNavigate } from 'react-router-dom'
import { Icon, type IconName } from '../ui/Icon'
import { tabRoots, type Tab } from './stack'
import { haptic } from './telegram'

const tabs: { id: Tab; label: string; icon: IconName }[] = [
  { id: 'home', label: '转发', icon: 'forward' },
  { id: 'records', label: '记录', icon: 'record' },
  { id: 'connect', label: '连接', icon: 'connect' },
  { id: 'me', label: '我的', icon: 'me' },
]

export function TabBar({ tab, root, hidden, attention, back }: { tab: Tab; root: boolean; hidden: boolean; attention: number; back: () => void }) {
  const navigate = useNavigate()
  const index = tabs.findIndex((item) => item.id === tab)
  return (
    <nav className="tabs glass" aria-label="主导航" data-hidden={hidden || undefined} inert={hidden} style={{ '--i': index } as CSSProperties}>
      <span className="lens" aria-hidden="true" />
      {tabs.map((item) => {
        const on = item.id === tab
        return (
          <button
            key={item.id}
            type="button"
            aria-current={on ? 'page' : undefined}
            onClick={() => {
              haptic.pick()
              // 平级切换不增加历史，返回键不会在标签之间来回跳。
              if (!on) void navigate(tabRoots[item.id], { replace: true })
              else if (!root) back()
              else document.querySelector('.layer:not([inert]) .scroll')?.dispatchEvent(new Event('to-top'))
            }}
          >
            <span className="tab-icon">
              <Icon name={item.icon} size={25} tint={on ? 'var(--peach-2)' : undefined} />
              {item.id === 'records' && attention > 0 && <b className="dot" aria-label={`${attention} 条待核对`}>{attention > 99 ? '99+' : attention}</b>}
            </span>
            {item.label}
          </button>
        )
      })}
    </nav>
  )
}
