import type { ReactNode } from 'react'

export type PageHeaderProps = {
  /** @deprecated Omitted in the Apple Purity layout; kept optional for caller compatibility. */
  eyebrow?: string
  title: string
  description?: ReactNode
  actions?: ReactNode
  className?: string
}

export function PageHeader({
  title,
  description,
  actions,
  className,
}: PageHeaderProps) {
  const hasDescription =
    typeof description === 'string' ? description.trim().length > 0 : Boolean(description)

  return (
    <header
      className={className ? `page-header ${className}` : 'page-header'}
      data-has-actions={actions ? 'true' : undefined}
    >
      <div className="page-header-copy">
        <h1>{title}</h1>
        {hasDescription && <p className="page-description">{description}</p>}
      </div>
      {actions && <div className="header-actions">{actions}</div>}
    </header>
  )
}
