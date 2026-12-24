import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useScreen } from '../app/context'
import { haptic } from '../app/telegram'
import { Orb } from './Button'
import { Icon } from './Icon'

/** 首页几个标签切走再回来时，停在原来的位置。 */
const places = new Map<string, number>()

export function forgetPlaces() {
  places.clear()
}

interface Props {
  title: string
  /** 标题下面固定不滚走的内容，如筛选条。 */
  head?: ReactNode
  action?: ReactNode
  foot?: ReactNode
  onRefresh?: () => Promise<unknown>
  /** 详情页只在顶栏显示小标题。 */
  small?: boolean
  onBack?: () => void
  children: ReactNode
}

export function Screen({ title, head, action, foot, onRefresh, small = false, onBack, children }: Props) {
  const { entry, root, back } = useScreen()
  const scroller = useRef<HTMLDivElement>(null)
  const [scrolled, setScrolled] = useState(false)
  const pull = usePull(scroller, onRefresh)

  useLayoutEffect(() => {
    const node = scroller.current
    if (root && node) node.scrollTop = places.get(entry.pathname) ?? 0
  }, [entry.pathname, root])
  useEffect(() => {
    const node = scroller.current
    if (!node) return
    const toTop = () => node.scrollTo({ top: 0, behavior: 'smooth' })
    node.addEventListener('to-top', toTop)
    return () => node.removeEventListener('to-top', toTop)
  }, [])

  return (
    <div className="screen" data-scrolled={scrolled || undefined} data-small={small || undefined}>
      <header className="bar">
        <span className="bar-side">{!root && <Orb icon="back" label="返回" onClick={onBack ?? back} />}</span>
        <span className="bar-title" aria-hidden={!small || undefined}>
          {small ? <h1>{title}</h1> : title}
        </span>
        <span className="bar-side">{action}</span>
      </header>
      <div
        ref={scroller}
        className="scroll"
        onScroll={(event) => {
          const top = event.currentTarget.scrollTop
          if (root) places.set(entry.pathname, top)
          setScrolled(top > (small ? 4 : 36))
        }}
      >
        <span ref={pull} className="pull" aria-hidden="true">
          <Icon name="refresh" size={22} />
        </span>
        <div className="page">
          {!small && <h1 className="large">{title}</h1>}
          {head}
          {children}
        </div>
      </div>
      {foot && <footer className="foot">{foot}</footer>}
    </div>
  )
}

const READY = 64

/** 下拉刷新。拉过头会越来越紧，松手前随时可以推回去取消。 */
function usePull(scroller: React.RefObject<HTMLDivElement | null>, onRefresh?: () => Promise<unknown>) {
  const mark = useRef<HTMLSpanElement>(null)
  const latest = useRef(onRefresh)
  useEffect(() => {
    latest.current = onRefresh
  })
  useEffect(() => {
    const node = scroller.current
    const sign = mark.current
    if (!node || !sign) return
    let start: { x: number; y: number } | null = null
    let distance = 0
    let busy = false
    const show = (value: number) => {
      distance = value
      sign.style.setProperty('--pull', String(value))
      sign.dataset.on = String(value > 0)
    }
    const begin = (event: TouchEvent) => {
      const touch = event.touches[0]
      start = !busy && latest.current && node.scrollTop <= 0 && event.touches.length === 1 && touch ? { x: touch.clientX, y: touch.clientY } : null
    }
    const move = (event: TouchEvent) => {
      const touch = event.touches[0]
      if (!start || !touch) return
      const dy = touch.clientY - start.y
      if (distance === 0 && (dy < 8 || Math.abs(touch.clientX - start.x) > dy)) {
        if (Math.abs(dy) > 8 || Math.abs(touch.clientX - start.x) > 8) start = null
        return
      }
      event.preventDefault()
      const before = distance
      show(Math.max(0.01, 110 * (1 - Math.exp(-Math.max(0, dy - 8) / 150))))
      if (before < READY && distance >= READY) haptic.tap()
    }
    const end = async () => {
      if (!start || !distance) return
      start = null
      if (distance >= READY && latest.current) {
        busy = true
        sign.dataset.busy = 'true'
        show(READY)
        // 至少转半圈，让人看见确实刷新了。
        await Promise.all([latest.current(), new Promise((done) => setTimeout(done, 500))])
        busy = false
        sign.dataset.busy = 'false'
      }
      show(0)
    }
    node.addEventListener('touchstart', begin, { passive: true })
    node.addEventListener('touchmove', move, { passive: false })
    node.addEventListener('touchend', end)
    node.addEventListener('touchcancel', end)
    return () => {
      node.removeEventListener('touchstart', begin)
      node.removeEventListener('touchmove', move)
      node.removeEventListener('touchend', end)
      node.removeEventListener('touchcancel', end)
    }
  }, [scroller])
  return mark
}
