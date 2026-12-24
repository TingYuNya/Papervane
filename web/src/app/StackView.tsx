import { animate, motionValue } from 'motion'
import { use, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent, type ReactNode } from 'react'
import { useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { DraftContext } from '../lib/unsavedChanges'
import { prefersCalm, useWide } from '../ui/media'
import { Mascot } from '../ui/Mascot'
import { ScreenContext } from './context'
import { useBackStack } from './navigation'
import { advance, chain, isRoot, modern, parentOf, type Entry, type Move } from './stack'
import { haptic, ownsEdgeSwipe, syncBackButton } from './telegram'

interface State {
  key: string
  stack: Entry[]
  move: Move
  /** 正在退场的页面。 */
  leaving: Entry | null
}

const historyIndex = () => (window.history.state as { idx?: number } | null)?.idx ?? 0

/** 由浏览器历史推导屏幕栈，并决定这次是前进、返回还是平级切换。 */
export function useStack() {
  const place = useLocation()
  const action = useNavigationType()
  const navigate = useNavigate()
  const layers = useBackStack()
  const [state, setState] = useState<State>(() => ({ key: place.key, stack: chain(place, place.key, historyIndex()), move: 'swap', leaving: null }))
  let current = state
  if (state.key !== place.key) {
    const next = advance(state.stack, action, place, place.key, historyIndex())
    current = { ...next, key: place.key, leaving: next.move === 'pop' ? state.stack.at(-1)! : null }
    setState(current)
  }

  const fresh = modern(place)
  useEffect(() => {
    if (fresh) void navigate(fresh, { replace: true })
  }, [fresh, navigate])

  const { stack } = current
  const top = stack.at(-1)!
  const below = stack.at(-2)
  const root = isRoot(top.pathname)
  /** 退一层。正在收起的面板不算，用于删除等操作完成之后。 */
  const leave = useCallback(() => {
    layers.clear()
    if (below && below.idx >= 0) void navigate(below.idx - top.idx)
    else if (!root) void navigate(parentOf(top.pathname) ?? '/', { replace: true })
  }, [below, layers, navigate, root, top])
  /** 返回键的唯一入口：先关面板，再退一层。首页不再往外退。 */
  const back = useCallback(() => {
    if (!layers.runTop()) leave()
  }, [layers, leave])

  const canGoBack = !root || layers.size > 0
  useEffect(() => syncBackButton(canGoBack, back), [back, canGoBack])
  const settled = useCallback(() => setState((value) => (value.leaving ? { ...value, leaving: null } : value)), [])
  return { ...current, top, root, back, leave, settled }
}

type StackValue = ReturnType<typeof useStack>

const EDGE = 24

export function StackView({ value, render }: { value: StackValue; render: (entry: Entry) => ReactNode }) {
  const { stack, move, leaving, top, back, leave, settled, key } = value
  const wide = useWide()
  const drafts = use(DraftContext)
  const layers = useBackStack()
  const nodes = useRef(new Map<string, HTMLElement>())
  // 0 为上层完全盖住，1 为上层移出屏幕右侧。
  const [shift] = useState(() => motionValue(0))
  const drag = useRef<{ id: number; x: number; y: number; last: number; time: number; speed: number; on: boolean } | null>(null)
  const over = leaving ?? top
  const under = leaving ? top : stack.at(-2)
  const pair = useRef({ over: over.id, under: under?.id })
  useLayoutEffect(() => {
    pair.current = { over: over.id, under: under?.id }
  })

  const paint = useCallback((at: number) => {
    const calm = prefersCalm()
    const front = nodes.current.get(pair.current.over)
    const rear = pair.current.under ? nodes.current.get(pair.current.under) : undefined
    const still = at === 0
    for (const node of nodes.current.values()) {
      const shown = node === front || (node === rear && !still)
      node.style.visibility = shown ? '' : 'hidden'
    }
    if (front) {
      front.style.transform = still || calm ? '' : `translate3d(${at * 100}%, 0, 0)`
      front.style.opacity = calm ? String(1 - at) : ''
      front.dataset.lifted = String(!still)
    }
    if (rear) rear.style.transform = still || calm ? '' : `translate3d(${(at - 1) * 26}%, 0, 0)`
  }, [])

  const settle = useCallback(
    (to: 0 | 1, velocity = 0) => animate(shift, to, prefersCalm() ? { duration: 0.16 } : { type: 'spring', stiffness: 380, damping: 39, velocity, restDelta: 0.002, restSpeed: 0.02 }),
    [shift],
  )

  useLayoutEffect(() => {
    if (wide) return
    const stop = shift.on('change', paint)
    return stop
  }, [paint, shift, wide])

  useLayoutEffect(() => {
    if (wide) {
      for (const node of nodes.current.values()) node.removeAttribute('style')
      if (leaving) settled()
      return
    }
    if (move === 'push') shift.jump(1)
    else if (move !== 'pop') shift.jump(0)
    paint(shift.get())
    let live = true
    const motion = settle(move === 'pop' && leaving ? 1 : 0)
    void motion.then(() => {
      if (live && leaving) settled()
    })
    return () => {
      live = false
      motion.stop()
    }
    // 只在换页时重新播放。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, wide])

  useLayoutEffect(() => {
    if (wide || leaving) return
    // 退场的页面已经移除，位置归零，下一次手势从头开始。
    if (move === 'pop') shift.jump(0)
    paint(shift.get())
  }, [leaving, move, paint, shift, stack, wide])

  function down(event: PointerEvent) {
    if (wide || leaving || stack.length < 2 || layers.size || event.clientX > EDGE || !event.isPrimary || !ownsEdgeSwipe()) return
    drag.current = { id: event.pointerId, x: event.clientX, y: event.clientY, last: event.clientX, time: event.timeStamp, speed: 0, on: false }
  }
  function moveBy(event: PointerEvent<HTMLElement>) {
    const state = drag.current
    if (!state || state.id !== event.pointerId) return
    const dx = event.clientX - state.x
    if (!state.on) {
      if (Math.abs(event.clientY - state.y) > 12 && Math.abs(event.clientY - state.y) > dx) drag.current = null
      if (dx < 8 || !drag.current) return
      state.on = true
      event.currentTarget.setPointerCapture(event.pointerId)
    }
    const elapsed = event.timeStamp - state.time
    if (elapsed > 0) state.speed = (event.clientX - state.last) / elapsed
    state.last = event.clientX
    state.time = event.timeStamp
    shift.set(Math.min(1, Math.max(0, dx / event.currentTarget.offsetWidth)))
  }
  function up(event: PointerEvent<HTMLElement>) {
    const state = drag.current
    if (!state || state.id !== event.pointerId) return
    drag.current = null
    if (!state.on) return
    const speed = event.timeStamp - state.time > 80 ? 0 : state.speed
    const enough = event.type === 'pointerup' && (shift.get() > 0.4 || speed > 0.5) && speed > -0.3
    if (enough && drafts?.clean() !== false) {
      haptic.tap()
      back()
    } else {
      settle(0, (speed * 1000) / event.currentTarget.offsetWidth)
      // 有没保存的内容时先弹回来，再询问。
      if (enough) back()
    }
  }

  const shown = leaving ? [...stack, leaving] : stack
  const list = wide && stack.length > 1 ? stack.at(-1)! : null
  return (
    <main className="stack" data-wide={wide || undefined} onPointerDown={down} onPointerMove={moveBy} onPointerUp={up} onPointerCancel={up}>
      {shown.map((entry, index) => {
        const active = entry === top
        const pane = wide ? (index === 0 ? 'list' : entry === list ? 'detail' : 'none') : undefined
        return (
          <section
            key={entry.id}
            ref={(node) => {
              if (node) nodes.current.set(entry.id, node)
              return () => {
                nodes.current.delete(entry.id)
              }
            }}
            className="layer"
            data-pane={pane}
            data-enter={active && move === 'swap' ? '' : undefined}
            style={{ zIndex: index }}
            inert={!active && pane !== 'list'}
          >
            <Provide entry={entry} active={active} back={back} leave={leave}>
              {render(entry)}
            </Provide>
          </section>
        )
      })}
      {wide && !list && (
        <div className="layer resting" data-pane="detail" aria-hidden="true">
          <Mascot mood="sleep" size={132} tone="egg" />
        </div>
      )}
    </main>
  )
}

function Provide({ entry, active, back, leave, children }: { entry: Entry; active: boolean; back: () => void; leave: () => void; children: ReactNode }) {
  const value = useMemo(() => ({ entry, active, back, leave, root: isRoot(entry.pathname) }), [active, back, entry, leave])
  return <ScreenContext value={value}>{children}</ScreenContext>
}
