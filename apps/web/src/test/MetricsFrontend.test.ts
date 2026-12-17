import { afterEach, describe, expect, it, vi } from 'vitest'
import { startFrontendMetrics } from '../lib/metricsFrontend'
let stop: (() => void) | undefined
afterEach(() => { stop?.(); stop = undefined; vi.useRealTimers(); vi.unstubAllGlobals() })
describe('minimal frontend error observations', () => {
  it('sends only the fixed kind, locally throttles and removes listeners', async () => {
    vi.useFakeTimers(); const fetch = vi.fn(async () => new Response(null, { status: 204 })); vi.stubGlobal('fetch', fetch)
    stop = startFrontendMetrics()
    window.dispatchEvent(new ErrorEvent('error', { message: 'secret payload', filename: 'https://sensitive.invalid', error: new Error('private stack') }))
    await vi.advanceTimersByTimeAsync(1)
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch.mock.calls[0]).toEqual(['/api/v1/metrics/frontend-error', expect.objectContaining({ credentials: 'include', body: '{"kind":"runtime"}' })])
    window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1); expect(fetch).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1000); window.dispatchEvent(new Event('unhandledrejection')); await vi.advanceTimersByTimeAsync(1)
    expect(fetch).toHaveBeenCalledTimes(2)
    stop(); window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1000); expect(fetch).toHaveBeenCalledTimes(2)
  })
  it('backs off after 429 without recursive errors or a request storm', async () => {
    vi.useFakeTimers(); const fetch = vi.fn(async () => new Response('{"detail":"limited"}', { status: 429 })); vi.stubGlobal('fetch', fetch)
    stop = startFrontendMetrics(); window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1)
    for (let i = 0; i < 20; i++) { await vi.advanceTimersByTimeAsync(1000); window.dispatchEvent(new Event('error')) }
    expect(fetch).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(60_000); window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1)
    expect(fetch).toHaveBeenCalledTimes(2)
  })
  it('swallows network failures and limits attempts to five per minute', async () => {
    vi.useFakeTimers(); const fetch = vi.fn(async () => { throw new Error('offline') }); vi.stubGlobal('fetch', fetch)
    stop = startFrontendMetrics()
    for (let i = 0; i < 8; i++) { window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1000) }
    expect(fetch).toHaveBeenCalledTimes(1)
    stop(); fetch.mockReset().mockResolvedValue(new Response(null, { status: 204 }) as never); stop = startFrontendMetrics()
    for (let i = 0; i < 8; i++) { window.dispatchEvent(new Event('error')); await vi.advanceTimersByTimeAsync(1001) }
    expect(fetch).toHaveBeenCalledTimes(5)
  })
})
