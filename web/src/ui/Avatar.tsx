import type { CSSProperties } from 'react'

const tones = ['sakura', 'peach', 'egg', 'matcha', 'mint'] as const

function toneOf(name: string) {
  let sum = 0
  for (const char of name) sum = (sum * 31 + (char.codePointAt(0) ?? 0)) >>> 0
  return tones[sum % tones.length]!
}

/** 名字首字加固定底色，同一个名字总是同一种颜色。 */
export function Avatar({ name, size = 44 }: { name: string; size?: number }) {
  const initial = [...name.replace(/^@/, '').trim()][0]?.toUpperCase() ?? '·'
  return (
    <span className="avatar" style={{ '--s': `${size}px`, '--bg': `var(--${toneOf(name)})` } as CSSProperties} aria-hidden="true">
      {initial}
    </span>
  )
}
