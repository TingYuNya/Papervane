import { ApiError, reportFrontendError } from './api'

export function startFrontendMetrics() {
  let active = true
  let inFlight = false
  let nextAllowedAt = 0
  let windowStart = Date.now()
  let count = 0
  function report(kind: 'runtime' | 'unhandled_rejection') {
    const now = Date.now()
    if (now - windowStart >= 60_000) { windowStart = now; count = 0 }
    if (!active || inFlight || now < nextAllowedAt || count >= 5) return
    count += 1
    inFlight = true
    nextAllowedAt = now + 1_000
    void reportFrontendError(kind).catch((reason: unknown) => {
      nextAllowedAt = Date.now() + (reason instanceof ApiError && reason.status === 429 ? 60_000 : 10_000)
    }).finally(() => { inFlight = false })
  }
  const runtime = () => report('runtime')
  const rejection = () => report('unhandled_rejection')
  window.addEventListener('error', runtime)
  window.addEventListener('unhandledrejection', rejection)
  return () => {
    active = false
    window.removeEventListener('error', runtime)
    window.removeEventListener('unhandledrejection', rejection)
  }
}
