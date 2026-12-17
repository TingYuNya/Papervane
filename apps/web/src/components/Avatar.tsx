import { useCallback, useState } from 'react'
import './Avatar.css'

export type AvatarSize = 'xs' | 'sm' | 'md' | 'lg' | 'xl'
export type AvatarTone = 'neutral' | 'channel' | 'source'

export interface AvatarProps {
  name: string
  src?: string | null
  size?: AvatarSize
  tone?: AvatarTone
  className?: string
}

const AVATAR_SIZE_PX: Record<AvatarSize, number> = {
  xs: 24,
  sm: 32,
  md: 44,
  lg: 56,
  xl: 64,
}

const SAFE_AVATAR_SOURCE_RE =
  /^\/api\/v1\/workspaces\/[A-Za-z0-9_-]{1,36}\/(?:channels|x-sources)\/[A-Za-z0-9_-]{1,36}\/avatar$/

function extractAvatarInitial(name: string): string {
  const normalized = name.trim().replace(/^@+/, '').trim()
  if (!normalized) return '?'
  if (typeof Intl !== 'undefined' && 'Segmenter' in Intl) {
    const segmenter = new Intl.Segmenter(undefined, { granularity: 'grapheme' })
    const first = segmenter.segment(normalized)[Symbol.iterator]().next().value?.segment
    if (first) return first.toLocaleUpperCase()
  }
  return Array.from(normalized)[0]?.toLocaleUpperCase() || '?'
}

export function Avatar({
  name,
  src,
  size,
  tone = 'neutral',
  className = '',
}: AvatarProps) {
  const [failedSource, setFailedSource] = useState<string | null>(null)
  const [loadedSource, setLoadedSource] = useState<string | null>(null)

  const safeSource = src && SAFE_AVATAR_SOURCE_RE.test(src) ? src : null
  const showImage = Boolean(safeSource && safeSource !== failedSource)
  const isImageLoaded = showImage && loadedSource === safeSource
  const resolvedSize: AvatarSize = size ?? 'md'
  const pixelSize = AVATAR_SIZE_PX[resolvedSize]
  const initial = extractAvatarInitial(name)

  const handleImageRef = useCallback(
    (node: HTMLImageElement | null) => {
      if (node && safeSource && node.complete && node.naturalWidth > 0) {
        setLoadedSource((prev) => (prev === safeSource ? prev : safeSource))
      }
    },
    [safeSource],
  )

  return (
    <span
      className={className ? `entity-avatar ${className}` : 'entity-avatar'}
      data-size={resolvedSize}
      data-tone={tone}
      data-loaded={isImageLoaded ? 'true' : undefined}
      aria-hidden="true"
    >
      <span className="entity-avatar-monogram">{initial}</span>
      {showImage && safeSource ? (
        <img
          ref={handleImageRef}
          src={safeSource}
          alt=""
          width={pixelSize}
          height={pixelSize}
          loading="lazy"
          decoding="async"
          referrerPolicy="no-referrer"
          data-loaded={isImageLoaded ? 'true' : undefined}
          onLoad={() => setLoadedSource(safeSource)}
          onError={() => setFailedSource(safeSource)}
        />
      ) : null}
    </span>
  )
}
