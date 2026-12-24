import { createContext, use, useCallback, useEffect, useId } from 'react'

export interface DraftState {
  dirty: boolean
  pending: boolean
}

export interface DraftGuard {
  register: (id: string, state: DraftState | null) => void
  clean: () => boolean
}

export const DraftContext = createContext<DraftGuard | null>(null)

/** 登记没保存的修改和进行中的操作，离开页面前会先询问。返回的函数用于保存成功后解除登记。 */
export function useDraft(dirty: boolean, pending = false) {
  const guard = use(DraftContext)
  const id = useId()
  useEffect(() => {
    guard?.register(id, { dirty, pending })
    return () => guard?.register(id, null)
  }, [guard, id, dirty, pending])
  return useCallback(() => guard?.register(id, null), [guard, id])
}
