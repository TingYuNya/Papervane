import { createContext, use, useCallback, useEffect, useState, type ReactNode } from 'react'
import { Icon } from './Icon'

const ToastContext = createContext<(text: string) => void>(() => {})

export function useToast() {
  return use(ToastContext)
}

/** 顶部轻提示，一次一条，点一下提前收起。 */
export function ToastHost({ children }: { children: ReactNode }) {
  const [item, setItem] = useState<{ id: number; text: string; leaving: boolean } | null>(null)
  const show = useCallback((text: string) => setItem((previous) => ({ id: (previous?.id ?? 0) + 1, text, leaving: false })), [])
  const dismiss = () => setItem((current) => current && { ...current, leaving: true })
  const { id, text, leaving } = item ?? {}
  useEffect(() => {
    if (!text) return
    const timer = window.setTimeout(leaving ? () => setItem(null) : dismiss, leaving ? 180 : Math.min(7000, 2200 + text.length * 70))
    return () => window.clearTimeout(timer)
  }, [id, leaving, text])
  return (
    <ToastContext value={show}>
      {children}
      <div className="toast-area" role="status">
        {item && (
          <button key={item.id} type="button" className="toast glass" data-leaving={item.leaving || undefined} onClick={dismiss}>
            <Icon name="done" size={20} tint="var(--matcha-2)" />
            {item.text}
            <span className="sr">，点按关闭</span>
          </button>
        )}
      </div>
    </ToastContext>
  )
}
