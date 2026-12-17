import { Popover } from '@base-ui/react/popover'
import {
  useRef,
  type MouseEvent,
  type ReactNode,
  type Ref,
  type SyntheticEvent,
} from 'react'
import { Icon, type IconName } from '../Icon'
import { iconRegistry } from '../iconRegistry'
import type { GroupedRowIcon } from './GroupedList'
import styles from './Disclosure.module.css'

function isIconName(value: unknown): value is IconName {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(iconRegistry, value)
}

function cx(...classes: Array<string | false | null | undefined>): string {
  return classes.filter(Boolean).join(' ')
}

function assignRef<T>(ref: Ref<T> | undefined, value: T | null): void {
  if (typeof ref === 'function') {
    ref(value)
  } else if (ref && typeof ref === 'object') {
    ;(ref as { current: T | null }).current = value
  }
}

export type DisclosureProps = {
  summary: ReactNode
  subtitle?: ReactNode
  icon?: GroupedRowIcon
  value?: ReactNode
  defaultOpen?: boolean
  open?: boolean
  onToggle?: (open: boolean) => void
  id?: string
  className?: string
  summaryClassName?: string
  contentClassName?: string
  children: ReactNode
  ref?: Ref<HTMLDetailsElement>
}

export function Disclosure({
  summary,
  subtitle,
  icon,
  value,
  defaultOpen = false,
  open,
  onToggle,
  id,
  className,
  summaryClassName,
  contentClassName,
  children,
  ref,
}: DisclosureProps) {
  const isControlled = open !== undefined
  const didInitDefaultOpen = useRef(false)
  const hasIcon = icon != null && icon !== false
  const hasSubtitle = subtitle != null && subtitle !== false
  const hasValue = value != null && value !== false

  function handleDetailsRef(node: HTMLDetailsElement | null) {
    if (node && !isControlled && defaultOpen && !didInitDefaultOpen.current) {
      didInitDefaultOpen.current = true
      node.open = true
    }
    assignRef(ref, node)
  }

  function handleControlledSummaryClick(event: MouseEvent<HTMLElement>) {
    event.preventDefault()
    onToggle?.(!open)
  }

  function handleToggle(event: SyntheticEvent<HTMLDetailsElement>) {
    const nextOpen = event.currentTarget.open
    if (isControlled && nextOpen === open) return
    onToggle?.(nextOpen)
  }

  return (
    <details
      ref={handleDetailsRef}
      id={id}
      open={isControlled ? open : undefined}
      onToggle={handleToggle}
      className={cx(styles.disclosure, className)}
      data-has-icon={hasIcon ? 'true' : undefined}
    >
      <summary
        className={cx(styles.summary, summaryClassName)}
        onClick={isControlled ? handleControlledSummaryClick : undefined}
      >
        {hasIcon && (
          <span className={styles.leading} aria-hidden="true">
            {isIconName(icon) ? <Icon name={icon} size={20} /> : icon}
          </span>
        )}
        <span className={styles.main}>
          <span className={styles.title}>{summary}</span>
          {hasSubtitle && <span className={styles.subtitle}>{subtitle}</span>}
        </span>
        <span className={styles.trailing}>
          {hasValue && <span className={styles.value}>{value}</span>}
          <span className={styles.chevron} aria-hidden="true">
            <Icon name="next" size={14} />
          </span>
        </span>
      </summary>
      <div className={cx(styles.body, contentClassName)}>{children}</div>
    </details>
  )
}

export type InfoPopoverSide = 'top' | 'bottom' | 'left' | 'right'
export type InfoPopoverAlign = 'start' | 'center' | 'end'

export type InfoPopoverProps = {
  label: string
  title?: ReactNode
  children: ReactNode
  side?: InfoPopoverSide
  align?: InfoPopoverAlign
  sideOffset?: number
  open?: boolean
  defaultOpen?: boolean
  onOpenChange?: (open: boolean) => void
  className?: string
  popupClassName?: string
  ref?: Ref<HTMLButtonElement>
}

export function InfoPopover({
  label,
  title,
  children,
  side = 'bottom',
  align = 'end',
  sideOffset = 6,
  open,
  defaultOpen,
  onOpenChange,
  className,
  popupClassName,
  ref,
}: InfoPopoverProps) {
  const hasTitle = title != null && title !== false

  return (
    <Popover.Root
      open={open}
      defaultOpen={defaultOpen}
      onOpenChange={onOpenChange ? (nextOpen) => onOpenChange(nextOpen) : undefined}
    >
      <Popover.Trigger
        ref={ref}
        type="button"
        className={cx(styles.infoTrigger, className)}
        aria-label={label}
      >
        <Icon name="info" size={16} />
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Positioner
          side={side}
          align={align}
          sideOffset={sideOffset}
          collisionPadding={12}
          className={styles.popoverPositioner}
        >
          <Popover.Popup
            className={cx(styles.popoverPopup, popupClassName)}
            aria-label={hasTitle ? undefined : label}
          >
            {hasTitle && <Popover.Title className={styles.popoverTitle}>{title}</Popover.Title>}
            <Popover.Description render={<div />} className={styles.popoverBody}>
              {children}
            </Popover.Description>
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  )
}
