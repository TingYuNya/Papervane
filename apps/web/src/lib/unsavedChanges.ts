import { createContext, use, useCallback, useEffect, useId } from 'react'

export type DraftState = { dirty: boolean; pending: boolean }

export interface UnsavedChangesCopy {
  title: string
  description: string
  cancelLabel: string
  confirmLabel: string
}

export interface UnsavedChangesContextValue {
  register: (id: string, state: DraftState | null) => void
  confirmLeave: (release?: boolean) => boolean
  requestConfirmLeave?: (release?: boolean, overrideState?: DraftState) => Promise<boolean>
}

export const UnsavedChangesContext = createContext<UnsavedChangesContextValue | null>(null)

export function getUnsavedChangesCopy(state: DraftState): UnsavedChangesCopy {
  if (state.pending) {
    return {
      title: '操作仍在处理中，确定离开？',
      description: '离开不会取消请求，请稍后核对结果。',
      cancelLabel: '留在当前页',
      confirmLabel: '仍然离开',
    }
  }
  return {
    title: '放弃未保存的修改？',
    description: '尚未保存的更改将会丢失。',
    cancelLabel: '继续编辑',
    confirmLabel: '放弃修改',
  }
}

export function confirmDiscard(state: DraftState): boolean {
  if (!state.dirty && !state.pending) return true
  return window.confirm(
    state.pending
      ? '操作仍在处理中。离开不会取消请求，请稍后核对结果。确定离开吗？'
      : '有尚未保存的修改。确定放弃这些修改并离开吗？',
  )
}

export function useUnsavedChanges(dirty: boolean, pending = false) {
  const context = use(UnsavedChangesContext)
  const id = useId()

  useEffect(() => {
    context?.register(id, { dirty, pending })
    return () => context?.register(id, null)
  }, [context, id, dirty, pending])

  const markSaved = useCallback(() => context?.register(id, null), [context, id])

  const confirmClose = useCallback(() => {
    if (!confirmDiscard({ dirty, pending })) return false
    markSaved()
    return true
  }, [dirty, pending, markSaved])

  const requestDiscard = useCallback(async () => {
    if (!dirty && !pending) return true
    const confirmed = context?.requestConfirmLeave
      ? await context.requestConfirmLeave(false, { dirty, pending })
      : confirmDiscard({ dirty, pending })
    if (!confirmed) return false
    markSaved()
    return true
  }, [context, dirty, pending, markSaved])

  return { confirmDiscard: confirmClose, requestDiscard, markSaved }
}

export function useConfirmLeave(): (release?: boolean) => boolean {
  return use(UnsavedChangesContext)?.confirmLeave ?? (() => true)
}

export function useConfirmLeaveAsync(): (release?: boolean) => Promise<boolean> {
  const context = use(UnsavedChangesContext)
  return useCallback(
    async (release = false) => {
      if (context?.requestConfirmLeave) return context.requestConfirmLeave(release)
      if (context?.confirmLeave) return context.confirmLeave(release)
      return true
    },
    [context],
  )
}
