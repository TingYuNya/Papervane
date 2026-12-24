import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { openExternal } from '../app/telegram'
import { Icon, type IconName } from './Icon'

type Kind = 'primary' | 'soft' | 'danger' | 'plain'

type ButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'children'> & {
  children: ReactNode
  kind?: Kind
  icon?: IconName
  busy?: boolean
  small?: boolean
}

export function Dots() {
  return (
    <span className="dots" aria-hidden="true">
      <i />
      <i />
      <i />
    </span>
  )
}

/** 按钮只用平涂纯色，没有高光、描边光或渐变。忙碌时保留原文字宽度。 */
export function Button({ children, kind = 'primary', icon, busy = false, small = false, type = 'button', disabled, className, ...rest }: ButtonProps) {
  return (
    <button {...rest} type={type} className={`btn ${className ?? ''}`} data-kind={kind} data-small={small || undefined} disabled={disabled || busy} aria-busy={busy || undefined}>
      <span className="btn-in">
        {icon && <Icon name={icon} size={small ? 18 : 20} />}
        {children}
      </span>
      {busy && <Dots />}
    </button>
  )
}

export function LinkButton({ to, children, kind = 'primary', icon, small = false, replace }: { to: string; children: ReactNode; kind?: Kind; icon?: IconName; small?: boolean; replace?: boolean }) {
  return (
    <Link to={to} replace={replace} className="btn" data-kind={kind} data-small={small || undefined}>
      <span className="btn-in">
        {icon && <Icon name={icon} size={small ? 18 : 20} />}
        {children}
      </span>
    </Link>
  )
}

/** 外链。小程序内交给 Telegram 打开，返回后仍停在当前页面。 */
export function OutLink({ href, children, className = 'btn', kind = 'soft', icon = 'external', small = false }: { href: string; children: ReactNode; className?: string; kind?: Kind; icon?: IconName | null; small?: boolean }) {
  return (
    <a
      className={className}
      data-kind={kind}
      data-small={small || undefined}
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      onClick={(event) => {
        if (openExternal(href)) event.preventDefault()
      }}
    >
      <span className="btn-in">
        {icon && <Icon name={icon} size={small ? 18 : 20} />}
        {children}
      </span>
    </a>
  )
}

/** 玻璃圆钮，只用在导航层。 */
export function Orb({ icon, label, onClick, to, busy, disabled }: { icon: IconName; label: string; onClick?: () => void; to?: string; busy?: boolean; disabled?: boolean }) {
  const body = <Icon name={icon} size={23} className={busy ? 'turning' : undefined} />
  return to ? (
    <Link className="orb glass" to={to} aria-label={label}>
      {body}
    </Link>
  ) : (
    <button className="orb glass" type="button" aria-label={label} onClick={onClick} disabled={disabled || busy}>
      {body}
    </button>
  )
}
