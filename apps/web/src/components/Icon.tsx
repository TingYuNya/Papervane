import type { CSSProperties } from 'react'
import {
  iconRegistry,
  type IconDefinition,
  type IconGlyphKind,
  type IconName,
  type SvgNode,
} from './iconRegistry'

export type { IconName }
export type IconSize = 14 | 16 | 18 | 20 | 22 | 24 | 32
export type IconColor = 'inherit' | 'accent' | 'muted' | 'success' | 'warning' | 'error' | 'info'
export type IconState = 'default' | 'active' | 'disabled'
export type IconMotion = 'none' | 'spin' | 'confirm'
export type IconWeight = 'regular' | 'bold' | 'fill'

export type IconProps = {
  name: IconName
  size?: IconSize
  label?: string
  color?: IconColor
  state?: IconState
  motion?: IconMotion
  weight?: IconWeight
  className?: string
}

const ICON_COLOR_VARS: Record<Exclude<IconColor, 'inherit'>, string> = {
  accent: 'var(--accent-text)',
  muted: 'var(--ink-3)',
  success: 'var(--ok)',
  warning: 'var(--warn)',
  error: 'var(--danger)',
  info: 'var(--info)',
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveIconWeight(
  size: IconSize | number = 20,
  state: IconState = 'default',
  weight?: IconWeight,
): IconWeight {
  if (weight) return weight
  if (state === 'active') return 'fill'
  if (size <= 14) return 'bold'
  return 'regular'
}

function resolveFilledOpticalStroke(
  size: IconSize | number,
  resolvedWeight: IconWeight,
  explicitWeight?: IconWeight,
): number {
  if (resolvedWeight === 'fill') return 0
  if (explicitWeight === 'bold') return 1.35
  if (size <= 14) return 1.0
  if (size <= 18) return 0.6
  return 0.3
}

function resolveStrokedWidth(size: IconSize | number, explicitWeight?: IconWeight): number {
  if (explicitWeight === 'bold') return 5.3
  if (size <= 14) return 4.9
  if (size <= 18) return 4.5
  return 4.1
}

function renderSvgNode(node: SvgNode, index: number, strokedWidth?: number) {
  switch (node.tag) {
    case 'path':
      return (
        <path
          key={index}
          d={node.d}
          fill={node.fill}
          fillRule={node.fillRule}
          clipRule={node.clipRule}
          stroke={node.stroke}
          strokeWidth={
            node.strokeWidth ?? (node.stroke === 'currentColor' ? strokedWidth : undefined)
          }
          strokeLinecap={node.strokeLinecap}
          strokeLinejoin={node.strokeLinejoin}
          opacity={node.opacity}
        />
      )
    case 'circle':
      return (
        <circle
          key={index}
          cx={node.cx}
          cy={node.cy}
          r={node.r}
          fill={node.fill}
          opacity={node.opacity}
        />
      )
    case 'rect':
      return (
        <rect
          key={index}
          x={node.x}
          y={node.y}
          width={node.width}
          height={node.height}
          rx={node.rx}
          fill={node.fill}
          transform={node.transform}
          opacity={node.opacity}
        />
      )
  }
}

export function Icon({
  name,
  size = 20,
  label,
  color = 'inherit',
  state = 'default',
  motion = 'none',
  weight,
  className = '',
}: IconProps) {
  const definition: IconDefinition = iconRegistry[name]
  const resolvedWeight = resolveIconWeight(size, state, weight)
  const glyph = resolvedWeight === 'fill' ? definition.fill : definition.outline
  const kind: IconGlyphKind = glyph.kind ?? 'filled'

  const filledStrokeWidth =
    kind === 'filled' ? resolveFilledOpticalStroke(size, resolvedWeight, weight) : 0
  const strokedWidth = kind === 'stroked' ? resolveStrokedWidth(size, weight) : undefined

  const style: CSSProperties | undefined =
    color === 'inherit' ? undefined : { color: ICON_COLOR_VARS[color] }

  return (
    <svg
      viewBox="0 0 56 56"
      width={size}
      height={size}
      fill="currentColor"
      stroke={filledStrokeWidth > 0 ? 'currentColor' : 'none'}
      strokeWidth={filledStrokeWidth > 0 ? filledStrokeWidth : undefined}
      strokeLinecap={filledStrokeWidth > 0 ? 'round' : undefined}
      strokeLinejoin={filledStrokeWidth > 0 ? 'round' : undefined}
      style={style}
      className={className ? `icon ${className}` : 'icon'}
      data-icon={name}
      data-weight={resolvedWeight}
      data-state={state !== 'default' ? state : undefined}
      data-motion={motion !== 'none' ? motion : undefined}
      focusable="false"
      aria-hidden={label ? undefined : true}
      role={label ? 'img' : undefined}
      aria-label={label}
    >
      {glyph.nodes.map((node, index) => renderSvgNode(node, index, strokedWidth))}
    </svg>
  )
}
