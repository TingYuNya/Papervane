import { animate, motionValue, type AnimationPlaybackControlsWithThen } from 'motion'
import { memo, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type PointerEvent, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { useBackHandler } from '../app/navigation'
import { prefersCalm } from './media'
import { Button } from './Button'
import { Icon } from './Icon'

/** 收起过程中保持最后一次内容，避免文字先消失。 */
const Frozen = memo(
  function Frozen({ children }: { live: boolean; children: ReactNode }) {
    return <>{children}</>
  },
  (_, next) => !next.live,
)

interface SheetProps {
  open: boolean
  onClose: () => void
  title: string
  children?: ReactNode
  footer?: ReactNode
  /** 请求进行中不允许关闭。 */
  locked?: boolean
}

/** 底部面板。可下拉收起，松手时按速度判断；宽屏改为居中窗口。 */
export function Sheet({ open, onClose, title, children, footer, locked = false }: SheetProps) {
  const [mounted, setMounted] = useState(open)
  if (open && !mounted) setMounted(true)
  useBackHandler(open, () => {
    if (!locked) onClose()
  })
  return mounted
    ? createPortal(
        <SheetBody open={open} onClose={onClose} title={title} footer={footer} locked={locked} onGone={() => setMounted(false)}>
          {children}
        </SheetBody>,
        document.body,
      )
    : null
}

function SheetBody({ open, onClose, title, children, footer, locked, onGone }: SheetProps & { onGone: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const scrim = useRef<HTMLDivElement>(null)
  // 0 为完全展开，1 为完全收起。
  const [travel] = useState(() => motionValue(1))
  const run = useRef<AnimationPlaybackControlsWithThen | null>(null)
  const drag = useRef<{ id: number; y: number; at: number; last: number; time: number; speed: number } | null>(null)
  const gone = useRef(onGone)
  const titleId = useId()
  useEffect(() => {
    gone.current = onGone
  })

  const paint = useCallback((value: number) => {
    const calm = prefersCalm()
    if (panel.current) {
      panel.current.style.transform = calm || value === 0 ? '' : `translate3d(0, ${value * 100}%, 0)`
      panel.current.style.opacity = calm ? String(1 - value) : ''
    }
    if (scrim.current) scrim.current.style.opacity = String(1 - Math.min(1, Math.max(0, value)))
  }, [])

  useLayoutEffect(() => {
    const node = dialog.current
    if (node && !node.open) node.showModal()
    panel.current?.focus({ preventScroll: true })
    paint(travel.get())
    const stop = travel.on('change', paint)
    return () => {
      stop()
      run.current?.stop()
      node?.close()
    }
  }, [paint, travel])

  const settle = useCallback(
    (to: 0 | 1, velocity = 0) => {
      run.current?.stop()
      run.current = animate(travel, to, prefersCalm() ? { duration: 0.16 } : { type: 'spring', stiffness: 420, damping: to ? 44 : 38, velocity, restDelta: to ? 0.02 : 0.001, restSpeed: to ? 1 : 0.01 })
      return run.current
    },
    [travel],
  )

  useEffect(() => {
    let live = true
    const motion = settle(open ? 0 : 1)
    if (!open) {
      void motion.then(() => {
        if (live) gone.current()
      })
    }
    return () => {
      live = false
    }
  }, [open, settle])

  function down(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || (event.target as Element).closest('button')) return
    run.current?.stop()
    event.currentTarget.setPointerCapture?.(event.pointerId)
    drag.current = { id: event.pointerId, y: event.clientY, at: travel.get(), last: event.clientY, time: event.timeStamp, speed: 0 }
  }
  function move(event: PointerEvent<HTMLDivElement>) {
    const state = drag.current
    const height = panel.current?.offsetHeight
    if (!state || state.id !== event.pointerId || !height) return
    const elapsed = event.timeStamp - state.time
    if (elapsed > 0) state.speed = (event.clientY - state.last) / elapsed
    state.last = event.clientY
    state.time = event.timeStamp
    const next = state.at + (event.clientY - state.y) / height
    // 上拉或锁定时像皮筋一样越拉越紧。
    travel.set(next < 0 ? next * 0.12 : locked ? next * 0.2 : next)
  }
  function up(event: PointerEvent<HTMLDivElement>) {
    const state = drag.current
    if (!state || state.id !== event.pointerId) return
    drag.current = null
    const height = panel.current?.offsetHeight ?? 1
    const speed = event.timeStamp - state.time > 80 ? 0 : state.speed
    if (!locked && (travel.get() > 0.4 || speed > 0.55)) {
      settle(1, (speed * 1000) / height)
      onClose()
    } else settle(0, (speed * 1000) / height)
  }

  return (
    <dialog
      ref={dialog}
      className="sheet-layer"
      aria-labelledby={titleId}
      onCancel={(event) => {
        event.preventDefault()
        if (!locked) onClose()
      }}
    >
      <div ref={scrim} className="scrim" onClick={() => !locked && onClose()} />
      <div ref={panel} className="sheet" tabIndex={-1}>
        <div className="sheet-head" onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}>
          <span className="grabber" aria-hidden="true" />
          <h2 id={titleId}>{title}</h2>
          <button type="button" className="sheet-close" aria-label="关闭" disabled={locked} onClick={onClose}>
            <Icon name="close" size={20} />
          </button>
        </div>
        <Frozen live={open}>
          {children && <div className="sheet-body">{children}</div>}
          {footer && <div className="sheet-foot">{footer}</div>}
        </Frozen>
      </div>
    </dialog>
  )
}

interface ConfirmProps {
  open: boolean
  onClose: () => void
  onConfirm: () => void
  title: string
  note?: ReactNode
  confirm: string
  cancel?: string
  tone?: 'primary' | 'danger'
  busy?: boolean
  disabled?: boolean
  children?: ReactNode
}

export function ConfirmSheet({ open, onClose, onConfirm, title, note, confirm, cancel = '取消', tone = 'primary', busy = false, disabled, children }: ConfirmProps) {
  return (
    <Sheet
      open={open}
      onClose={onClose}
      title={title}
      locked={busy}
      footer={
        <>
          <Button kind={tone} busy={busy} disabled={disabled} onClick={onConfirm}>
            {confirm}
          </Button>
          <Button kind="soft" disabled={busy} onClick={onClose}>
            {cancel}
          </Button>
        </>
      }
    >
      {(note || children) && (
        <>
          {note && <p className="sheet-note">{note}</p>}
          {children}
        </>
      )}
    </Sheet>
  )
}
