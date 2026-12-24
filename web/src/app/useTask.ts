import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../lib/api'
import { useDraft } from '../lib/unsavedChanges'
import { refreshAll } from './data'
import { haptic } from './telegram'

/** 服务端错误或断线时，写操作可能已经生效，不能直接重试。 */
export function isUnknown(reason: unknown) {
  return !(reason instanceof ApiError) || reason.status >= 500
}

export function isDenied(reason: unknown) {
  return reason instanceof ApiError && [401, 403, 404].includes(reason.status)
}

export function textOf(reason: unknown, fallback = '操作失败，请重试') {
  return reason instanceof Error && reason.message ? reason.message : fallback
}

/** 写操作统一入口：防连点、忙碌态、错误文案，以及「结果未知」锁定。 */
export function useTask() {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [unknown, setUnknown] = useState(false)
  const lock = useRef(false)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  const release = useDraft(false, busy !== '')

  const run = useCallback(
    async <T,>(
      name: string,
      work: () => Promise<T>,
      options: { done?: (value: T) => void; fail?: (reason: unknown) => string | void; reads?: boolean } = {},
    ) => {
      if (lock.current) return
      lock.current = true
      setBusy(name)
      setError('')
      try {
        const value = await work()
        if (!alive.current) return
        if (!options.reads) haptic.done()
        setUnknown(false)
        // 已经有结果，接下来的跳转不必再问「还在处理」。
        release()
        if (!options.reads) void refreshAll()
        options.done?.(value)
      } catch (reason) {
        if (!alive.current) return
        haptic.fail()
        if (!options.reads && isUnknown(reason)) setUnknown(true)
        setError(options.fail?.(reason) || textOf(reason))
      } finally {
        lock.current = false
        if (alive.current) setBusy('')
      }
    },
    [release],
  )
  const reset = useCallback(() => {
    setError('')
    setUnknown(false)
  }, [])
  return { busy, error, unknown, run, reset, setError }
}
