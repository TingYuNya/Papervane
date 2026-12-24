import { createContext, use, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useBeforeUnload, useBlocker } from 'react-router-dom'
import { DraftContext, type DraftState } from '../lib/unsavedChanges'
import { ConfirmSheet } from '../ui/Sheet'

type Handler = { run: () => void }

interface BackStack {
  add: (handler: Handler) => () => void
  runTop: () => boolean
  clear: () => void
  size: number
}

const BackContext = createContext<BackStack>({ add: () => () => {}, runTop: () => false, clear: () => {}, size: 0 })

export function useBackStack() {
  return use(BackContext)
}

/** 面板、步骤、多选等临时层打开时登记自己，返回操作会先关掉最上面的一层。 */
export function useBackHandler(active: boolean, onBack: () => void) {
  const { add } = use(BackContext)
  const latest = useRef(onBack)
  useEffect(() => {
    latest.current = onBack
  })
  useEffect(() => (active ? add({ run: () => latest.current() }) : undefined), [active, add])
}

const calm: DraftState = { dirty: false, pending: false }

export function NavigationGuard({ children }: { children: ReactNode }) {
  const handlers = useRef<Handler[]>([])
  const [size, setSize] = useState(0)
  const drafts = useRef(new Map<string, DraftState>())
  const [question, setQuestion] = useState<{ state: DraftState; answer: (ok: boolean) => void } | null>(null)
  const closesLayer = useRef(false)

  const add = useCallback((handler: Handler) => {
    handlers.current.push(handler)
    setSize(handlers.current.length)
    return () => {
      handlers.current = handlers.current.filter((item) => item !== handler)
      setSize(handlers.current.length)
    }
  }, [])
  const runTop = useCallback(() => {
    const top = handlers.current.at(-1)
    top?.run()
    return Boolean(top)
  }, [])

  const clear = useCallback(() => {
    handlers.current = []
    setSize(0)
  }, [])

  const current = useCallback((): DraftState => {
    const all = [...drafts.current.values()]
    return all.length ? { dirty: all.some((item) => item.dirty), pending: all.some((item) => item.pending) } : calm
  }, [])
  const register = useCallback((id: string, state: DraftState | null) => {
    if (state) drafts.current.set(id, state)
    else drafts.current.delete(id)
  }, [])
  const ask = useCallback(
    (state: DraftState) =>
      new Promise<boolean>((resolve) => {
        const answer = (ok: boolean) => {
          if (ok) drafts.current.clear()
          setQuestion(null)
          resolve(ok)
        }
        setQuestion({ state, answer })
      }),
    [],
  )
  const clean = useCallback(() => {
    const state = current()
    return !state.dirty && !state.pending
  }, [current])

  const blocker = useBlocker(
    useCallback(
      ({ currentLocation, nextLocation, historyAction }) => {
        if (historyAction === 'POP' && handlers.current.length) {
          closesLayer.current = true
          return true
        }
        closesLayer.current = false
        const state = current()
        return (state.dirty || state.pending) && currentLocation.pathname !== nextLocation.pathname
      },
      [current],
    ),
  )
  useEffect(() => {
    if (blocker.state !== 'blocked') return
    if (closesLayer.current) {
      closesLayer.current = false
      blocker.reset()
      runTop()
      return
    }
    let live = true
    void ask(current()).then((ok) => {
      if (!live) return
      if (ok) blocker.proceed()
      else blocker.reset()
    })
    return () => {
      live = false
    }
  }, [ask, blocker, current, runTop])

  useBeforeUnload(
    useCallback(
      (event) => {
        const state = current()
        if (state.dirty || state.pending) event.preventDefault()
      },
      [current],
    ),
  )

  const back = useMemo(() => ({ add, runTop, clear, size }), [add, clear, runTop, size])
  const guard = useMemo(() => ({ register, clean }), [register, clean])
  const pending = question?.state.pending ?? false

  return (
    <BackContext value={back}>
      <DraftContext value={guard}>
        {children}
        <ConfirmSheet
          open={question !== null}
          onClose={() => question?.answer(false)}
          title={pending ? '还在处理，要离开吗？' : '不保存就离开？'}
          note={pending ? '离开不会取消操作，稍后请回来核对结果。' : undefined}
          confirm={pending ? '离开' : '不保存'}
          cancel="留下"
          tone={pending ? 'primary' : 'danger'}
          onConfirm={() => question?.answer(true)}
        />
      </DraftContext>
    </BackContext>
  )
}
