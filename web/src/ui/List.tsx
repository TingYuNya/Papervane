import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Icon, Tile, type IconName, type Tone } from './Icon'

export function Group({ title, note, action, children, label }: { title?: string; note?: ReactNode; action?: ReactNode; children: ReactNode; label?: string }) {
  return (
    <section className="group" aria-label={title ? undefined : label}>
      {title && (
        <div className="group-head">
          <h2>{title}</h2>
          {action}
        </div>
      )}
      <div className="card">{children}</div>
      {note && <p className="group-note">{note}</p>}
    </section>
  )
}

interface RowProps {
  icon?: IconName
  tone?: Tone
  lead?: ReactNode
  title: ReactNode
  note?: ReactNode
  value?: ReactNode
  end?: ReactNode
  to?: string
  onClick?: () => void
  danger?: boolean
  disabled?: boolean
  current?: boolean
}

export function Row({ icon, tone, lead, title, note, value, end, to, onClick, danger, disabled, current }: RowProps) {
  const body = (
    <>
      {lead ?? (icon && <Tile icon={icon} tone={tone} size={36} />)}
      <span className="row-text">
        <span className="row-title">{title}</span>
        {note && <span className="row-note">{note}</span>}
      </span>
      {value !== undefined && value !== null && <span className="row-value">{value}</span>}
      {end}
      {(to || onClick) && !end && !danger && <Icon name="next" size={18} className="row-next" />}
    </>
  )
  const props = { className: 'row', 'data-danger': danger || undefined, 'data-current': current || undefined }
  if (to) {
    return (
      <Link {...props} to={to}>
        {body}
      </Link>
    )
  }
  if (onClick) {
    return (
      <button {...props} type="button" onClick={onClick} disabled={disabled}>
        {body}
      </button>
    )
  }
  return <div {...props}>{body}</div>
}

/** 名称与数值成对排列的资料行。 */
export function Facts({ items }: { items: readonly (readonly [string, ReactNode] | false | null | undefined)[] }) {
  return (
    <dl className="facts">
      {items.map(
        (item) =>
          item && (
            <div key={item[0]}>
              <dt>{item[0]}</dt>
              <dd>{item[1]}</dd>
            </div>
          ),
      )}
    </dl>
  )
}
