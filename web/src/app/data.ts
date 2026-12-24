import { useCallback, useEffect, useRef, useSyncExternalStore } from 'react'

interface Entry {
  data?: unknown
  error?: string
  loading: boolean
  ticket: number
}

const entries = new Map<string, Entry>()
const listeners = new Map<string, Set<() => void>>()
/** 正在显示的数据各自的读取方法。 */
const readers = new Map<string, Set<() => Promise<boolean>>>()
const empty: Entry = { loading: true, ticket: 0 }

function put(key: string, next: Partial<Entry>) {
  entries.set(key, { ...(entries.get(key) ?? empty), ...next })
  listeners.get(key)?.forEach((notify) => notify())
}

/** 退出登录或换账号时清空，避免上一个账号的数据留在内存。 */
export function clearData() {
  entries.clear()
  listeners.forEach((set) => set.forEach((notify) => notify()))
}

/** 改动成功后，把正在显示的数据都更新一遍。 */
export async function refreshAll() {
  await Promise.all([...readers.values()].map((set) => [...set][0]?.()))
}

const messageOf = (reason: unknown) => (reason instanceof Error ? reason.message : '读取失败，请重试')

export interface Live<T> {
  data: T | undefined
  error: string
  loading: boolean
  refresh: () => Promise<boolean>
  update: (change: (current: T) => T) => void
}

/** 先显示已有数据，再在后台更新。同一份数据在各页面间共享。 */
export function useLive<T>(key: string | null, load: () => Promise<T>, every = 0): Live<T> {
  const latest = useRef(load)
  useEffect(() => {
    latest.current = load
  })
  const subscribe = useCallback(
    (notify: () => void) => {
      if (!key) return () => {}
      const set = listeners.get(key) ?? new Set()
      listeners.set(key, set)
      set.add(notify)
      return () => {
        set.delete(notify)
      }
    },
    [key],
  )
  const entry = useSyncExternalStore(subscribe, () => (key ? (entries.get(key) ?? empty) : empty))

  const refresh = useCallback(async () => {
    if (!key) return false
    const ticket = (entries.get(key)?.ticket ?? 0) + 1
    put(key, { loading: true, ticket })
    try {
      const data = await latest.current()
      if (entries.get(key)?.ticket !== ticket) return false
      put(key, { data, error: '', loading: false })
      return true
    } catch (reason) {
      if (entries.get(key)?.ticket === ticket) put(key, { error: messageOf(reason), loading: false })
      return false
    }
  }, [key])

  useEffect(() => {
    void refresh()
    if (!key) return
    const set = readers.get(key) ?? new Set()
    readers.set(key, set)
    set.add(refresh)
    return () => {
      set.delete(refresh)
    }
  }, [key, refresh])

  useEffect(() => {
    if (!key) return
    const whenVisible = () => {
      if (document.visibilityState === 'visible') void refresh()
    }
    document.addEventListener('visibilitychange', whenVisible)
    const timer = every ? window.setInterval(whenVisible, every) : 0
    return () => {
      document.removeEventListener('visibilitychange', whenVisible)
      if (timer) window.clearInterval(timer)
    }
  }, [every, key, refresh])

  const update = useCallback(
    (change: (current: T) => T) => {
      const present = key ? entries.get(key) : undefined
      // 本地写入后让进行中的旧读取作废。
      if (key && present?.data !== undefined) put(key, { data: change(present.data as T), loading: false, ticket: present.ticket + 1 })
    },
    [key],
  )

  return { data: entry.data as T | undefined, error: entry.error ?? '', loading: entry.loading, refresh, update }
}
