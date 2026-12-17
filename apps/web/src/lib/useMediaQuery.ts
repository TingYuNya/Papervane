import { useCallback, useSyncExternalStore } from 'react'

export const MEDIA_QUERIES = {
  mobile: '(max-width: 760px)',
  tablet: '(max-width: 1024px)',
  narrowDetail: '(max-width: 1100px)',
  reducedMotion: '(prefers-reduced-motion: reduce)',
} as const

export type MediaQueryKey = keyof typeof MEDIA_QUERIES

function getMediaQueryMatches(query: string): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false
  }
  return Boolean(window.matchMedia(query)?.matches)
}

function getServerSnapshot(): boolean {
  return false
}

export function useMediaQuery(query: string): boolean {
  const subscribe = useCallback(
    (onStoreChange: () => void) => {
      if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
        return () => {}
      }
      const mediaQuery = window.matchMedia(query)
      if (!mediaQuery) return () => {}

      if (typeof mediaQuery.addEventListener === 'function') {
        mediaQuery.addEventListener('change', onStoreChange)
        return () => mediaQuery.removeEventListener('change', onStoreChange)
      }

      if (typeof mediaQuery.addListener === 'function') {
        mediaQuery.addListener(onStoreChange)
        return () => mediaQuery.removeListener(onStoreChange)
      }

      return () => {}
    },
    [query],
  )

  const getSnapshot = useCallback(() => getMediaQueryMatches(query), [query])

  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot)
}

export function useIsMobile(): boolean {
  return useMediaQuery(MEDIA_QUERIES.mobile)
}

export function usePrefersReducedMotion(): boolean {
  return useMediaQuery(MEDIA_QUERIES.reducedMotion)
}
