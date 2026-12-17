import {
  createContext,
  use,
  useId,
  type AriaAttributes,
  type AriaRole,
  type MouseEventHandler,
  type ReactNode,
  type Ref,
} from 'react'
import { Link } from 'react-router-dom'
import { Icon, type IconName } from '../Icon'
import { iconRegistry } from '../iconRegistry'
import styles from './GroupedList.module.css'

export type GroupedListSeparatorInset = 'auto' | 'default' | 'icon' | 'none'
export type GroupedRowIconTone = 'neutral' | 'accent' | 'danger' | 'success' | 'warning'
export type GroupedRowIcon = IconName | ReactNode

function isIconName(value: unknown): value is IconName {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(iconRegistry, value)
}

type GroupedListContextValue = {
  listTag: 'div' | 'ul'
  inset: GroupedListSeparatorInset
}

const GroupedListContext = createContext<GroupedListContextValue | null>(null)

function cx(...classes: Array<string | false | null | undefined>): string {
  return classes.filter(Boolean).join(' ')
}

export type GroupedSectionProps = {
  id?: string
  title?: ReactNode
  titleId?: string
  titleAs?: 'h2' | 'h3' | 'div'
  titleTabIndex?: number
  action?: ReactNode
  footer?: ReactNode
  className?: string
  children: ReactNode
  'aria-label'?: string
  'aria-labelledby'?: string
  ref?: Ref<HTMLElement>
}

export function GroupedSection({
  id,
  title,
  titleId,
  titleAs = 'h2',
  titleTabIndex,
  action,
  footer,
  className,
  children,
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  ref,
}: GroupedSectionProps) {
  const autoTitleId = useId()
  const hasTitle = title != null && title !== false
  const hasAction = action != null && action !== false
  const hasFooter = footer != null && footer !== false
  const resolvedTitleId = hasTitle ? (titleId ?? autoTitleId) : undefined
  const resolvedLabelledBy =
    ariaLabelledBy ?? (!ariaLabel && resolvedTitleId ? resolvedTitleId : undefined)
  const TitleTag = titleAs

  return (
    <section
      ref={ref}
      id={id}
      className={cx(styles.section, className)}
      aria-label={ariaLabel}
      aria-labelledby={resolvedLabelledBy}
    >
      {(hasTitle || hasAction) && (
        <div className={styles.header}>
          {hasTitle && (
            <TitleTag id={resolvedTitleId} tabIndex={titleTabIndex} className={styles.title}>
              {title}
            </TitleTag>
          )}
          {hasAction && <div className={styles.headerAction}>{action}</div>}
        </div>
      )}
      {children}
      {hasFooter && <div className={styles.footer}>{footer}</div>}
    </section>
  )
}

export type GroupedListProps = {
  as?: 'div' | 'ul'
  inset?: GroupedListSeparatorInset
  id?: string
  role?: AriaRole
  className?: string
  children: ReactNode
  'aria-label'?: string
  'aria-labelledby'?: string
  ref?: Ref<HTMLDivElement | HTMLUListElement>
}

export function GroupedList({
  as = 'div',
  inset = 'auto',
  id,
  role,
  className,
  children,
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  ref,
}: GroupedListProps) {
  const contextValue: GroupedListContextValue = { listTag: as, inset }

  if (as === 'ul') {
    return (
      <GroupedListContext value={contextValue}>
        <ul
          ref={ref as Ref<HTMLUListElement>}
          id={id}
          role={role}
          className={cx(styles.list, className)}
          data-inset={inset}
          aria-label={ariaLabel}
          aria-labelledby={ariaLabelledBy}
        >
          {children}
        </ul>
      </GroupedListContext>
    )
  }

  return (
    <GroupedListContext value={contextValue}>
      <div
        ref={ref as Ref<HTMLDivElement>}
        id={id}
        role={role}
        className={cx(styles.list, className)}
        data-inset={inset}
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
      >
        {children}
      </div>
    </GroupedListContext>
  )
}

export type GroupedBlockProps = {
  id?: string
  className?: string
  children: ReactNode
  ref?: Ref<HTMLDivElement>
}

export function GroupedBlock({ id, className, children, ref }: GroupedBlockProps) {
  const listContext = use(GroupedListContext)
  if (listContext?.listTag === 'ul') {
    return (
      <li id={id} className={cx(styles.listItem, styles.block, className)}>
        {children}
      </li>
    )
  }

  return (
    <div ref={ref} id={id} className={cx(styles.block, className)}>
      {children}
    </div>
  )
}

export type GroupedRowProps = {
  as?: 'div' | 'button' | 'li'
  to?: string
  onClick?: MouseEventHandler<HTMLElement>
  disabled?: boolean
  type?: 'button' | 'submit' | 'reset'
  icon?: GroupedRowIcon
  iconTone?: GroupedRowIconTone
  title?: ReactNode
  subtitle?: ReactNode
  value?: ReactNode
  trailing?: ReactNode
  disclosure?: boolean
  destructive?: boolean
  id?: string
  role?: AriaRole
  tabIndex?: number
  className?: string
  children?: ReactNode
  'aria-label'?: string
  'aria-labelledby'?: string
  'aria-describedby'?: string
  'aria-current'?: AriaAttributes['aria-current']
  'aria-expanded'?: AriaAttributes['aria-expanded']
  'aria-controls'?: string
  ref?: Ref<HTMLElement>
}

export function GroupedRow({
  as,
  to,
  onClick,
  disabled = false,
  type = 'button',
  icon,
  iconTone,
  title,
  subtitle,
  value,
  trailing,
  disclosure = false,
  destructive = false,
  id,
  role,
  tabIndex,
  className,
  children,
  'aria-label': ariaLabel,
  'aria-labelledby': ariaLabelledBy,
  'aria-describedby': ariaDescribedBy,
  'aria-current': ariaCurrent,
  'aria-expanded': ariaExpanded,
  'aria-controls': ariaControls,
  ref,
}: GroupedRowProps) {
  const listContext = use(GroupedListContext)
  const inListUl = listContext?.listTag === 'ul'
  const hasIcon = icon != null && icon !== false
  const hasTitle = title != null && title !== false
  const hasSubtitle = subtitle != null && subtitle !== false
  const hasValue = value != null && value !== false
  const hasTrailing = trailing != null && trailing !== false
  const resolvedIconTone: GroupedRowIconTone = iconTone ?? (destructive ? 'danger' : 'neutral')

  const isLink = Boolean(to)
  const isButton = !isLink && (as === 'button' || (as !== 'div' && Boolean(onClick)))
  const isInteractive = isLink || isButton || Boolean(onClick)
  const wrapInListItem = (inListUl || as === 'li') && (isLink || isButton)

  const rowClassName = cx(styles.row, isInteractive && styles.interactive, className)
  const dataIconAttr = hasIcon ? 'true' : undefined

  const content = (
    <>
      {hasIcon && (
        <span className={styles.leading} data-tone={resolvedIconTone} aria-hidden="true">
          {isIconName(icon) ? <Icon name={icon} size={20} /> : icon}
        </span>
      )}
      <span className={styles.main}>
        {hasTitle && <span className={styles.rowTitle}>{title}</span>}
        {hasSubtitle && <span className={styles.subtitle}>{subtitle}</span>}
        {children}
      </span>
      {(hasValue || hasTrailing || disclosure) && (
        <span className={styles.trailing}>
          {hasValue && <span className={styles.value}>{value}</span>}
          {hasTrailing && <span className={styles.trailingControl}>{trailing}</span>}
          {disclosure && (
            <span className={styles.chevron} aria-hidden="true">
              <Icon name="next" size={14} />
            </span>
          )}
        </span>
      )}
    </>
  )

  const sharedA11yProps = {
    id,
    role,
    tabIndex,
    'aria-label': ariaLabel,
    'aria-labelledby': ariaLabelledBy,
    'aria-describedby': ariaDescribedBy,
    'aria-current': ariaCurrent,
    'aria-expanded': ariaExpanded,
    'aria-controls': ariaControls,
    'data-disclosure': disclosure ? 'true' : undefined,
    'data-destructive': destructive ? 'true' : undefined,
  }

  let element: ReactNode

  if (isLink && to) {
    if (disabled) {
      element = (
        <div
          ref={ref as Ref<HTMLDivElement>}
          className={rowClassName}
          aria-disabled="true"
          data-has-icon={wrapInListItem ? undefined : dataIconAttr}
          {...sharedA11yProps}
        >
          {content}
        </div>
      )
    } else {
      element = (
        <Link
          ref={ref as Ref<HTMLAnchorElement>}
          to={to}
          className={rowClassName}
          onClick={onClick}
          data-has-icon={wrapInListItem ? undefined : dataIconAttr}
          {...sharedA11yProps}
        >
          {content}
        </Link>
      )
    }
  } else if (isButton) {
    element = (
      <button
        ref={ref as Ref<HTMLButtonElement>}
        type={type}
        disabled={disabled}
        className={rowClassName}
        onClick={onClick}
        data-has-icon={wrapInListItem ? undefined : dataIconAttr}
        {...sharedA11yProps}
      >
        {content}
      </button>
    )
  } else if (as === 'li' || inListUl) {
    element = (
      <li
        ref={ref as Ref<HTMLLIElement>}
        className={cx(styles.listItem, rowClassName)}
        onClick={disabled ? undefined : onClick}
        aria-disabled={disabled ? 'true' : undefined}
        data-has-icon={dataIconAttr}
        {...sharedA11yProps}
      >
        {content}
      </li>
    )
  } else {
    element = (
      <div
        ref={ref as Ref<HTMLDivElement>}
        className={rowClassName}
        onClick={disabled ? undefined : onClick}
        aria-disabled={disabled ? 'true' : undefined}
        data-has-icon={dataIconAttr}
        {...sharedA11yProps}
      >
        {content}
      </div>
    )
  }

  if (wrapInListItem) {
    return (
      <li className={styles.listItem} data-has-icon={dataIconAttr}>
        {element}
      </li>
    )
  }

  return element
}
