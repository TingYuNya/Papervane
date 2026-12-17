import { Icon, type IconName } from './Icon'
import type { ReactNode } from 'react'

export type ResourceLoadingProps = {
  label?: string
  /** Number of neutral skeleton pulse lines (defaults to 3; pass 0 for spinner-only). */
  lines?: number
  className?: string
}

export function ResourceLoading({
  label = '正在加载数据…',
  lines = 3,
  className,
}: ResourceLoadingProps) {
  const lineCount = Math.max(0, Math.min(lines, 6))

  return (
    <section
      className={
        className
          ? `glass-panel resource-state resource-state-loading ${className}`
          : 'glass-panel resource-state resource-state-loading'
      }
      aria-live="polite"
      aria-busy="true"
    >
      <div className="resource-loading-header">
        <span className="resource-loading-spinner" aria-hidden="true">
          <Icon name="loading" motion="spin" size={18} />
        </span>
        <p className="resource-loading-label">{label}</p>
      </div>
      {lineCount > 0 && (
        <div className="resource-skeleton" aria-hidden="true">
          {Array.from({ length: lineCount }, (_, index) => (
            <span
              key={index}
              className="resource-skeleton-line"
              data-line={index === 0 ? 'wide' : index === lineCount - 1 ? 'short' : 'medium'}
            />
          ))}
        </div>
      )}
    </section>
  )
}

export type ResourceErrorProps = {
  title?: string
  message: string
  retry: () => void
  retryLabel?: string
  className?: string
}

export function ResourceError({
  title,
  message,
  retry,
  retryLabel = '重新加载',
  className,
}: ResourceErrorProps) {
  return (
    <section
      className={
        className
          ? `resource-state resource-state-error ${className}`
          : 'resource-state resource-state-error'
      }
      role="alert"
      data-tone="danger"
    >
      <span className="resource-state-icon error" data-tone="danger" aria-hidden="true">
        <Icon name="review" size={22} color="error" />
      </span>
      <div className="resource-state-body">
        {title && title.trim().length > 0 && <h2>{title}</h2>}
        <p className="resource-state-message">{message}</p>
      </div>
      <div className="resource-state-actions">
        <button className="btn btn-secondary resource-state-retry" type="button" onClick={retry}>
          <Icon name="refresh" size={16} />
          <span>{retryLabel}</span>
        </button>
      </div>
    </section>
  )
}

export type ResourceEmptyProps = {
  title: string
  description?: string
  action?: ReactNode
  icon?: IconName
  className?: string
}

export function ResourceEmpty({
  title,
  description,
  action,
  icon = 'empty',
  className,
}: ResourceEmptyProps) {
  return (
    <section
      className={
        className
          ? `resource-state resource-state-empty ${className}`
          : 'resource-state resource-state-empty'
      }
    >
      <span className="resource-state-icon empty" aria-hidden="true">
        <Icon name={icon} size={24} />
      </span>
      <div className="resource-state-body">
        <h2>{title}</h2>
        {description && description.trim().length > 0 && (
          <p className="resource-state-message">{description}</p>
        )}
      </div>
      {action && <div className="resource-state-actions">{action}</div>}
    </section>
  )
}
