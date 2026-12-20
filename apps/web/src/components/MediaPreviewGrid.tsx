import { Dialog } from '@base-ui/react/dialog'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { safeTwimgMediaUrl } from '../lib/safeUrl'
import { Icon } from './Icon'
import './MediaPreviewGrid.css'

export interface MediaPreviewItem {
  type: string
  url?: string | null
  preview_url?: string | null
  alt_text?: string | null
  width?: number | null
  height?: number | null
}

interface LightboxSlide {
  itemIndex: number
  item: MediaPreviewItem
  label: string
  alt: string
  previewSrc: string
  lightboxSrc: string
}

const MEDIA_LABELS: Record<string, string> = {
  photo: '图片',
  video: '视频',
  animation: '动图',
  animated_gif: '动图',
}

function isMotionMedia(type: string): boolean {
  return type === 'video' || type === 'animation' || type === 'animated_gif'
}

function resolvePreviewSource(item: MediaPreviewItem): string | null {
  if (import.meta.env.VITE_LOCAL_PREVIEW === 'true') return null
  return (
    safeTwimgMediaUrl(item.preview_url) ||
    (item.type === 'photo' || item.type === 'animation' || item.type === 'animated_gif'
      ? safeTwimgMediaUrl(item.url)
      : null)
  )
}

function resolveLightboxSource(item: MediaPreviewItem, previewSource: string): string {
  if (item.type === 'photo') {
    return safeTwimgMediaUrl(item.url) || previewSource
  }
  return previewSource
}

function MediaPreviewCard({
  item,
  index,
  previewSource,
  overflowCount = 0,
  onOpen,
}: {
  item: MediaPreviewItem
  index: number
  previewSource: string | null
  overflowCount?: number
  onOpen: () => void
}) {
  const [failedSource, setFailedSource] = useState<string | null>(null)
  const [loadedSource, setLoadedSource] = useState<string | null>(null)

  const label = MEDIA_LABELS[item.type] ?? '媒体'
  const altText = item.alt_text || `${label} ${index + 1}`
  const hasLiveImage = Boolean(previewSource && previewSource !== failedSource)
  const isLoaded = hasLiveImage && loadedSource === previewSource
  const showMediaBadge = hasLiveImage && isMotionMedia(item.type)

  const handleImageRef = useCallback(
    (node: HTMLImageElement | null) => {
      if (node && previewSource && node.complete && node.naturalWidth > 0) {
        setLoadedSource((prev) => (prev === previewSource ? prev : previewSource))
      }
    },
    [previewSource],
  )

  return (
    <figure className="media-preview-card" role="listitem">
      {hasLiveImage && previewSource ? (
        <button
          type="button"
          className="media-preview-trigger"
          aria-label={`查看${altText}`}
          onClick={(event) => {
            event.stopPropagation()
            onOpen()
          }}
        >
          <img
            ref={handleImageRef}
            className="media-preview-image"
            src={previewSource}
            alt={altText}
            loading="lazy"
            decoding="async"
            referrerPolicy="no-referrer"
            data-loaded={isLoaded ? 'true' : undefined}
            onLoad={() => setLoadedSource(previewSource)}
            onError={() => setFailedSource(previewSource)}
          />
        </button>
      ) : (
        <div
          className="media-preview-fallback"
          role="img"
          aria-label={`${label} ${index + 1}${previewSource ? '暂时无法预览' : '暂无缩略图'}`}
        >
          <Icon name={isMotionMedia(item.type) ? 'video' : 'image'} size={20} />
          <span>{previewSource ? '暂时无法预览' : '暂无缩略图'}</span>
        </div>
      )}
      {showMediaBadge ? (
        <figcaption className="media-preview-badge">
          <Icon name="video" size={14} />
          <span>{label}</span>
        </figcaption>
      ) : null}
      {overflowCount > 0 ? (
        <span className="media-preview-overflow" aria-label={`另有 ${overflowCount} 项媒体`}>
          +{overflowCount}
        </span>
      ) : null}
    </figure>
  )
}

export function MediaPreviewGrid({
  items,
  label = '媒体预览',
  variant = 'default',
  maxItems,
}: {
  items: MediaPreviewItem[]
  label?: string
  variant?: 'default' | 'compact'
  maxItems?: number
}) {
  const [lightboxState, setLightboxState] = useState<{ open: boolean; index: number }>({
    open: false,
    index: 0,
  })
  const [lightboxLoadedSrc, setLightboxLoadedSrc] = useState<string | null>(null)
  const [lightboxFailedUrls, setLightboxFailedUrls] = useState<Record<string, true>>({})

  const { previewSources, slides, slideIndexByItemIndex } = useMemo(() => {
    const sources: Array<string | null> = []
    const builtSlides: LightboxSlide[] = []
    const indexMap = new Map<number, number>()

    items.forEach((item, index) => {
      const previewSrc = resolvePreviewSource(item)
      sources.push(previewSrc)
      if (!previewSrc) return
      const itemLabel = MEDIA_LABELS[item.type] ?? '媒体'
      indexMap.set(index, builtSlides.length)
      builtSlides.push({
        itemIndex: index,
        item,
        label: itemLabel,
        alt: item.alt_text || `${itemLabel} ${index + 1}`,
        previewSrc,
        lightboxSrc: resolveLightboxSource(item, previewSrc),
      })
    })

    return {
      previewSources: sources,
      slides: builtSlides,
      slideIndexByItemIndex: indexMap,
    }
  }, [items])

  const isLightboxOpen = lightboxState.open && slides.length > 0
  const safeSlideIndex = Math.min(lightboxState.index, Math.max(0, slides.length - 1))
  const activeSlide = slides[safeSlideIndex] ?? null

  const activeImageSrc = activeSlide
    ? !lightboxFailedUrls[activeSlide.lightboxSrc]
      ? activeSlide.lightboxSrc
      : !lightboxFailedUrls[activeSlide.previewSrc]
        ? activeSlide.previewSrc
        : null
    : null

  const isLightboxImageLoaded = Boolean(activeImageSrc && lightboxLoadedSrc === activeImageSrc)

  const closeLightbox = useCallback(() => {
    setLightboxState((prev) => (prev.open ? { ...prev, open: false } : prev))
  }, [])

  const openLightboxAt = useCallback((slideIndex: number) => {
    if (slideIndex < 0) return
    setLightboxState({ open: true, index: slideIndex })
  }, [])

  const stepSlide = useCallback(
    (delta: -1 | 1) => {
      setLightboxState((prev) => {
        const nextIndex = Math.max(0, Math.min(slides.length - 1, prev.index + delta))
        if (nextIndex === prev.index) return prev
        return { ...prev, index: nextIndex }
      })
    },
    [slides.length],
  )

  useEffect(() => {
    if (!isLightboxOpen || slides.length <= 1) return
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'ArrowLeft') {
        event.preventDefault()
        stepSlide(-1)
      } else if (event.key === 'ArrowRight') {
        event.preventDefault()
        stepSlide(1)
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isLightboxOpen, slides.length, stepSlide])

  const handleLightboxImageRef = useCallback(
    (node: HTMLImageElement | null) => {
      if (node && activeImageSrc && node.complete && node.naturalWidth > 0) {
        setLightboxLoadedSrc((prev) => (prev === activeImageSrc ? prev : activeImageSrc))
      }
    },
    [activeImageSrc],
  )

  if (!items.length) return null

  const limit = typeof maxItems === 'number' && maxItems > 0 ? maxItems : items.length
  const visible = items.slice(0, limit)
  const overflow = Math.max(0, items.length - visible.length)

  return (
    <>
      {slides.length > 0 && (
        <p className="form-note">缩略图由 X 提供，加载时对方可见你的网络地址。</p>
      )}
      <div
        className="media-preview-grid"
        data-variant={variant}
        data-count={visible.length}
        aria-label={label}
        role="list"
      >
        {visible.map((item, index) => {
          const slideIndex = slideIndexByItemIndex.get(index) ?? -1
          return (
            <MediaPreviewCard
              key={`${item.type}-${item.preview_url ?? item.url ?? ''}-${index}`}
              item={item}
              index={index}
              previewSource={previewSources[index] ?? null}
              overflowCount={index === visible.length - 1 ? overflow : 0}
              onOpen={() => openLightboxAt(slideIndex)}
            />
          )
        })}
      </div>

      <Dialog.Root
        open={isLightboxOpen}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeLightbox()
        }}
      >
        <Dialog.Portal>
          <Dialog.Backdrop className="media-lightbox-backdrop" />
          <Dialog.Viewport className="media-lightbox-viewport">
            <Dialog.Popup
              className="media-lightbox-popup"
              onClick={(event) => {
                event.stopPropagation()
                if (event.target === event.currentTarget) {
                  closeLightbox()
                }
              }}
            >
              <Dialog.Title className="media-lightbox-sr-only">
                {activeSlide ? `查看${activeSlide.alt}` : '媒体大图预览'}
              </Dialog.Title>

              <div className="media-lightbox-topbar">
                {slides.length > 1 ? (
                  <span className="media-lightbox-counter" aria-live="polite">
                    {safeSlideIndex + 1} / {slides.length}
                  </span>
                ) : (
                  <span />
                )}
                <Dialog.Close
                  type="button"
                  className="media-lightbox-close"
                  aria-label="关闭大图预览"
                >
                  <Icon name="close" size={20} />
                </Dialog.Close>
              </div>

              <div
                className="media-lightbox-stage"
                onClick={(event) => {
                  if (event.target === event.currentTarget) {
                    closeLightbox()
                  }
                }}
              >
                {slides.length > 1 ? (
                  <button
                    type="button"
                    className="media-lightbox-nav media-lightbox-nav-prev"
                    aria-label="上一项媒体"
                    disabled={safeSlideIndex <= 0}
                    onClick={() => stepSlide(-1)}
                  >
                    <Icon name="back" size={20} />
                  </button>
                ) : null}

                {activeSlide && activeImageSrc ? (
                  <figure className="media-lightbox-figure">
                    <img
                      key={activeImageSrc}
                      ref={handleLightboxImageRef}
                      className="media-lightbox-image"
                      src={activeImageSrc}
                      alt={activeSlide.alt}
                      decoding="async"
                      referrerPolicy="no-referrer"
                      data-loaded={isLightboxImageLoaded ? 'true' : undefined}
                      onLoad={() => setLightboxLoadedSrc(activeImageSrc)}
                      onError={() =>
                        setLightboxFailedUrls((prev) =>
                          prev[activeImageSrc] ? prev : { ...prev, [activeImageSrc]: true },
                        )
                      }
                    />
                  </figure>
                ) : activeSlide ? (
                  <div
                    className="media-lightbox-fallback"
                    role="img"
                    aria-label={`${activeSlide.alt}暂时无法加载`}
                  >
                    <Icon name={isMotionMedia(activeSlide.item.type) ? 'video' : 'image'} size={24} />
                    <span>暂时无法加载大图</span>
                  </div>
                ) : null}

                {slides.length > 1 ? (
                  <button
                    type="button"
                    className="media-lightbox-nav media-lightbox-nav-next"
                    aria-label="下一项媒体"
                    disabled={safeSlideIndex >= slides.length - 1}
                    onClick={() => stepSlide(1)}
                  >
                    <Icon name="next" size={20} />
                  </button>
                ) : null}
              </div>

              <div className="media-lightbox-footer">
                {activeSlide?.item.alt_text ? (
                  <p className="media-lightbox-caption">{activeSlide.item.alt_text}</p>
                ) : activeSlide && isMotionMedia(activeSlide.item.type) ? (
                  <p className="media-lightbox-caption">{activeSlide.label}缩略图预览</p>
                ) : null}
              </div>
            </Dialog.Popup>
          </Dialog.Viewport>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  )
}
