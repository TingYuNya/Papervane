import { useSyncExternalStore } from 'react'

const WIDE = '(min-width: 1024px)'

export function prefersCalm() {
  return window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true
}

function subscribe(notify: () => void) {
  const query = window.matchMedia?.(WIDE)
  query?.addEventListener?.('change', notify)
  return () => query?.removeEventListener?.('change', notify)
}

/** 宽屏改为侧栏加双栏。 */
export function useWide() {
  return useSyncExternalStore(subscribe, () => window.matchMedia?.(WIDE).matches === true)
}
