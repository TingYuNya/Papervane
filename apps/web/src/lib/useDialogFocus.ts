import { type RefObject, useEffect, useRef } from 'react'

export interface UseDialogFocusOptions {
  /** Lock `#root` with `inert = true` while a portaled dialog is open. Defaults to `true`. */
  inertRoot?: boolean
  /** Prevent Escape key dismissal (e.g. while an irreversible mutation is in flight). */
  preventDismiss?: boolean
}

const focusableSelector = [
  'details > summary:first-of-type',
  'button:not([disabled])',
  'a[href]',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

const activeDialogs: HTMLElement[] = []

let overflowLockCount = 0
let savedBodyOverflow: string | null = null
let savedBodyOverscroll: string | null = null

let rootInertLockCount = 0

function acquireBodyScrollLock(): () => void {
  if (overflowLockCount === 0) {
    savedBodyOverflow = document.body.style.overflow
    savedBodyOverscroll = document.body.style.overscrollBehavior
    document.body.style.overflow = 'hidden'
    document.body.style.overscrollBehavior = 'none'
  }
  overflowLockCount += 1

  let released = false
  return () => {
    if (released) return
    released = true
    overflowLockCount = Math.max(0, overflowLockCount - 1)
    if (overflowLockCount === 0) {
      document.body.style.overflow = savedBodyOverflow ?? ''
      document.body.style.overscrollBehavior = savedBodyOverscroll ?? ''
      savedBodyOverflow = null
      savedBodyOverscroll = null
    }
  }
}

function acquireRootInert(container: HTMLElement): () => void {
  const root = document.getElementById('root')
  // Only inert #root when the dialog is portaled outside #root;
  // otherwise making #root inert would inert the dialog itself.
  if (!root || root.contains(container)) return () => {}

  rootInertLockCount += 1
  root.inert = true

  let released = false
  return () => {
    if (released) return
    released = true
    rootInertLockCount = Math.max(0, rootInertLockCount - 1)
    const currentRoot = document.getElementById('root')
    if (!currentRoot) return
    currentRoot.inert = rootInertLockCount > 0
  }
}

function isHiddenOrInert(element: HTMLElement): boolean {
  if (
    element.hasAttribute('hidden') ||
    element.getAttribute('aria-hidden') === 'true' ||
    element.closest('[hidden], [inert]') !== null
  ) {
    return true
  }
  let current: HTMLElement | null = element
  while (current) {
    if (current.inert) return true
    if (current instanceof HTMLDetailsElement && !current.open &&
      !current.querySelector(':scope > summary')?.contains(element)) return true
    current = current.parentElement
  }
  return false
}

function isElementFocusable(element: HTMLElement): boolean {
  return !element.matches(':disabled, [tabindex="-1"], [type="hidden"]') && !isHiddenOrInert(element)
}

export function useDialogFocus(
  open: boolean,
  containerRef: RefObject<HTMLElement | null>,
  onClose: () => void,
  returnFocusRef?: RefObject<HTMLElement | null>,
  options?: UseDialogFocusOptions,
) {
  const inertRoot = options?.inertRoot ?? true
  const preventDismiss = options?.preventDismiss ?? false

  const closeRef = useRef(onClose)
  const preventDismissRef = useRef(preventDismiss)

  useEffect(() => {
    closeRef.current = onClose
  }, [onClose])

  useEffect(() => {
    preventDismissRef.current = preventDismiss
  }, [preventDismiss])

  useEffect(() => {
    if (!open) return

    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const currentContainer = containerRef.current
    if (!currentContainer) return
    const container: HTMLElement = currentContainer

    const releaseScrollLock = acquireBodyScrollLock()
    const releaseRootInert = inertRoot ? acquireRootInert(container) : () => {}
    activeDialogs.push(container)

    const returnFocusTarget = returnFocusRef?.current ?? previousFocus

    const autoFocusTarget = Array.from(container.querySelectorAll<HTMLElement>('[data-autofocus]')).find(isElementFocusable)
    const initialFocus = autoFocusTarget ?? container
    initialFocus.focus()

    function handleKeyDown(event: KeyboardEvent) {
      if (activeDialogs.at(-1) !== container) return

      if (event.key === 'Escape') {
        event.preventDefault()
        if (!preventDismissRef.current) closeRef.current()
        return
      }

      if (event.key !== 'Tab') return
      const focusable = Array.from(container.querySelectorAll<HTMLElement>(focusableSelector)).filter(isElementFocusable)

      if (focusable.length === 0) {
        event.preventDefault()
        container.focus()
        return
      }

      const first = focusable[0]
      const last = focusable.at(-1)
      if (!first || !last) return

      const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null
      const activeIndex = activeElement ? focusable.indexOf(activeElement) : -1
      event.preventDefault()
      if (activeIndex === -1) {
        ;(event.shiftKey ? last : first).focus()
      } else {
        const nextIndex = (activeIndex + (event.shiftKey ? -1 : 1) + focusable.length) % focusable.length
        focusable[nextIndex]?.focus()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('keydown', handleKeyDown)
      const stackIndex = activeDialogs.lastIndexOf(container)
      if (stackIndex !== -1) activeDialogs.splice(stackIndex, 1)
      releaseScrollLock()
      releaseRootInert()
      if (returnFocusTarget?.isConnected) returnFocusTarget.focus()
    }
  }, [containerRef, inertRoot, open, returnFocusRef])
}
