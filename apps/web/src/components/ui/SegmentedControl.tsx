import { useRef, type KeyboardEvent } from 'react'
import { Link } from 'react-router-dom'
import { m, type Transition } from 'motion/react'
import styles from './SegmentedControl.module.css'

const INDICATOR_SPRING: Transition = {
  type: 'spring',
  stiffness: 520,
  damping: 38,
  mass: 0.8,
}

export type SegmentedSize = 'sm' | 'md'

export interface SegmentedOption<T extends string = string> {
  value: T
  label: string
  count?: number
  disabled?: boolean
}

export interface SegmentedControlProps<T extends string> {
  options: ReadonlyArray<SegmentedOption<T>>
  value: T
  onChange: (value: T) => void
  ariaLabel: string
  layoutId: string
  fullWidth?: boolean
  size?: SegmentedSize
  role?: 'group' | 'tablist'
  className?: string
}

export interface SegmentedNavItem {
  to: string
  label: string
  active: boolean
  end?: boolean
}

export interface SegmentedNavProps {
  items: ReadonlyArray<SegmentedNavItem>
  ariaLabel: string
  layoutId: string
  fullWidth?: boolean
  size?: SegmentedSize
  className?: string
}

function getTrackClassName(size: SegmentedSize, fullWidth: boolean, className?: string): string {
  return [styles.track, size === 'sm' ? styles.sm : undefined, fullWidth ? styles.fullWidth : undefined, className]
    .filter(Boolean)
    .join(' ')
}

export function SegmentedControl<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  layoutId,
  fullWidth = false,
  size = 'md',
  role = 'group',
  className,
}: SegmentedControlProps<T>) {
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([])
  const isTablist = role === 'tablist'
  const hasActiveOption = options.some((option) => option.value === value && !option.disabled)
  const firstEnabledIndex = options.findIndex((option) => !option.disabled)

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, currentIndex: number) {
    if (!isTablist) return

    let delta = 0
    let targetIndex: number | null = null

    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      delta = 1
    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      delta = -1
    } else if (event.key === 'Home') {
      targetIndex = firstEnabledIndex
    } else if (event.key === 'End') {
      for (let i = options.length - 1; i >= 0; i -= 1) {
        const candidate = options[i]
        if (candidate && !candidate.disabled) {
          targetIndex = i
          break
        }
      }
    } else {
      return
    }

    if (delta !== 0 && options.length > 0) {
      for (let step = 1; step <= options.length; step += 1) {
        const idx = (currentIndex + delta * step + options.length) % options.length
        const candidate = options[idx]
        if (candidate && !candidate.disabled) {
          targetIndex = idx
          break
        }
      }
    }

    if (targetIndex === null || targetIndex < 0) return
    const targetOption = options[targetIndex]
    if (!targetOption || targetOption.disabled) return

    event.preventDefault()
    buttonRefs.current[targetIndex]?.focus()
    if (targetOption.value !== value) {
      onChange(targetOption.value)
    }
  }

  return (
    <div
      role={role}
      aria-label={ariaLabel}
      className={getTrackClassName(size, fullWidth, className)}
      data-size={size}
      data-full-width={fullWidth ? 'true' : undefined}
    >
      {options.map((option, index) => {
        const active = option.value === value
        const prevOption = index > 0 ? options[index - 1] : undefined
        const prevActive = prevOption ? prevOption.value === value : false
        const hideDivider = index === 0 || active || prevActive
        const tabIndex = isTablist
          ? !option.disabled && (active || (!hasActiveOption && index === firstEnabledIndex))
            ? 0
            : -1
          : undefined

        return (
          <button
            key={option.value}
            ref={(node) => {
              buttonRefs.current[index] = node
            }}
            type="button"
            role={isTablist ? 'tab' : undefined}
            aria-pressed={isTablist ? undefined : active}
            aria-selected={isTablist ? active : undefined}
            tabIndex={tabIndex}
            disabled={option.disabled}
            className={styles.item}
            data-active={active ? 'true' : undefined}
            data-hide-divider={hideDivider ? 'true' : undefined}
            onClick={() => {
              if (!option.disabled && option.value !== value) {
                onChange(option.value)
              }
            }}
            onKeyDown={(event) => handleKeyDown(event, index)}
          >
            {active && (
              <m.span
                className={styles.thumb}
                layoutId={layoutId}
                transition={INDICATOR_SPRING}
                style={{ borderRadius: 7 }}
                aria-hidden="true"
              />
            )}
            <span className={styles.label}>
              <span className={styles.labelText}>{option.label}</span>
              {typeof option.count === 'number' && (
                <>
                  {' '}
                  <span className={styles.count}>{option.count}</span>
                </>
              )}
            </span>
          </button>
        )
      })}
    </div>
  )
}

export function SegmentedNav({
  items,
  ariaLabel,
  layoutId,
  fullWidth = false,
  size = 'md',
  className,
}: SegmentedNavProps) {
  return (
    <nav
      aria-label={ariaLabel}
      className={getTrackClassName(size, fullWidth, className)}
      data-size={size}
      data-full-width={fullWidth ? 'true' : undefined}
    >
      {items.map((item, index) => {
        const prevItem = index > 0 ? items[index - 1] : undefined
        const prevActive = prevItem ? prevItem.active : false
        const hideDivider = index === 0 || item.active || prevActive

        return (
          <Link
            key={item.to}
            to={item.to}
            className={styles.item}
            aria-current={item.active ? 'page' : undefined}
            data-active={item.active ? 'true' : undefined}
            data-hide-divider={hideDivider ? 'true' : undefined}
          >
            {item.active && (
              <m.span
                className={styles.thumb}
                layoutId={layoutId}
                transition={INDICATOR_SPRING}
                style={{ borderRadius: 7 }}
                aria-hidden="true"
              />
            )}
            <span className={styles.label}>
              <span className={styles.labelText}>{item.label}</span>
            </span>
          </Link>
        )
      })}
    </nav>
  )
}
