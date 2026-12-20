import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import { useLocation } from 'react-router-dom'
import { AnimatePresence, LayoutGroup, m, useReducedMotion, type Transition } from 'motion/react'
import { CredentialHealthPanel } from '../components/CredentialHealthPanel'
import { DataDeletionPanel } from '../components/DataDeletionPanel'
import { Icon } from '../components/Icon'
import { PageHeader } from '../components/PageHeader'
import { ResourceError, ResourceLoading } from '../components/ResourceState'
import { WorkspaceCodeEntry } from '../components/WorkspaceCodeEntry'
import { WorkspaceXCredentialPanel } from '../components/WorkspaceXCredentialPanel'
import { XUsagePanel } from '../components/XUsagePanel'
import { AdaptiveSheet } from '../components/ui/AdaptiveSheet'
import { GroupedList, GroupedRow, GroupedSection } from '../components/ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from '../components/ui/SegmentedControl'
import {
  fetchTemplate,
  fetchWorkspaceSettings,
  fetchWorkspaceXCredential,
  saveTemplate,
  saveWorkspaceSettings,
  type AuthSession,
  type TemplateLayout,
  type WorkspaceRole,
  type WorkspaceSettings,
  type WorkspaceXCredentialStatus,
} from '../lib/api'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { useResource } from '../lib/useResource'
import './SettingsPage.css'

type TimezoneOption = {
  value: string
  label: string
  keywords: readonly string[]
}

const PRIMARY_TIMEZONE_PRESETS: readonly TimezoneOption[] = [
  { value: 'Asia/Shanghai', label: '北京时间', keywords: ['beijing', 'shanghai', 'china', '中国', '上海', '北京', 'utc+8'] },
  { value: 'Asia/Tokyo', label: '东京时间', keywords: ['tokyo', 'japan', '日本', '东京', 'utc+9'] },
  { value: 'Asia/Singapore', label: '新加坡', keywords: ['singapore', '新加坡', 'utc+8'] },
  { value: 'Europe/London', label: '伦敦', keywords: ['london', 'uk', '英国', '伦敦', 'gmt', 'utc+0'] },
  { value: 'America/New_York', label: '纽约', keywords: ['new york', 'new_york', 'us', '美东', '纽约', 'utc-5', 'utc-4'] },
  { value: 'UTC', label: 'UTC', keywords: ['utc', 'gmt', '协调世界时', 'utc+0'] },
]

const EXTRA_TIMEZONE_OPTIONS: readonly TimezoneOption[] = [
  { value: 'Asia/Hong_Kong', label: '香港时间', keywords: ['hong kong', 'hong_kong', 'hk', '香港', 'utc+8'] },
  { value: 'Asia/Taipei', label: '台北时间', keywords: ['taipei', 'taiwan', '台北', '台湾', 'utc+8'] },
  { value: 'Asia/Seoul', label: '首尔时间', keywords: ['seoul', 'korea', '首尔', '韩国', 'utc+9'] },
  { value: 'Europe/Berlin', label: '柏林时间', keywords: ['berlin', 'germany', '柏林', '德国', 'cet'] },
  { value: 'Europe/Paris', label: '巴黎时间', keywords: ['paris', 'france', '巴黎', '法国', 'cet'] },
  { value: 'America/Chicago', label: '芝加哥时间', keywords: ['chicago', 'central', '芝加哥', '美中'] },
  { value: 'America/Los_Angeles', label: '太平洋时间', keywords: ['los angeles', 'los_angeles', 'sf', '旧金山', '洛杉矶', '太平洋', '美西'] },
  { value: 'Australia/Sydney', label: '悉尼时间', keywords: ['sydney', 'australia', '悉尼', '澳洲'] },
]

const ALL_KNOWN_TIMEZONES: readonly TimezoneOption[] = [
  ...PRIMARY_TIMEZONE_PRESETS,
  ...EXTRA_TIMEZONE_OPTIONS,
]

const TIMEZONE_DISPLAY_NAMES: Record<string, string> = Object.fromEntries(
  ALL_KNOWN_TIMEZONES.map((option) => [option.value, option.label]),
)

const FORMAT_OPTIONS_BASE: ReadonlyArray<SegmentedOption<TemplateLayout>> = [
  { value: 'auto', label: '自动合并' },
  { value: 'text_first', label: '正文优先' },
]

const FORMAT_BUBBLE_SPRING: Transition = {
  type: 'spring',
  stiffness: 420,
  damping: 34,
}

const FORMAT_BUBBLE_REDUCED_TRANSITION: Transition = {
  duration: 0.15,
}

const MINI_BUBBLE_RADIUS = {
  borderTopLeftRadius: 10,
  borderTopRightRadius: 10,
  borderBottomRightRadius: 10,
  borderBottomLeftRadius: 4,
} as const

function detectLocalTimezone(): string | null {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
    return typeof zone === 'string' && zone.trim() ? zone.trim() : null
  } catch {
    return null
  }
}

function resolveCanonicalTimezone(input: string): string | null {
  const trimmed = input.trim()
  if (!trimmed) return null
  const known = ALL_KNOWN_TIMEZONES.find((item) => item.value.toLowerCase() === trimmed.toLowerCase())
  if (known) return known.value
  try {
    const resolved = new Intl.DateTimeFormat('en-US', { timeZone: trimmed }).resolvedOptions().timeZone
    return typeof resolved === 'string' && resolved.trim() ? resolved.trim() : trimmed
  } catch {
    return null
  }
}

function formatTimezoneOffset(timeZone: string, now: Date): string {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone,
      timeZoneName: 'shortOffset',
    }).formatToParts(now)
    const rawOffset = parts.find((part) => part.type === 'timeZoneName')?.value ?? ''
    if (rawOffset === 'GMT' || rawOffset === 'UTC') return 'UTC+0'
    if (rawOffset.startsWith('GMT')) return `UTC${rawOffset.slice(3).replace('-', '−')}`
    return rawOffset
  } catch {
    return ''
  }
}

function formatTimezoneRowValue(timeZone: string, now: Date): string {
  const zone = timeZone.trim()
  if (!zone) return '未设置'
  const title = TIMEZONE_DISPLAY_NAMES[zone] ?? zone
  if (zone === 'UTC') return 'UTC'
  const offsetText = formatTimezoneOffset(zone, now)
  return offsetText ? `${title} · ${offsetText}` : title
}

function formatTimezonePreview(timeZone: string, now: Date): { title: string; detail: string; valid: boolean } {
  const zone = timeZone.trim()
  if (!zone) return { title: '未设置时区', detail: '请选择或输入 IANA 时区', valid: false }
  const title = TIMEZONE_DISPLAY_NAMES[zone] ?? zone
  try {
    const timeText = new Intl.DateTimeFormat('zh-CN', {
      timeZone: zone,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(now)
    const offsetText = formatTimezoneOffset(zone, now)
    return {
      title,
      detail: offsetText ? `${offsetText} · 现在 ${timeText}` : `现在 ${timeText}`,
      valid: true,
    }
  } catch {
    return { title, detail: '请输入有效的 IANA 时区名称', valid: false }
  }
}

function formatModeBadgeText(status: WorkspaceXCredentialStatus | null): string | undefined {
  if (!status) return undefined
  if (status.mode === 'no_api_public' || status.mode === 'no_api_rss') return '免 API 采集'
  if (status.mode === 'hybrid') return status.configured ? '混合采集 · 官方优先' : '混合采集 · 公开来源'
  if (status.mode === 'official_api') return status.configured ? '官方 API' : '待配置'
  if (status.required === false) return status.configured ? '混合采集' : '免 API 采集'
  return status.configured ? '已配置凭证' : '待配置'
}

export type SettingsPageProps = {
  workspaceId: string
  demo?: boolean
  role: WorkspaceRole
  notify: (message: string) => void
  onSaved: (workspaceId: string, settings: WorkspaceSettings) => void
  onDeleted: () => void
  isPlatformOwner?: boolean
  workspaceName?: string
  onCreated?: (session: AuthSession) => void
  onSessionExpired?: () => void
}

export function SettingsPage(props: SettingsPageProps) {
  return <SettingsPageContent key={props.workspaceId} {...props} />
}

function SettingsPageContent({
  workspaceId,
  demo = false,
  role,
  notify,
  onSaved,
  onDeleted,
  isPlatformOwner = false,
  workspaceName,
  onCreated,
  onSessionExpired,
}: SettingsPageProps) {
  const location = useLocation()
  const reducedMotion = Boolean(useReducedMotion())
  const bubbleTransition = reducedMotion ? FORMAT_BUBBLE_REDUCED_TRANSITION : FORMAT_BUBBLE_SPRING
  const alive = useRef(true)
  const formatReqSeq = useRef(0)
  const pendingSavesRef = useRef({ tz: false, format: false })
  const formatAnchorRef = useRef<{ cancelled: boolean; handled: boolean } | null>(null)
  const tzTriggerRef = useRef<HTMLElement>(null)
  const codeTriggerRef = useRef<HTMLElement>(null)
  const diagnosticsTriggerRef = useRef<HTMLElement>(null)

  const loadSettings = useCallback(() => fetchWorkspaceSettings(workspaceId), [workspaceId])
  const { data, setData, error, loading, reload } = useResource(loadSettings)

  const loadTemplate = useCallback(async (): Promise<TemplateLayout | null> => {
    try {
      const result = await fetchTemplate(workspaceId)
      return result && (result.layout === 'auto' || result.layout === 'text_first')
        ? result.layout
        : null
    } catch {
      return null
    }
  }, [workspaceId])
  const { data: loadedLayout, setData: setLoadedLayout } = useResource(loadTemplate)

  const loadCredential = useCallback(async (): Promise<WorkspaceXCredentialStatus | null> => {
    try {
      const result = await fetchWorkspaceXCredential(workspaceId)
      return result && typeof result.configured === 'boolean' ? result : null
    } catch {
      return null
    }
  }, [workspaceId])
  const { data: credStatus, reload: reloadCredential } = useResource(loadCredential)

  const [now, setNow] = useState(() => new Date())

  // Inline workspace name state
  const [nameDraft, setNameDraft] = useState<string | null>(null)
  const [nameSaving, setNameSaving] = useState(false)
  const [nameSaveError, setNameSaveError] = useState('')

  // Timezone sheet state
  const [tzSheetOpen, setTzSheetOpen] = useState(false)
  const [tzDraft, setTzDraft] = useState('')
  const [tzQuery, setTzQuery] = useState('')
  const [tzSaving, setTzSaving] = useState(false)
  const [tzSaveError, setTzSaveError] = useState('')

  // Inline format state
  const [optimisticLayout, setOptimisticLayout] = useState<TemplateLayout | null>(null)
  const [formatSaving, setFormatSaving] = useState(false)
  const [formatSaveError, setFormatSaveError] = useState('')

  // Secondary sheets state
  const [codeSheetOpen, setCodeSheetOpen] = useState(false)
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false)
  const [dismissedHashKey, setDismissedHashKey] = useState<string | null>(null)

  const canManage = role === 'owner'
  const canManageTemplate = role === 'owner' || role === 'admin'

  const currentName = nameDraft ?? data?.name ?? ''
  const trimmedName = currentName.trim()
  const nameChanged = Boolean(data && nameDraft !== null && nameDraft !== data.name)
  const activeSpaceName = data?.name || workspaceName || '当前空间'
  const activeTimezone = data?.timezone || 'Asia/Shanghai'
  const activeLayout: TemplateLayout = optimisticLayout ?? loadedLayout ?? 'auto'
  const modeBadgeText = formatModeBadgeText(credStatus)

  const hashRequestsDiagnostics =
    location.hash === '#x-credential' && dismissedHashKey !== location.key
  const isDiagnosticsSheetOpen = diagnosticsOpen || hashRequestsDiagnostics

  const { markSaved } = useUnsavedChanges(nameChanged, nameSaving || tzSaving || formatSaving)

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 60_000)
    return () => window.clearInterval(timer)
  }, [])

  // Deep-link smooth scroll for /templates -> /settings#format redirect
  useEffect(() => {
    if (location.hash !== '#format') {
      formatAnchorRef.current = null
      return
    }
    const request = { cancelled: false, handled: false }
    formatAnchorRef.current = request
    const cancel = () => {
      request.cancelled = true
    }
    document.addEventListener('pointerdown', cancel, true)
    document.addEventListener('keydown', cancel, true)
    return () => {
      document.removeEventListener('pointerdown', cancel, true)
      document.removeEventListener('keydown', cancel, true)
    }
  }, [location.key, location.hash])

  useEffect(() => {
    const request = formatAnchorRef.current
    if (loading || !request || request.handled || request.cancelled) return
    request.handled = true
    document.getElementById('format')?.scrollIntoView({ block: 'center' })
  }, [loading, location.key, location.hash])

  const handleDiagnosticsOpenChange = useCallback(
    (nextOpen: boolean) => {
      setDiagnosticsOpen(nextOpen)
      if (!nextOpen) {
        if (location.hash === '#x-credential') {
          setDismissedHashKey(location.key)
        }
        reloadCredential()
      }
    },
    [location.hash, location.key, reloadCredential],
  )

  const handleCredentialNotify = useCallback(
    (message: string) => {
      notify(message)
      reloadCredential()
    },
    [notify, reloadCredential],
  )

  const handleTzSheetOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen && tzSaving) return
      setTzSheetOpen(nextOpen)
    },
    [tzSaving],
  )

  function openTimezoneSheet() {
    if (!data) return
    setTzDraft(data.timezone)
    setTzQuery('')
    setTzSaveError('')
    setTzSheetOpen(true)
  }

  async function saveName(event: FormEvent) {
    event.preventDefault()
    if (!data || !canManage || nameSaving || !trimmedName || !nameChanged) return
    setNameSaving(true)
    setNameSaveError('')
    try {
      const updated = await saveWorkspaceSettings(workspaceId, {
        name: trimmedName,
        timezone: data.timezone,
      })
      onSaved(workspaceId, updated)
      if (!alive.current) return
      setData(updated)
      setNameDraft(null)
      if (!pendingSavesRef.current.tz && !pendingSavesRef.current.format) {
        markSaved()
      }
      notify('空间名称已保存。')
    } catch (reason) {
      if (!alive.current) return
      setNameSaveError(reason instanceof Error ? reason.message : '空间名称保存失败，请重试')
    } finally {
      if (alive.current) setNameSaving(false)
    }
  }

  function handleTzQueryChange(rawValue: string) {
    setTzQuery(rawValue)
    if (tzSaveError) setTzSaveError('')
    const canonical = resolveCanonicalTimezone(rawValue)
    if (canonical) {
      setTzDraft(canonical)
    }
  }

  async function saveTimezone() {
    if (!data || !canManage || tzSaving) return
    const canonical = resolveCanonicalTimezone(tzDraft)
    if (!canonical || canonical === data.timezone) return
    pendingSavesRef.current.tz = true
    setTzSaving(true)
    setTzSaveError('')
    try {
      const updated = await saveWorkspaceSettings(workspaceId, {
        name: data.name,
        timezone: canonical,
      })
      onSaved(workspaceId, updated)
      if (!alive.current) return
      setData(updated)
      setTzSheetOpen(false)
      notify('时区已更新。')
    } catch (reason) {
      if (!alive.current) return
      setTzSaveError(reason instanceof Error ? reason.message : '时区保存失败，请重试')
    } finally {
      pendingSavesRef.current.tz = false
      if (alive.current) setTzSaving(false)
    }
  }

  async function handleFormatChange(nextLayout: TemplateLayout) {
    if (!canManageTemplate || nextLayout === activeLayout) return
    const seq = ++formatReqSeq.current
    setOptimisticLayout(nextLayout)
    pendingSavesRef.current.format = true
    setFormatSaving(true)
    setFormatSaveError('')
    try {
      const updated = await saveTemplate(workspaceId, nextLayout)
      if (!alive.current || seq !== formatReqSeq.current) return
      const resolvedLayout =
        updated && (updated.layout === 'auto' || updated.layout === 'text_first')
          ? updated.layout
          : nextLayout
      setLoadedLayout(resolvedLayout)
      setOptimisticLayout(null)
      notify('转发格式已更新')
    } catch (reason) {
      if (!alive.current || seq !== formatReqSeq.current) return
      setOptimisticLayout(null)
      setFormatSaveError(reason instanceof Error ? reason.message : '转发格式保存失败，请重试')
    } finally {
      if (seq === formatReqSeq.current) {
        pendingSavesRef.current.format = false
        if (alive.current) setFormatSaving(false)
      }
    }
  }

  const localTimezone = useMemo(() => detectLocalTimezone(), [])

  const visibleTimezoneOptions = useMemo(() => {
    const query = tzQuery.trim().toLowerCase()
    const basePresets: TimezoneOption[] = [...PRIMARY_TIMEZONE_PRESETS]
    if (
      localTimezone &&
      !basePresets.some((option) => option.value === localTimezone)
    ) {
      basePresets.push({
        value: localTimezone,
        label: `${TIMEZONE_DISPLAY_NAMES[localTimezone] ?? localTimezone}（本机）`,
        keywords: ['本机', 'local', localTimezone.toLowerCase()],
      })
    }

    if (!query) {
      if (tzDraft && !basePresets.some((option) => option.value === tzDraft)) {
        basePresets.unshift({
          value: tzDraft,
          label: TIMEZONE_DISPLAY_NAMES[tzDraft] ?? tzDraft,
          keywords: [tzDraft.toLowerCase()],
        })
      }
      return basePresets
    }

    const pool: TimezoneOption[] = [...ALL_KNOWN_TIMEZONES]
    if (localTimezone && !pool.some((option) => option.value === localTimezone)) {
      pool.push({
        value: localTimezone,
        label: `${TIMEZONE_DISPLAY_NAMES[localTimezone] ?? localTimezone}（本机）`,
        keywords: ['本机', 'local', localTimezone.toLowerCase()],
      })
    }

    const matched = pool.filter(
      (option) =>
        option.label.toLowerCase().includes(query) ||
        option.value.toLowerCase().includes(query) ||
        option.keywords.some((keyword) => keyword.includes(query)),
    )

    const customCanonical = resolveCanonicalTimezone(tzQuery)
    if (customCanonical && !matched.some((option) => option.value === customCanonical)) {
      matched.unshift({
        value: customCanonical,
        label: TIMEZONE_DISPLAY_NAMES[customCanonical] ?? customCanonical,
        keywords: [customCanonical.toLowerCase()],
      })
    }

    return matched
  }, [tzQuery, tzDraft, localTimezone])

  const tzDraftPreview = formatTimezonePreview(tzDraft || activeTimezone, now)
  const resolvedTzDraft = resolveCanonicalTimezone(tzDraft)
  const canSaveTz = Boolean(
    data &&
      canManage &&
      !tzSaving &&
      resolvedTzDraft &&
      resolvedTzDraft !== data.timezone,
  )

  function handleTzInputKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Enter' && canSaveTz) {
      event.preventDefault()
      void saveTimezone()
    }
  }

  const formatOptions = useMemo<ReadonlyArray<SegmentedOption<TemplateLayout>>>(
    () =>
      FORMAT_OPTIONS_BASE.map((option) => ({
        ...option,
        disabled: !canManageTemplate,
      })),
    [canManageTemplate],
  )

  const formatStatusLabel = formatSaving
    ? '保存中…'
    : !canManageTemplate
      ? '仅管理员可改'
      : activeLayout === 'auto'
        ? '1 条合并'
        : '先发正文'

  return (
    <div className="settings-page">
      <PageHeader
        title="设置"
        description={`空间「${activeSpaceName}」`}
      />

      <div className="settings-grid">
        <div className="settings-col-primary">
          {loading && <ResourceLoading label="正在读取工作空间设置…" />}
          {!loading && error && <ResourceError message={error} retry={reload} />}
          {!loading && !error && data && (
            <GroupedSection
              title="转发"
              titleId="settings-forward-group"
              className="settings-section"
              footer={
                !canManage ? (
                  <p className="permission-note settings-section-note">
                    只有工作空间所有者可以修改空间名称与时区。
                  </p>
                ) : undefined
              }
            >
              <GroupedList inset="icon">
                <form
                  className="settings-name-form"
                  data-has-icon="true"
                  onSubmit={(event) => void saveName(event)}
                >
                  <div className="settings-name-row">
                    <span className="settings-leading-icon" aria-hidden="true">
                      <Icon name="edit" size={20} />
                    </span>
                    <label className="settings-row-label" htmlFor="workspace-name-input">
                      空间名称
                    </label>
                    <input
                      id="workspace-name-input"
                      className="settings-inline-input"
                      name="workspaceName"
                      aria-label="工作空间名称"
                      placeholder="例如：产品观察站"
                      value={currentName}
                      data-dirty={nameChanged ? 'true' : undefined}
                      onChange={(event) => {
                        setNameDraft(event.target.value)
                        if (nameSaveError) setNameSaveError('')
                      }}
                      onKeyDown={(event) => {
                        if (event.key === 'Escape' && nameChanged && !nameSaving) {
                          setNameDraft(null)
                          setNameSaveError('')
                        }
                      }}
                      required
                      maxLength={120}
                      disabled={!canManage || nameSaving}
                      autoComplete="off"
                      enterKeyHint="done"
                    />
                  </div>

                  {(nameChanged || nameSaveError) && (
                    <div className="settings-name-contextual">
                      {nameSaveError && (
                        <p role="alert" className="inline-error settings-inline-error">
                          {nameSaveError}
                        </p>
                      )}
                      {nameChanged && (
                        <div className="settings-name-actions-row">
                          <span className="settings-dirty-indicator" aria-live="polite">
                            <span className="settings-dirty-dot" aria-hidden="true" />
                            未保存更改
                          </span>
                          <div className="settings-name-buttons">
                            <button
                              className="btn btn-ghost settings-name-btn"
                              type="button"
                              disabled={nameSaving}
                              onClick={() => {
                                setNameDraft(null)
                                setNameSaveError('')
                              }}
                            >
                              撤销
                            </button>
                            <button
                              className="btn btn-primary settings-name-btn"
                              type="submit"
                              disabled={!canManage || nameSaving || !trimmedName}
                            >
                              {nameSaving ? (
                                <>
                                  <Icon name="loading" size={16} motion="spin" />
                                  保存中…
                                </>
                              ) : (
                                '保存'
                              )}
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </form>

                <GroupedRow
                  ref={tzTriggerRef}
                  as="button"
                  icon="globe"
                  title="时区"
                  value={formatTimezoneRowValue(data.timezone, now)}
                  disclosure
                  onClick={openTimezoneSheet}
                />

                <div id="format" className="settings-format-cell" data-has-icon="true">
                  <div className="settings-format-head">
                    <div className="settings-format-label-group">
                      <span className="settings-leading-icon" aria-hidden="true">
                        <Icon name="template" size={20} />
                      </span>
                      <span className="settings-row-label">转发格式</span>
                      <span className="settings-format-status" aria-live="polite">
                        {formatStatusLabel}
                      </span>
                    </div>
                    <SegmentedControl
                      layoutId="settings-format-mode"
                      ariaLabel="转发格式"
                      size="sm"
                      value={activeLayout}
                      onChange={(value) => void handleFormatChange(value)}
                      options={formatOptions}
                      className="settings-format-segmented"
                    />
                  </div>

                  <div className="settings-format-preview" aria-label="转发格式预览">
                    <LayoutGroup id="settings-format-preview-bubbles">
                      <div className="settings-format-bubbles">
                        <AnimatePresence mode={reducedMotion ? 'sync' : 'popLayout'} initial={false}>
                          {activeLayout === 'text_first' && (
                            <m.div
                              key="text-bubble"
                              layout={!reducedMotion}
                              initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.96, y: -6 }}
                              animate={reducedMotion ? { opacity: 1 } : { opacity: 1, scale: 1, y: 0 }}
                              exit={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.96, y: -6 }}
                              transition={bubbleTransition}
                              style={MINI_BUBBLE_RADIUS}
                              className="settings-mini-bubble settings-mini-bubble--text"
                            >
                              <span className="settings-mini-text">正文内容独立发送</span>
                              <span className="settings-mini-link">
                                查看原帖 <Icon name="external" size={14} />
                              </span>
                            </m.div>
                          )}

                          <m.div
                            key="media-bubble"
                            layout={!reducedMotion}
                            transition={bubbleTransition}
                            style={MINI_BUBBLE_RADIUS}
                            className="settings-mini-bubble settings-mini-bubble--media"
                          >
                            <m.span
                              layout={reducedMotion ? false : 'position'}
                              transition={bubbleTransition}
                              className="settings-mini-media-chip"
                            >
                              <Icon name="image" size={14} />
                              <span>{activeLayout === 'auto' ? '附图' : '附图 / 视频'}</span>
                            </m.span>
                            {activeLayout === 'auto' && (
                              <m.span
                                key="merged-copy"
                                layout={reducedMotion ? false : 'position'}
                                initial={{ opacity: 0 }}
                                animate={{ opacity: 1 }}
                                transition={bubbleTransition}
                                className="settings-mini-merged-copy"
                              >
                                <span className="settings-mini-text">正文与附图合并发送</span>
                                <span className="settings-mini-link">
                                  原帖 <Icon name="external" size={14} />
                                </span>
                              </m.span>
                            )}
                          </m.div>
                        </AnimatePresence>
                      </div>
                    </LayoutGroup>
                  </div>

                  {formatSaveError && (
                    <p role="alert" className="inline-error settings-format-error">
                      {formatSaveError}
                    </p>
                  )}
                </div>

                <GroupedRow
                  to="/sources"
                  icon="source"
                  title="X 账号"
                  disclosure
                />
                <GroupedRow
                  to="/channels"
                  icon="channel"
                  title="Telegram 频道"
                  disclosure
                />
              </GroupedList>
            </GroupedSection>
          )}
        </div>

        <div className="settings-col-secondary">
          <GroupedSection
            title="协作"
            titleId="settings-collab-group"
            className="settings-section"
          >
            <GroupedList inset="icon">
              <GroupedRow
                to="/members"
                icon="members"
                title="成员管理"
                disclosure
              />
              {!demo && (
                <GroupedRow
                  ref={codeTriggerRef}
                  as="button"
                  icon="key"
                  title="使用空间开通码"
                  disclosure
                  onClick={() => setCodeSheetOpen(true)}
                />
              )}
            </GroupedList>
          </GroupedSection>

          <GroupedSection
            id="account-data"
            title="高级与账户"
            titleId="settings-advanced-group"
            className="settings-section"
          >
            <GroupedList inset="icon">
              <GroupedRow
                ref={diagnosticsTriggerRef}
                as="button"
                id="x-credential"
                icon="bolt"
                title="采集与系统诊断"
                value={modeBadgeText}
                disclosure
                onClick={() => setDiagnosticsOpen(true)}
              />
              {isPlatformOwner && (
                <GroupedRow
                  to="/admin"
                  icon="permissions"
                  title="平台管理"
                  disclosure
                />
              )}
              <DataDeletionPanel onDeleted={onDeleted} />
            </GroupedList>
          </GroupedSection>
        </div>
      </div>

      <AdaptiveSheet
        open={tzSheetOpen}
        onOpenChange={handleTzSheetOpenChange}
        title="选择时区"
        size="md"
        busy={tzSaving}
        finalFocus={tzTriggerRef}
        bodyClassName="settings-tz-sheet-body"
        footer={
          <div className="settings-sheet-actions">
            <button
              className="btn btn-secondary settings-sheet-btn"
              type="button"
              disabled={tzSaving}
              onClick={() => setTzSheetOpen(false)}
            >
              取消
            </button>
            <button
              className="btn btn-primary settings-sheet-btn"
              type="button"
              disabled={!canSaveTz}
              onClick={() => void saveTimezone()}
            >
              {tzSaving ? (
                <>
                  <Icon name="loading" size={16} motion="spin" />
                  保存中…
                </>
              ) : (
                '保存'
              )}
            </button>
          </div>
        }
      >
        <div className="settings-tz-preview-card">
          <div className="settings-tz-preview-head">
            <strong className="settings-tz-preview-title">{tzDraftPreview.title}</strong>
            <span className="settings-tz-preview-clock">{tzDraftPreview.detail}</span>
          </div>
          <span className="settings-tz-preview-iana">{resolvedTzDraft ?? (tzDraft || activeTimezone)}</span>
        </div>

        {!canManage && (
          <p className="permission-note settings-section-note">
            只有工作空间所有者可以修改时区。
          </p>
        )}

        <div className="settings-tz-search-wrap" data-base-ui-swipe-ignore="">
          <label className="sr-only" htmlFor="settings-tz-search-input">
            搜索或输入 IANA 时区
          </label>
          <div className="settings-tz-search-shell">
            <span className="settings-tz-search-icon" aria-hidden="true">
              <Icon name="search" size={16} />
            </span>
            <input
              id="settings-tz-search-input"
              className="settings-tz-search-input"
              type="text"
              name="timezone"
              list="settings-timezone-options"
              value={tzQuery}
              onChange={(event) => handleTzQueryChange(event.target.value)}
              onKeyDown={handleTzInputKeyDown}
              placeholder="搜索城市或 IANA 时区"
              maxLength={64}
              disabled={!canManage || tzSaving}
              spellCheck={false}
              autoComplete="off"
              autoCapitalize="none"
              enterKeyHint="done"
            />
            {tzQuery && (
              <button
                type="button"
                className="settings-tz-clear-btn"
                aria-label="清空搜索"
                disabled={!canManage || tzSaving}
                onClick={() => setTzQuery('')}
              >
                <Icon name="close" size={14} />
              </button>
            )}
          </div>
          <datalist id="settings-timezone-options">
            {ALL_KNOWN_TIMEZONES.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </datalist>
        </div>

        {visibleTimezoneOptions.length > 0 ? (
          <GroupedList className="settings-tz-list">
            {visibleTimezoneOptions.map((option) => {
              const selected = (resolvedTzDraft ?? tzDraft) === option.value
              const offsetText = formatTimezoneOffset(option.value, now)
              const subtitle =
                option.value === 'UTC'
                  ? 'UTC+0'
                  : offsetText
                    ? `${option.value} · ${offsetText}`
                    : option.value
              return (
                <button
                  key={option.value}
                  type="button"
                  className="settings-tz-option"
                  aria-pressed={selected}
                  data-selected={selected ? 'true' : undefined}
                  disabled={!canManage || tzSaving}
                  onClick={() => {
                    setTzDraft(option.value)
                    setTzSaveError('')
                  }}
                >
                  <span className="settings-tz-option-copy">
                    <span className="settings-tz-option-label">{option.label}</span>
                    <span className="settings-tz-option-sub">{subtitle}</span>
                  </span>
                  <span className="settings-tz-option-check" aria-hidden="true">
                    {selected && <Icon name="check" size={16} weight="bold" />}
                  </span>
                </button>
              )
            })}
          </GroupedList>
        ) : (
          <p className="settings-tz-empty">
            未匹配到常用时区；请输入完整 IANA 名称（如 Europe/Berlin）。
          </p>
        )}

        <p className="settings-section-note">
          按 IANA 时区显示后台记录时间，不改动 Telegram 消息正文。
        </p>

        {tzSaveError && (
          <p role="alert" className="inline-error settings-inline-error">
            {tzSaveError}
          </p>
        )}
      </AdaptiveSheet>

      <AdaptiveSheet
        open={codeSheetOpen}
        onOpenChange={setCodeSheetOpen}
        title="使用空间开通码"
        size="sm"
        finalFocus={codeTriggerRef}
      >
        <WorkspaceCodeEntry
          compact
          onCreated={(session) => {
            setCodeSheetOpen(false)
            if (onCreated) onCreated(session)
            else notify('新工作空间已创建。')
          }}
          onSessionExpired={onSessionExpired ?? onDeleted}
        />
      </AdaptiveSheet>

      <AdaptiveSheet
        open={isDiagnosticsSheetOpen}
        onOpenChange={handleDiagnosticsOpenChange}
        title="采集与系统诊断"
        size="lg"
        finalFocus={diagnosticsTriggerRef}
        bodyClassName="settings-diagnostics-body"
      >
        <div className="settings-diagnostics-stack">
          {demo ? (
            <p className="form-note">本机体验使用虚构帖子，不连接真实账号，也无需填写凭据。</p>
          ) : (
            <WorkspaceXCredentialPanel
              workspaceId={workspaceId}
              role={role}
              notify={handleCredentialNotify}
            />
          )}
          {isPlatformOwner && (
            <>
              <CredentialHealthPanel timezone={activeTimezone} />
              <XUsagePanel timezone={activeTimezone} />
            </>
          )}
        </div>
      </AdaptiveSheet>
    </div>
  )
}
