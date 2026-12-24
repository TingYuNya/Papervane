import { useId, type CSSProperties, type InputHTMLAttributes, type ReactNode } from 'react'
import { haptic } from '../app/telegram'
import { Icon, type IconName, type Tone } from './Icon'

export function Switch({ checked, onChange, label, disabled, busy }: { checked: boolean; onChange: (next: boolean) => void; label: string; disabled?: boolean; busy?: boolean }) {
  return (
    <button
      type="button"
      role="switch"
      className="switch"
      aria-checked={checked}
      aria-label={label}
      aria-busy={busy || undefined}
      disabled={disabled || busy}
      onClick={() => {
        haptic.tap()
        onChange(!checked)
      }}
    >
      <span className="switch-track">
        <span className="switch-thumb" />
      </span>
    </button>
  )
}

export function Segmented<T extends string>({ options, value, onChange, label, disabled }: { options: readonly { value: T; label: string }[]; value: T; onChange: (value: T) => void; label: string; disabled?: boolean }) {
  const index = Math.max(0, options.findIndex((option) => option.value === value))
  const name = useId()
  return (
    <div className="segmented" role="radiogroup" aria-label={label} style={{ '--n': options.length, '--i': index } as CSSProperties}>
      <span className="segmented-lens" aria-hidden="true" />
      {options.map((option) => (
        <label key={option.value} data-on={option.value === value || undefined}>
          <input
            type="radio"
            name={name}
            checked={option.value === value}
            disabled={disabled}
            onChange={() => {
              haptic.pick()
              onChange(option.value)
            }}
          />
          {option.label}
        </label>
      ))}
    </div>
  )
}

export interface Choice<T extends string> {
  value: T
  label: string
  count?: number
}

/** 横向筛选。选中项自动滚入可见范围。 */
export function Chips<T extends string>({ options, value, onChange, label }: { options: readonly Choice<T>[]; value: T; onChange: (value: T) => void; label: string }) {
  return (
    <div className="chips" role="group" aria-label={label}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          className="chip"
          aria-pressed={option.value === value}
          onClick={(event) => {
            haptic.pick()
            event.currentTarget.scrollIntoView?.({ inline: 'center', block: 'nearest', behavior: 'smooth' })
            onChange(option.value)
          }}
        >
          {option.label}
          {option.count ? <span className="count">{option.count}</span> : null}
        </button>
      ))}
    </div>
  )
}

/** 大块选项卡片，单选与多选共用。整块都能点。 */
export function Option({ type = 'checkbox', name, checked, onChange, disabled, lead, title, note }: { type?: 'checkbox' | 'radio'; name?: string; checked: boolean; onChange: (next: boolean) => void; disabled?: boolean; lead?: ReactNode; title: ReactNode; note?: ReactNode }) {
  return (
    <label className="option" data-on={checked || undefined} data-off={disabled || undefined}>
      <input
        type={type}
        name={name}
        checked={checked}
        disabled={disabled}
        onChange={(event) => {
          haptic.pick()
          onChange(event.target.checked)
        }}
      />
      {lead}
      <span className="option-text">
        <span className="option-title">{title}</span>
        {note && <span className="option-note">{note}</span>}
      </span>
      <span className="mark" data-type={type} aria-hidden="true">
        <Icon name="check" size={18} />
      </span>
    </label>
  )
}

/** 确认勾选。用于发送、重试、解除等需要先核实的操作。 */
export function Consent({ checked, onChange, disabled, children }: { checked: boolean; onChange: (next: boolean) => void; disabled?: boolean; children: ReactNode }) {
  return (
    <label className="consent" data-on={checked || undefined}>
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      <span className="mark" data-type="checkbox" aria-hidden="true">
        <Icon name="check" size={18} />
      </span>
      <span>{children}</span>
    </label>
  )
}

type FieldProps = Omit<InputHTMLAttributes<HTMLInputElement>, 'id' | 'onChange' | 'value'> & {
  label: string
  value: string
  onChange: (value: string) => void
  note?: ReactNode
  error?: string
  end?: ReactNode
}

export function Field({ label, value, onChange, note, error, end, ...rest }: FieldProps) {
  const id = useId()
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <span className="field-box" data-bad={error ? true : undefined}>
        <input
          {...rest}
          id={id}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          aria-invalid={error ? true : undefined}
          aria-describedby={note || error ? `${id}-note` : undefined}
        />
        {end}
      </span>
      {(error || note) && (
        <p id={`${id}-note`} className="field-note" data-bad={error ? true : undefined} role={error ? 'alert' : undefined}>
          {error || note}
        </p>
      )}
    </div>
  )
}

export function SearchField({ value, onChange, onSubmit, label, placeholder }: { value: string; onChange: (value: string) => void; onSubmit?: () => void; label: string; placeholder: string }) {
  return (
    <form
      className="search"
      role="search"
      onSubmit={(event) => {
        event.preventDefault()
        onSubmit?.()
        ;(document.activeElement as HTMLElement | null)?.blur()
      }}
    >
      <Icon name="search" size={20} />
      <input type="search" enterKeyHint="search" autoComplete="off" maxLength={200} aria-label={label} placeholder={placeholder} value={value} onChange={(event) => onChange(event.target.value)} />
      {value && (
        <button type="button" aria-label="清除搜索词" onClick={() => onChange('')}>
          <Icon name="close" size={16} />
        </button>
      )}
    </form>
  )
}

export function Tag({ tone = 'plain', icon, children }: { tone?: Tone; icon?: IconName; children: ReactNode }) {
  return (
    <span className="tag" data-tone={tone}>
      {icon && <Icon name={icon} size={14} />}
      {children}
    </span>
  )
}
