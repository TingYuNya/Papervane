import { Icon, type IconName } from './Icon'
import type { CSSProperties, ReactNode } from 'react'

export type StatusTone = 'success' | 'warning' | 'danger' | 'neutral' | 'info'
export type StatusVariant = 'pill' | 'dot'

export type StatusBadgeProps = {
  children: ReactNode
  tone?: StatusTone
  variant?: StatusVariant
  /** Subtle reduced-motion-safe pulse indicator for active processing/sending states. */
  pulse?: boolean
  className?: string
  title?: string
}

const statusIcons: Record<StatusTone, IconName> = {
  success: 'check',
  warning: 'warning',
  danger: 'review',
  neutral: 'neutral',
  info: 'info',
}

const dotToneColors: Record<StatusTone, string> = {
  success: 'var(--ok, #1e7e34)',
  warning: 'var(--warn, #b25b00)',
  danger: 'var(--danger, #c9342b)',
  info: 'var(--ink, #1d1d1f)',
  neutral: 'var(--ink-3, #86868b)',
}

const quietNeutralPillStyle: CSSProperties = {
  color: 'color-mix(in srgb, var(--ink, #1d1d1f) 76%, transparent)',
  background: 'var(--fill, rgba(29, 29, 31, 0.05))',
}

const pillToneStyles: Record<StatusTone, CSSProperties> = {
  success: quietNeutralPillStyle,
  info: quietNeutralPillStyle,
  neutral: quietNeutralPillStyle,
  warning: {
    color: 'var(--warn, #b25b00)',
    background: 'var(--warn-soft, rgba(178, 91, 0, 0.1))',
  },
  danger: {
    color: 'var(--danger, #c9342b)',
    background: 'var(--danger-soft, rgba(201, 52, 43, 0.1))',
  },
}

const dotSizeStyle: CSSProperties = {
  width: 6,
  height: 6,
}

const dotLabelStyle: CSSProperties = {
  color: 'var(--ink-2)',
}

export function StatusBadge({
  children,
  tone = 'neutral',
  variant = 'pill',
  pulse = false,
  className,
  title,
}: StatusBadgeProps) {
  const classes = [
    'status-badge',
    variant === 'dot' ? 'status-badge-dot' : 'status-badge-pill',
    `status-${tone}`,
    pulse ? 'status-badge-pulse' : '',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ')

  if (variant === 'dot') {
    return (
      <span
        className={classes}
        data-tone={tone}
        data-variant="dot"
        data-pulse={pulse ? 'true' : undefined}
        title={title}
        style={{ background: 'transparent', color: dotToneColors[tone] }}
      >
        <span
          className={pulse ? 'status-dot status-dot-pulse' : 'status-dot'}
          style={dotSizeStyle}
          aria-hidden="true"
        />
        <span className="status-badge-label" style={dotLabelStyle}>
          {children}
        </span>
      </span>
    )
  }

  return (
    <span
      className={classes}
      data-tone={tone}
      data-variant="pill"
      data-pulse={pulse ? 'true' : undefined}
      title={title}
      style={pillToneStyles[tone]}
    >
      <Icon name={statusIcons[tone]} size={14} weight="bold" className="status-badge-icon" />
      <span className="status-badge-label">{children}</span>
    </span>
  )
}
