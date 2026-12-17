import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { useBeforeUnload, useBlocker } from 'react-router-dom'
import {
  confirmDiscard,
  getUnsavedChangesCopy,
  UnsavedChangesContext,
  type DraftState,
} from '../lib/unsavedChanges'
import { useDialogFocus } from '../lib/useDialogFocus'

interface PendingConfirmRequest {
  state: DraftState
  release: boolean
  resolve: (confirmed: boolean) => void
}

function summarizeDrafts(drafts: Map<string, DraftState>): DraftState {
  let dirty = false
  let pending = false
  for (const item of drafts.values()) {
    if (item.dirty) dirty = true
    if (item.pending) pending = true
    if (dirty && pending) break
  }
  return { dirty, pending }
}

export function UnsavedChangesProvider({ children }: { children: ReactNode }) {
  const drafts = useRef(new Map<string, DraftState>())
  const [draftSummary, setDraftSummary] = useState<DraftState>({ dirty: false, pending: false })
  const [pendingRequest, setPendingRequest] = useState<PendingConfirmRequest | null>(null)
  const pendingResolverRef = useRef<((confirmed: boolean) => void) | null>(null)
  const dialogRef = useRef<HTMLElement>(null)
  const titleId = useId()
  const descId = useId()

  const syncSummary = useCallback(() => {
    const next = summarizeDrafts(drafts.current)
    setDraftSummary((current) =>
      current.dirty === next.dirty && current.pending === next.pending ? current : next,
    )
  }, [])

  const getDraftState = useCallback(() => summarizeDrafts(drafts.current), [])

  const register = useCallback(
    (id: string, draft: DraftState | null) => {
      if (draft) drafts.current.set(id, draft)
      else drafts.current.delete(id)
      syncSummary()
    },
    [syncSummary],
  )

  const confirmLeave = useCallback(
    (release = false) => {
      if (!confirmDiscard(getDraftState())) return false
      if (release) {
        drafts.current.clear()
        syncSummary()
      }
      return true
    },
    [getDraftState, syncSummary],
  )

  const requestConfirmLeave = useCallback(
    (release = false, overrideState?: DraftState) => {
      const targetState = overrideState ?? getDraftState()
      if (!targetState.dirty && !targetState.pending) {
        if (release) {
          drafts.current.clear()
          syncSummary()
        }
        return Promise.resolve(true)
      }
      return new Promise<boolean>((resolve) => {
        pendingResolverRef.current?.(false)
        pendingResolverRef.current = resolve
        setPendingRequest({ state: targetState, release, resolve })
      })
    },
    [getDraftState, syncSummary],
  )

  useEffect(() => {
    return () => {
      pendingResolverRef.current?.(false)
      pendingResolverRef.current = null
    }
  }, [])

  const blocker = useBlocker(
    useCallback(
      ({ currentLocation, nextLocation }) => {
        const draft = getDraftState()
        return (
          (draft.dirty || draft.pending) &&
          (currentLocation.pathname !== nextLocation.pathname ||
            currentLocation.search !== nextLocation.search)
        )
      },
      [getDraftState],
    ),
  )

  useBeforeUnload(
    useCallback(
      (event) => {
        const draft = getDraftState()
        if (draft.dirty || draft.pending) {
          event.preventDefault()
          event.returnValue = ''
        }
      },
      [getDraftState],
    ),
  )

  const dialogOpen = blocker.state === 'blocked' || pendingRequest !== null

  const handleCancel = useCallback(() => {
    if (pendingRequest) {
      pendingResolverRef.current = null
      pendingRequest.resolve(false)
      setPendingRequest(null)
      return
    }
    if (blocker.state === 'blocked') {
      blocker.reset()
    }
  }, [blocker, pendingRequest])

  const handleConfirm = useCallback(() => {
    if (pendingRequest) {
      if (pendingRequest.release) {
        drafts.current.clear()
        syncSummary()
      }
      pendingResolverRef.current = null
      pendingRequest.resolve(true)
      setPendingRequest(null)
      return
    }
    if (blocker.state === 'blocked') {
      blocker.proceed()
    }
  }, [blocker, pendingRequest, syncSummary])

  useDialogFocus(dialogOpen, dialogRef, handleCancel)

  const activeDraftState = pendingRequest ? pendingRequest.state : draftSummary
  const copy = getUnsavedChangesCopy(activeDraftState)

  const context = useMemo(
    () => ({ register, confirmLeave, requestConfirmLeave }),
    [register, confirmLeave, requestConfirmLeave],
  )

  return (
    <UnsavedChangesContext value={context}>
      {children}
      {dialogOpen &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            className="modal-backdrop"
            onMouseDown={(event) => {
              if (event.target === event.currentTarget) handleCancel()
            }}
          >
            <section
              ref={dialogRef}
              className="modal unsaved-changes-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby={titleId}
              aria-describedby={descId}
              tabIndex={-1}
            >
              <div className="modal-title">
                <h2 id={titleId}>{copy.title}</h2>
              </div>
              <p id={descId}>{copy.description}</p>
              <div className="modal-actions">
                <button
                  className="btn btn-secondary"
                  type="button"
                  data-autofocus
                  onClick={handleCancel}
                >
                  {copy.cancelLabel}
                </button>
                <button
                  className="btn btn-danger"
                  type="button"
                  onClick={handleConfirm}
                >
                  {copy.confirmLabel}
                </button>
              </div>
            </section>
          </div>,
          document.body,
        )}
    </UnsavedChangesContext>
  )
}
