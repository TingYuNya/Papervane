import { Dialog } from '@base-ui/react/dialog'
import { Drawer } from '@base-ui/react/drawer'
import {
  createContext,
  use,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
  type ComponentPropsWithoutRef,
  type ReactNode,
  type Ref,
  type RefObject,
} from 'react'
import { Icon } from '../Icon'
import styles from './AdaptiveSheet.module.css'

export type AdaptiveSheetSize = 'sm' | 'md' | 'lg'
export type AdaptiveSheetDesktopVariant = 'center' | 'side'
export type AdaptiveSheetSurface = 'drawer' | 'dialog'
export type ConfirmSheetTone = 'danger' | 'primary'

type SheetInitialFocus = Dialog.Popup.Props['initialFocus']
type SheetFinalFocus = Dialog.Popup.Props['finalFocus']
type SheetChangeEventDetails =
  | Drawer.Root.ChangeEventDetails
  | Dialog.Root.ChangeEventDetails

const MOBILE_SHEET_MEDIA_QUERY = '(max-width: 760px)'

function subscribeMobileMediaQuery(onStoreChange: () => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => {}
  }
  const mediaQuery = window.matchMedia(MOBILE_SHEET_MEDIA_QUERY)
  if (typeof mediaQuery.addEventListener === 'function') {
    mediaQuery.addEventListener('change', onStoreChange)
    return () => mediaQuery.removeEventListener('change', onStoreChange)
  }
  return () => {}
}

function getMobileMediaQuerySnapshot(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false
  }
  return window.matchMedia(MOBILE_SHEET_MEDIA_QUERY).matches
}

function getMobileMediaQueryServerSnapshot(): boolean {
  return false
}

function useIsMobileSheet(): boolean {
  return useSyncExternalStore(
    subscribeMobileMediaQuery,
    getMobileMediaQuerySnapshot,
    getMobileMediaQueryServerSnapshot,
  )
}

function joinClasses(...classes: Array<string | false | null | undefined>): string {
  return classes.filter(Boolean).join(' ')
}

interface AdaptiveSheetContextValue {
  state: {
    open: boolean
    busy: boolean
    isMobile: boolean
    surface: AdaptiveSheetSurface
    size: AdaptiveSheetSize
    desktopVariant: AdaptiveSheetDesktopVariant
  }
  actions: {
    requestClose: () => void
  }
  meta: {
    closeLabel: string
  }
}

const AdaptiveSheetContext = createContext<AdaptiveSheetContextValue | null>(null)

function useAdaptiveSheetContext(): AdaptiveSheetContextValue {
  const ctx = use(AdaptiveSheetContext)
  if (!ctx) {
    throw new Error('AdaptiveSheet compound parts must be rendered inside AdaptiveSheetRoot')
  }
  return ctx
}

export type AdaptiveSheetRootProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  size?: AdaptiveSheetSize
  desktopVariant?: AdaptiveSheetDesktopVariant
  busy?: boolean
  closeLabel?: string
  className?: string
  initialFocus?: SheetInitialFocus
  finalFocus?: SheetFinalFocus
  ref?: Ref<HTMLDivElement>
  children: ReactNode
}

function SheetAutoFocusSync({
  popupRef,
  enabled,
  isMobile,
}: {
  popupRef: RefObject<HTMLDivElement | null>
  enabled: boolean
  isMobile: boolean
}) {
  useEffect(() => {
    if (!enabled) {
      return
    }
    const popupEl = popupRef.current
    if (!popupEl) {
      return
    }
    const autoFocusTarget = popupEl.querySelector<HTMLElement>(
      '[data-autofocus]:not([disabled]):not([aria-disabled="true"])',
    )
    if (
      !autoFocusTarget ||
      autoFocusTarget.closest('[hidden], [inert], fieldset[disabled]')
    ) {
      return
    }
    const isTextInput =
      autoFocusTarget instanceof HTMLInputElement ||
      autoFocusTarget instanceof HTMLTextAreaElement
    if (isMobile && isTextInput) {
      return
    }
    if (document.activeElement !== autoFocusTarget) {
      autoFocusTarget.focus({ preventScroll: true })
    }
  }, [popupRef, enabled, isMobile])

  return null
}

export function AdaptiveSheetRoot({
  open,
  onOpenChange,
  size = 'md',
  desktopVariant = 'center',
  busy = false,
  closeLabel = '关闭',
  className,
  initialFocus,
  finalFocus,
  ref,
  children,
}: AdaptiveSheetRootProps) {
  const isMobile = useIsMobileSheet()
  const surface: AdaptiveSheetSurface = isMobile ? 'drawer' : 'dialog'
  const internalPopupRef = useRef<HTMLDivElement | null>(null)

  const setPopupRef = useCallback(
    (node: HTMLDivElement | null) => {
      internalPopupRef.current = node
      if (typeof ref === 'function') {
        ref(node)
      } else if (ref) {
        ref.current = node
      }
    },
    [ref],
  )

  const handleOpenChange = useCallback(
    (nextOpen: boolean, eventDetails: SheetChangeEventDetails) => {
      if (busy && !nextOpen) {
        eventDetails.cancel()
        return
      }
      onOpenChange(nextOpen)
    },
    [busy, onOpenChange],
  )

  const requestClose = useCallback(() => {
    if (!busy) {
      onOpenChange(false)
    }
  }, [busy, onOpenChange])

  const resolvedInitialFocus: SheetInitialFocus = useMemo(() => {
    if (initialFocus !== undefined) {
      return initialFocus
    }
    return (openType) => {
      const popupEl = internalPopupRef.current
      if (popupEl) {
        const autoFocusTarget = popupEl.querySelector<HTMLElement>(
          '[data-autofocus]:not([disabled]):not([aria-disabled="true"])',
        )
        if (
          autoFocusTarget &&
          !autoFocusTarget.closest('[hidden], [inert], fieldset[disabled]')
        ) {
          const isTextInput =
            autoFocusTarget instanceof HTMLInputElement ||
            autoFocusTarget instanceof HTMLTextAreaElement
          if (openType !== 'touch' || !isTextInput) {
            return autoFocusTarget
          }
        }
      }
      if (isMobile) {
        return popupEl ?? true
      }
      return true
    }
  }, [initialFocus, isMobile])

  const autoFocusSyncEnabled = open && initialFocus === undefined

  const contextValue = useMemo<AdaptiveSheetContextValue>(
    () => ({
      state: {
        open,
        busy,
        isMobile,
        surface,
        size,
        desktopVariant,
      },
      actions: {
        requestClose,
      },
      meta: {
        closeLabel,
      },
    }),
    [open, busy, isMobile, surface, size, desktopVariant, requestClose, closeLabel],
  )

  if (isMobile) {
    return (
      <AdaptiveSheetContext value={contextValue}>
        <Drawer.Root
          open={open}
          onOpenChange={handleOpenChange}
          swipeDirection="down"
          modal
          disablePointerDismissal={busy}
        >
          <Drawer.Portal>
            <Drawer.Backdrop className={styles.drawerBackdrop} />
            <Drawer.Viewport className={styles.drawerViewport}>
              <Drawer.Popup
                ref={setPopupRef}
                role="dialog"
                aria-modal="true"
                data-surface="drawer"
                data-size={size}
                data-busy={busy ? '' : undefined}
                data-base-ui-swipe-ignore={busy ? '' : undefined}
                initialFocus={resolvedInitialFocus}
                finalFocus={finalFocus}
                className={joinClasses(styles.drawerPopup, className)}
              >
                <div className={styles.grabberBar} aria-hidden="true">
                  <span className={styles.grabberPill} />
                </div>
                <SheetAutoFocusSync
                  popupRef={internalPopupRef}
                  enabled={autoFocusSyncEnabled}
                  isMobile
                />
                {children}
              </Drawer.Popup>
            </Drawer.Viewport>
          </Drawer.Portal>
        </Drawer.Root>
      </AdaptiveSheetContext>
    )
  }

  return (
    <AdaptiveSheetContext value={contextValue}>
      <Dialog.Root
        open={open}
        onOpenChange={handleOpenChange}
        modal
        disablePointerDismissal={busy}
      >
        <Dialog.Portal>
          <Dialog.Backdrop className={styles.dialogBackdrop} />
          <Dialog.Viewport
            className={joinClasses(
              styles.dialogViewport,
              desktopVariant === 'side' ? styles.dialogViewportSide : styles.dialogViewportCenter,
            )}
          >
            <Dialog.Popup
              ref={setPopupRef}
              role="dialog"
              aria-modal="true"
              data-surface="dialog"
              data-variant={desktopVariant}
              data-size={size}
              data-busy={busy ? '' : undefined}
              initialFocus={resolvedInitialFocus}
              finalFocus={finalFocus}
              className={joinClasses(
                styles.dialogPopup,
                desktopVariant === 'side' ? styles.dialogPopupSide : styles.dialogPopupCenter,
                className,
              )}
            >
              <SheetAutoFocusSync
                popupRef={internalPopupRef}
                enabled={autoFocusSyncEnabled}
                isMobile={false}
              />
              {children}
            </Dialog.Popup>
          </Dialog.Viewport>
        </Dialog.Portal>
      </Dialog.Root>
    </AdaptiveSheetContext>
  )
}

export type AdaptiveSheetCloseProps = Omit<ComponentPropsWithoutRef<'button'>, 'children'> & {
  label?: string
  children?: ReactNode
  ref?: Ref<HTMLButtonElement>
}

export function AdaptiveSheetClose({
  label,
  className,
  disabled,
  children,
  ref,
  ...rest
}: AdaptiveSheetCloseProps) {
  const { state, meta } = useAdaptiveSheetContext()
  const ariaLabel = label ?? meta.closeLabel
  const isDisabled = Boolean(disabled || state.busy)
  const content = children ?? <Icon name="close" size={16} />
  const buttonClassName = children ? className : joinClasses(styles.closeButton, className)

  if (state.isMobile) {
    return (
      <Drawer.Close
        ref={ref}
        type="button"
        aria-label={children ? label : ariaLabel}
        disabled={isDisabled}
        data-base-ui-swipe-ignore=""
        className={buttonClassName}
        {...rest}
      >
        {content}
      </Drawer.Close>
    )
  }

  return (
    <Dialog.Close
      ref={ref}
      type="button"
      aria-label={children ? label : ariaLabel}
      disabled={isDisabled}
      className={buttonClassName}
      {...rest}
    >
      {content}
    </Dialog.Close>
  )
}

export type AdaptiveSheetHeaderProps = {
  title: ReactNode
  description?: ReactNode
  closeLabel?: string
  hideClose?: boolean
  srOnly?: boolean
  className?: string
}

export function AdaptiveSheetHeader({
  title,
  description,
  closeLabel,
  hideClose = false,
  srOnly = false,
  className,
}: AdaptiveSheetHeaderProps) {
  const { state } = useAdaptiveSheetContext()
  const TitleComponent = state.isMobile ? Drawer.Title : Dialog.Title
  const DescriptionComponent = state.isMobile ? Drawer.Description : Dialog.Description

  if (srOnly) {
    return (
      <div className={styles.srOnly}>
        <TitleComponent>{title}</TitleComponent>
        {description != null ? <DescriptionComponent>{description}</DescriptionComponent> : null}
      </div>
    )
  }

  return (
    <header className={joinClasses(styles.header, className)}>
      <div className={styles.headerText}>
        <TitleComponent className={styles.title}>{title}</TitleComponent>
        {description != null ? (
          <DescriptionComponent className={styles.description}>{description}</DescriptionComponent>
        ) : null}
      </div>
      {hideClose ? null : <AdaptiveSheetClose label={closeLabel} />}
    </header>
  )
}

export type AdaptiveSheetBodyProps = ComponentPropsWithoutRef<'div'> & {
  noHeader?: boolean
  hasFooter?: boolean
  ref?: Ref<HTMLDivElement>
}

export function AdaptiveSheetBody({
  noHeader = false,
  hasFooter = false,
  className,
  children,
  ref,
  ...rest
}: AdaptiveSheetBodyProps) {
  const { state } = useAdaptiveSheetContext()
  const bodyClasses = joinClasses(
    styles.body,
    noHeader && styles.bodyNoHeader,
    hasFooter ? styles.bodyWithFooter : styles.bodyStandalone,
    className,
  )

  if (state.isMobile) {
    return (
      <Drawer.Content ref={ref} className={bodyClasses} {...rest}>
        {children}
      </Drawer.Content>
    )
  }

  return (
    <div ref={ref} className={bodyClasses} {...rest}>
      {children}
    </div>
  )
}

export type AdaptiveSheetFooterProps = ComponentPropsWithoutRef<'footer'> & {
  compact?: boolean
  ref?: Ref<HTMLElement>
}

export function AdaptiveSheetFooter({
  compact = false,
  className,
  children,
  ref,
  ...rest
}: AdaptiveSheetFooterProps) {
  return (
    <footer
      ref={ref}
      data-base-ui-swipe-ignore=""
      className={joinClasses(styles.footer, compact && styles.footerCompact, className)}
      {...rest}
    >
      {children}
    </footer>
  )
}

export type AdaptiveSheetProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: ReactNode
  description?: ReactNode
  size?: AdaptiveSheetSize
  desktopVariant?: AdaptiveSheetDesktopVariant
  busy?: boolean
  closeLabel?: string
  hideHeader?: boolean
  footer?: ReactNode
  className?: string
  bodyClassName?: string
  initialFocus?: SheetInitialFocus
  finalFocus?: SheetFinalFocus
  ref?: Ref<HTMLDivElement>
  children?: ReactNode
}

export function AdaptiveSheet({
  open,
  onOpenChange,
  title,
  description,
  size = 'md',
  desktopVariant = 'center',
  busy = false,
  closeLabel = '关闭',
  hideHeader = false,
  footer,
  className,
  bodyClassName,
  initialFocus,
  finalFocus,
  ref,
  children,
}: AdaptiveSheetProps) {
  const hasBody = children !== undefined && children !== null && children !== false
  const hasFooter = footer !== undefined && footer !== null && footer !== false

  return (
    <AdaptiveSheetRoot
      open={open}
      onOpenChange={onOpenChange}
      size={size}
      desktopVariant={desktopVariant}
      busy={busy}
      closeLabel={closeLabel}
      className={className}
      initialFocus={initialFocus}
      finalFocus={finalFocus}
      ref={ref}
    >
      <AdaptiveSheetHeader
        title={title}
        description={description}
        closeLabel={closeLabel}
        srOnly={hideHeader}
      />
      {hasBody ? (
        <AdaptiveSheetBody
          noHeader={hideHeader}
          hasFooter={hasFooter}
          className={bodyClassName}
        >
          {children}
        </AdaptiveSheetBody>
      ) : null}
      {hasFooter ? (
        <AdaptiveSheetFooter compact={!hasBody}>{footer}</AdaptiveSheetFooter>
      ) : null}
    </AdaptiveSheetRoot>
  )
}

AdaptiveSheet.Root = AdaptiveSheetRoot
AdaptiveSheet.Header = AdaptiveSheetHeader
AdaptiveSheet.Body = AdaptiveSheetBody
AdaptiveSheet.Footer = AdaptiveSheetFooter
AdaptiveSheet.Close = AdaptiveSheetClose

export type ConfirmSheetProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: ReactNode
  description?: ReactNode
  confirmLabel: ReactNode
  cancelLabel?: ReactNode
  tone?: ConfirmSheetTone
  busy?: boolean
  confirmDisabled?: boolean
  onConfirm: () => void | Promise<void>
  closeLabel?: string
  className?: string
  children?: ReactNode
}

export function ConfirmSheet({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  cancelLabel = '取消',
  tone = 'primary',
  busy = false,
  confirmDisabled = false,
  onConfirm,
  closeLabel = '关闭',
  className,
  children,
}: ConfirmSheetProps) {
  const hasChildren = children !== undefined && children !== null && children !== false

  const handleCancel = useCallback(() => {
    if (!busy) {
      onOpenChange(false)
    }
  }, [busy, onOpenChange])

  const handleConfirm = useCallback(() => {
    if (!busy && !confirmDisabled) {
      void onConfirm()
    }
  }, [busy, confirmDisabled, onConfirm])

  return (
    <AdaptiveSheet
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description={description}
      size="sm"
      desktopVariant="center"
      busy={busy}
      closeLabel={closeLabel}
      className={className}
      footer={
        <div className={styles.confirmActions}>
          <button
            type="button"
            className={styles.confirmCancelButton}
            data-autofocus={tone === 'danger' ? '' : undefined}
            disabled={busy}
            onClick={handleCancel}
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            data-tone={tone}
            className={joinClasses(
              styles.confirmActionButton,
              tone === 'danger' ? `${styles.confirmDanger} danger` : styles.confirmPrimary,
            )}
            disabled={busy || confirmDisabled}
            aria-busy={busy || undefined}
            onClick={handleConfirm}
          >
            {confirmLabel}
          </button>
        </div>
      }
    >
      {hasChildren ? <div className={styles.confirmBody}>{children}</div> : null}
    </AdaptiveSheet>
  )
}
