import '@testing-library/jest-dom/vitest'
import { cleanup, configure } from '@testing-library/react'
import { MotionGlobalConfig } from 'motion/react'
import { afterEach, beforeEach, vi } from 'vitest'

MotionGlobalConfig.skipAnimations = true
// Lazy-loaded pages may take longer than one second on shared CI runners.
// Explicit performance assertions and the app's own timeouts are unchanged.
configure({ asyncUtilTimeout: 5000 })

// Node can expose its own unconfigured localStorage ahead of jsdom's window.
// Keep the browser storage assertions pointed at the isolated jsdom instance.
const browser = (globalThis as typeof globalThis & { jsdom?: { window: Window } }).jsdom?.window
if (browser && window !== browser) {
  Object.defineProperty(window, 'localStorage', {
    configurable: true,
    get: () => browser.localStorage,
  })
}

class ResizeObserverPolyfill implements ResizeObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

class PointerEventPolyfill extends MouseEvent implements PointerEvent {
  readonly altitudeAngle: number
  readonly azimuthAngle: number
  readonly height: number
  readonly isPrimary: boolean
  readonly persistentDeviceId: number
  readonly pointerId: number
  readonly pointerType: string
  readonly pressure: number
  readonly tangentialPressure: number
  readonly tiltX: number
  readonly tiltY: number
  readonly twist: number
  readonly width: number

  constructor(type: string, params: PointerEventInit = {}) {
    super(type, params)
    this.altitudeAngle = params.altitudeAngle ?? Math.PI / 2
    this.azimuthAngle = params.azimuthAngle ?? 0
    this.height = params.height ?? 1
    this.isPrimary = params.isPrimary ?? false
    this.persistentDeviceId = 0
    this.pointerId = params.pointerId ?? 0
    this.pointerType = params.pointerType ?? ''
    this.pressure = params.pressure ?? 0
    this.tangentialPressure = params.tangentialPressure ?? 0
    this.tiltX = params.tiltX ?? 0
    this.tiltY = params.tiltY ?? 0
    this.twist = params.twist ?? 0
    this.width = params.width ?? 1
  }

  getCoalescedEvents(): PointerEvent[] {
    return []
  }

  getPredictedEvents(): PointerEvent[] {
    return []
  }
}

function createVisualViewportPolyfill(): VisualViewport {
  const target = new EventTarget()
  return {
    get width() {
      return window.innerWidth
    },
    get height() {
      return window.innerHeight
    },
    offsetLeft: 0,
    offsetTop: 0,
    pageLeft: 0,
    pageTop: 0,
    scale: 1,
    onresize: null,
    onscroll: null,
    addEventListener: target.addEventListener.bind(target),
    removeEventListener: target.removeEventListener.bind(target),
    dispatchEvent: target.dispatchEvent.bind(target),
  } as VisualViewport
}

if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = ResizeObserverPolyfill
}

if (typeof globalThis.PointerEvent === 'undefined') {
  globalThis.PointerEvent = PointerEventPolyfill
}

if (typeof window.visualViewport === 'undefined' || window.visualViewport === null) {
  Object.defineProperty(window, 'visualViewport', {
    configurable: true,
    value: createVisualViewportPolyfill(),
  })
}

if (typeof Element.prototype.scrollIntoView !== 'function') {
  Element.prototype.scrollIntoView = () => {}
}

if (typeof Element.prototype.setPointerCapture !== 'function') {
  Element.prototype.setPointerCapture = () => {}
}

if (typeof Element.prototype.releasePointerCapture !== 'function') {
  Element.prototype.releasePointerCapture = () => {}
}

if (typeof Element.prototype.hasPointerCapture !== 'function') {
  Element.prototype.hasPointerCapture = () => false
}

afterEach(() => cleanup())

beforeEach(() => {
  MotionGlobalConfig.skipAnimations = true

  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }),
  })
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({
      service: 'api',
      status: 'available',
      mode: 'demo',
      external_delivery: 'available',
    }),
  }))
})
