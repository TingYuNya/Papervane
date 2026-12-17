export type BrandMarkProps = {
  size?: number
  className?: string
}

// Continuous Apple-style squircle on a 32x32 grid.
const SQUIRCLE_PATH =
  'M9.4 0H22.6C29.6 0 32 2.4 32 9.4V22.6C32 29.6 29.6 32 22.6 32H9.4C2.4 32 0 29.6 0 22.6V9.4C0 2.4 2.4 0 9.4 0Z'

// Minimalist twin-facet folded paper vane / compass chevron pointing north.
const VANE_LEFT_FACET = 'M16 5.5L7 19.5L12 24.5L16 18.25Z'
const VANE_RIGHT_FACET = 'M16 5.5L25 19.5L20 24.5L16 18.25Z'

export function BrandMark({ size = 28, className = '' }: BrandMarkProps) {
  return (
    <svg
      className={className ? `brand-symbol ${className}` : 'brand-symbol'}
      viewBox="0 0 32 32"
      width={size}
      height={size}
      fill="none"
      aria-hidden="true"
      focusable="false"
    >
      <path d={SQUIRCLE_PATH} fill="var(--ink, #1C1C1E)" />
      <path d={VANE_LEFT_FACET} fill="var(--surface, #FFFFFF)" />
      <path d={VANE_RIGHT_FACET} fill="var(--surface, #FFFFFF)" fillOpacity="0.58" />
    </svg>
  )
}

export function XBrandMark({ size = 16, className = '' }: BrandMarkProps) {
  return (
    <svg
      className={className || undefined}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="currentColor"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M17.75 3h3.07l-6.7 7.66L22 21h-6.17l-4.83-6.32L5.47 21H2.4l7.17-8.2L2 3h6.33l4.37 5.77L17.75 3Zm-1.08 16.2h1.7L7.4 4.73H5.58L16.67 19.2Z" />
    </svg>
  )
}

export function TelegramPlaneMark({ size = 16, className = '' }: BrandMarkProps) {
  return (
    <svg
      className={className || undefined}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="currentColor"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M20.7 4.1 2.9 11c-1.2.5-1.2 1.2-.2 1.5l4.6 1.4 1.8 5.4c.2.6.4.8.9.8.4 0 .6-.2.9-.5l2.2-2.1 4.6 3.4c.8.5 1.4.2 1.6-.8L22 5.4c.3-1.3-.4-1.8-1.3-1.3ZM9.3 14.3l8.6-5.4c.4-.3.8-.1.5.2l-7 6.4-.3 3-1.8-4.2Z" />
    </svg>
  )
}
