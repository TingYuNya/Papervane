import type { CSSProperties } from 'react'
import { glyphs, type IconName } from './glyphs'

export type { IconName }
export type Tone = 'sakura' | 'peach' | 'egg' | 'matcha' | 'mint' | 'plain'

/** 双色图标：浅色填充向右下错位，再叠一层可可色描线，像套印没对齐的小贴纸。 */
export function Icon({ name, size = 24, tint, className }: { name: IconName; size?: number; tint?: string; className?: string }) {
  const [line, fill] = glyphs[name]
  return (
    <svg className={className ? `icon ${className}` : 'icon'} viewBox="0 0 24 24" width={size} height={size} aria-hidden="true" focusable="false">
      {tint && fill && <path className="icon-fill" d={fill} transform="translate(1.6 1.6)" fill={tint} fillRule="evenodd" />}
      <path d={line} fill="currentColor" fillRule="evenodd" />
    </svg>
  )
}

/** 图标底托。底色与图标填充来自同一色系的浅深两档。 */
export function Tile({ icon, tone = 'plain', round = false, size = 40 }: { icon: IconName; tone?: Tone; round?: boolean; size?: number }) {
  const style = { '--s': `${size}px`, '--bg': tone === 'plain' ? 'var(--well)' : `var(--${tone})` } as CSSProperties
  return (
    <span className="tile" data-round={round || undefined} style={style} aria-hidden="true">
      <Icon name={icon} size={Math.round(size * 0.54)} tint={tone === 'plain' ? 'var(--dash)' : `var(--${tone}-2)`} />
    </span>
  )
}
