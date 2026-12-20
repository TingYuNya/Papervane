import { type FormEvent, type PointerEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Avatar } from '../components/Avatar'
import { RuleSamplePreview } from '../components/RuleSamplePreview'
import { Icon } from '../components/Icon'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { ConfirmSheet } from '../components/ui/AdaptiveSheet'
import { Disclosure } from '../components/ui/Disclosure'
import { GroupedList, GroupedRow, GroupedSection } from '../components/ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from '../components/ui/SegmentedControl'
import {
  ApiError,
  createSubscription,
  createXSource,
  deleteSubscription,
  fetchChannels,
  fetchSubscriptions,
  fetchWorkspaceOverview,
  fetchWorkspaceXCredential,
  fetchXSources,
  setSubscriptionStatus,
  updateSubscription,
  type Subscription,
  type TelegramChannel,
  type WorkspaceOverview,
  type WorkspaceRole,
  type WorkspaceXCredentialStatus,
  type XSource,
} from '../lib/api'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { useDialogFocus } from '../lib/useDialogFocus'
import { MEDIA_QUERIES, useMediaQuery } from '../lib/useMediaQuery'
import './RulesPage.css'

type RulePresetKey = 'all' | 'originals' | 'pure' | 'media'
type ActiveRulePreset = RulePresetKey | 'custom'
type RuleStatusFilter = '全部状态' | '运行中' | '已暂停'

function joinChinese(items: string[]) {
  if (items.length <= 1) return items[0] ?? ''
  return `${items.slice(0, -1).join('、')}和${items.at(-1)}`
}

function getRuleTypes(rule: Subscription) {
  return [
    rule.include_originals && '原帖',
    rule.include_quotes && '引用帖',
    rule.include_replies && '回复',
    rule.include_reposts && '转帖',
  ].filter((item): item is string => Boolean(item))
}

function requiredMedia(rule: Pick<Subscription, 'require_image' | 'require_video'>) {
  if (rule.require_image && rule.require_video) return '需照片和视频'
  if (rule.require_video) return '需视频'
  return rule.require_image ? '需照片' : ''
}

function mediaCondition(rule: Pick<Subscription, 'require_image' | 'require_video'>) {
  const label = requiredMedia(rule)
  return label ? `（${label}）` : ''
}

function describeRule(rule: Subscription) {
  const types = getRuleTypes(rule)
  const typeText = types.length === 1 && types[0] === '原帖' ? '只转原帖' : joinChinese(types)
  const filterText = mediaCondition(rule)
  const mediaText = rule.include_images ? '带图片和视频' : '仅文字'
  return `${typeText}${filterText} · ${mediaText}`
}

function describeRuleScope(rule: Subscription) {
  const types = getRuleTypes(rule)
  const allFour =
    rule.include_originals && rule.include_quotes && rule.include_replies && rule.include_reposts
  const origAndQuote =
    rule.include_originals && rule.include_quotes && !rule.include_replies && !rule.include_reposts
  const origOnly =
    rule.include_originals && !rule.include_quotes && !rule.include_replies && !rule.include_reposts

  const condition = mediaCondition(rule)
  if (allFour) return condition ? '全部类型' + condition : '全部帖子'
  if (origAndQuote) return '原帖与引用' + condition
  if (origOnly) return condition ? '原帖' + condition : '仅原帖'
  return joinChinese(types) + condition
}

function describeRuleMediaChip(rule: Subscription) {
  if (!rule.include_images) return '仅文字'
  return '含媒体'
}

function describeRuleTypesTile(rule: Subscription) {
  const types = getRuleTypes(rule)
  if (types.length === 4) return '全部帖子'
  return types.join('、') || '未选择'
}

function describeRuleMediaTile(rule: Subscription) {
  const label = requiredMedia(rule)
  if (label) return label + (rule.include_images ? ' · 附媒体' : ' · 仅文字')
  if (!rule.include_images) return '仅文字'
  return '含图片和视频'
}

function describeRuleSentence(rule: Subscription, sourceLabel: string, channelTitle: string) {
  const types = getRuleTypes(rule)
  const typePhrase = joinChinese(types) || '帖子'
  const imageFilterPhrase = mediaCondition(rule)
  const mediaPhrase = rule.include_images ? '，连同图片和视频，' : '（仅文字），'
  const core = `${sourceLabel} 的${typePhrase}${imageFilterPhrase}${mediaPhrase}会自动转发到「${channelTitle}」。`
  return rule.status === 'active' ? core : `当前已暂停。恢复后，${core}`
}

function sourceUnavailableReason(source: XSource) {
  if (source.source_status === 'disabled') return '平台已停用'
  if (source.workspace_status !== 'enabled') return '工作空间已停用'
  if (source.source_status === 'invalid') return '账号无效，需重新添加验证'
  if (source.source_status !== 'active') return '账号尚未验证'
  return ''
}

function channelUnavailableReason(channel: TelegramChannel) {
  if (channel.status === 'disabled') return '频道已停用'
  if (channel.status === 'pending_verification') return '频道尚未绑定验证'
  if (channel.status === 'permission_lost' || !channel.bot_can_post) return '缺少发布权限'
  return ''
}

function describeChannelIssueDetail(channel: TelegramChannel) {
  if (channel.status === 'disabled') return '目标频道已停用，恢复前不会继续投递新帖'
  if (channel.status === 'pending_verification') return '目标频道尚未完成绑定验证，暂无法发布消息'
  if (channel.status === 'permission_lost' || !channel.bot_can_post) return 'Bot 缺少目标频道发布权限，需重新验证'
  return ''
}

function detectRulePreset(options: {
  include_originals: boolean
  include_quotes: boolean
  include_replies: boolean
  include_reposts: boolean
  include_images: boolean
  require_image?: boolean
  require_video?: boolean
}): ActiveRulePreset {
  const requireImg = Boolean(options.require_image)
  if (!options.include_images || options.require_video) return 'custom'
  if (options.include_originals && !options.include_quotes && !options.include_replies &&
      !options.include_reposts && !requireImg) return 'pure'
  if (
    options.include_originals &&
    options.include_quotes &&
    options.include_replies &&
    options.include_reposts &&
    !requireImg
  ) {
    return 'all'
  }
  if (
    options.include_originals &&
    options.include_quotes &&
    !options.include_replies &&
    !options.include_reposts &&
    !requireImg
  ) {
    return 'originals'
  }
  if (
    options.include_originals &&
    options.include_quotes &&
    !options.include_replies &&
    !options.include_reposts &&
    requireImg
  ) {
    return 'media'
  }
  return 'custom'
}

function isValidOverview(value: unknown): value is WorkspaceOverview {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const item = value as Partial<WorkspaceOverview>
  return (
    typeof item.sent_today === 'number' &&
    Boolean(item.delivery_counts) &&
    typeof item.delivery_counts === 'object' &&
    Boolean(item.services) &&
    typeof item.services === 'object'
  )
}

function isValidCredentialStatus(value: unknown): value is WorkspaceXCredentialStatus {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  return typeof (value as Partial<WorkspaceXCredentialStatus>).configured === 'boolean'
}

async function fetchRulesBundle(workspaceId: string, canManage: boolean) {
  const [ruleRows, channelRows, sourceRows, overviewRaw, credentialRaw] = await Promise.all([
    fetchSubscriptions(workspaceId),
    fetchChannels(workspaceId),
    fetchXSources(workspaceId),
    fetchWorkspaceOverview(workspaceId).catch(() => null),
    canManage ? fetchWorkspaceXCredential(workspaceId).catch(() => null) : Promise.resolve(null),
  ])
  return {
    ruleRows,
    channelRows,
    sourceRows,
    overview: isValidOverview(overviewRaw) ? overviewRaw : null,
    credential: isValidCredentialStatus(credentialRaw) ? credentialRaw : null,
  }
}

const contentTypeItems = [
  { key: 'orig', name: 'includeOriginals', label: '原帖', desc: '账号自己发的' },
  { key: 'quote', name: 'includeQuotes', label: '引用帖', desc: '引用并附评论' },
  { key: 'reply', name: 'includeReplies', label: '回复', desc: '回复别人' },
  { key: 'repost', name: 'includeReposts', label: '转帖', desc: '直接转发别人' },
] as const

export function RulesPage({
  workspaceId,
  role,
  notify,
  onReady,
}: {
  workspaceId: string
  role: WorkspaceRole
  timezone?: string
  notify: (message: string) => void
  onReady?: (workspaceId: string) => void
}) {
  const canManage = role === 'owner' || role === 'admin'
  const canPause = canManage || role === 'operator'
  const isMobile = useMediaQuery(MEDIA_QUERIES.mobile)
  const isCompactLayout = useMediaQuery('(max-width: 1039px)')
  const [searchParams, setSearchParams] = useSearchParams()
  const [rules, setRules] = useState<Subscription[]>([])
  const [channels, setChannels] = useState<TelegramChannel[]>([])
  const [sources, setSources] = useState<XSource[]>([])
  const [overview, setOverview] = useState<WorkspaceOverview | null>(null)
  const [credential, setCredential] = useState<WorkspaceXCredentialStatus | null>(null)
  const [query, setQuery] = useState('')
  const [mobileSearchOpen, setMobileSearchOpen] = useState(false)
  const [inspectedId, setInspectedId] = useState<string | null>(null)
  const status: RuleStatusFilter =
    searchParams.get('status') === 'active'
      ? '运行中'
      : searchParams.get('status') === 'paused'
        ? '已暂停'
        : '全部状态'
  const creatingFromUrl = searchParams.get('new') === '1' && canManage
  const channelFilter = creatingFromUrl ? '' : (searchParams.get('channel') ?? '')
  const sourceFilter = creatingFromUrl ? '' : (searchParams.get('source') ?? '')
  const hasSecondaryFilters = Boolean(channelFilter) || Boolean(sourceFilter)
  const hasDropdownFilters = status !== '全部状态' || hasSecondaryFilters
  const filterSignature = `${channelFilter}|${sourceFilter}`
  const [filtersOpen, setFiltersOpen] = useState(hasSecondaryFilters)
  const [seenFilterSignature, setSeenFilterSignature] = useState(filterSignature)
  if (filterSignature !== seenFilterSignature) {
    setSeenFilterSignature(filterSignature)
    if (hasSecondaryFilters && !filtersOpen) {
      setFiltersOpen(true)
    }
  }
  const [selectionMode, setSelectionMode] = useState(false)
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [showComposer, setShowComposer] = useState(creatingFromUrl)
  const [drawerKeyboardFocus, setDrawerKeyboardFocus] = useState(false)
  const [initialSelection, setInitialSelection] = useState<{ sourceId: string; channelId: string }>({
    sourceId: '',
    channelId: '',
  })
  const initialUrlNew = useRef(creatingFromUrl)
  const initialUrlSource = useRef(creatingFromUrl ? (searchParams.get('source') ?? '') : '')
  const initialUrlChannel = useRef(creatingFromUrl ? (searchParams.get('channel') ?? '') : '')
  const preselectedRef = useRef(false)
  const prevCreatingFromUrl = useRef(creatingFromUrl)
  const requestSeqRef = useRef(0)
  const [channelId, setChannelId] = useState('')
  const [extraChannels, setExtraChannels] = useState<string[]>([])
  const [requireImage, setRequireImage] = useState(false)
  const [requireVideo, setRequireVideo] = useState(false)
  const [creationResults, setCreationResults] = useState<{ channelId: string; message: string }[]>([])
  const [needsRead, setNeedsRead] = useState(false)
  const [moreFiltersOpen, setMoreFiltersOpen] = useState(false)
  const [showInlineAddSource, setShowInlineAddSource] = useState(false)
  const [inlineHandle, setInlineHandle] = useState('')
  const [addingSource, setAddingSource] = useState(false)
  const [inlineSourceError, setInlineSourceError] = useState('')
  const [inlineSourceNote, setInlineSourceNote] = useState('')
  const inlineAddPending = useRef(false)
  const inlineHandleInputRef = useRef<HTMLInputElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  const [sourceId, setSourceId] = useState('')
  const [includeOriginals, setIncludeOriginals] = useState(true)
  const [includeQuotes, setIncludeQuotes] = useState(true)
  const [includeReplies, setIncludeReplies] = useState(false)
  const [includeReposts, setIncludeReposts] = useState(false)
  const [includeImages, setIncludeImages] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [editing, setEditing] = useState<Subscription | null>(null)
  const mutationPending = useRef(false)
  const [batchAction, setBatchAction] = useState<'paused' | 'active' | null>(null)
  const [lastBatchAction, setLastBatchAction] = useState<'paused' | 'active'>('paused')
  const [removing, setRemoving] = useState<Subscription | null>(null)
  const [formError, setFormError] = useState('')
  const [deleteError, setDeleteError] = useState('')
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [batchResult, setBatchResult] = useState<{ summary: string; failures: string[] } | null>(null)
  const listRef = useRef<HTMLElement>(null)
  const focusBatchResult = useRef(false)
  useEffect(() => {
    if (focusBatchResult.current && batchAction === null && busyId === null) {
      focusBatchResult.current = false
      listRef.current?.focus()
    }
  }, [batchAction, busyId])
  const closeBatch = useCallback(() => {
    if (!mutationPending.current) setBatchAction(null)
  }, [])
  const closeRemoval = useCallback(() => {
    if (!mutationPending.current) setRemoving(null)
  }, [])
  const newRuleButtonRef = useRef<HTMLButtonElement>(null)
  const editTriggerRef = useRef<HTMLElement | null>(null)
  const drawerBackdropRef = useRef<HTMLDivElement>(null)
  const drawerRef = useRef<HTMLElement>(null)
  const swipeState = useRef<{
    pointerId: number
    startY: number
    lastY: number
    lastTime: number
    velocity: number
    dy: number
  } | null>(null)

  // Desktop ⌘K / Ctrl+K shortcut to focus search pill
  useEffect(() => {
    if (isMobile || state !== 'ready' || rules.length === 0 || showComposer || removing !== null || batchAction !== null) {
      return
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        searchInputRef.current?.focus()
        searchInputRef.current?.select()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isMobile, state, rules.length, showComposer, removing, batchAction])

  const draftChanged =
    Boolean(inlineHandle.trim()) ||
    extraChannels.length > 0 ||
    requireImage !== (editing?.require_image ?? false) ||
    requireVideo !== (editing?.require_video ?? false) ||
    channelId !== (editing?.channel_id ?? initialSelection.channelId) ||
    sourceId !== (editing?.x_source_id ?? initialSelection.sourceId) ||
    includeOriginals !== (editing?.include_originals ?? true) ||
    includeQuotes !== (editing?.include_quotes ?? true) ||
    includeReplies !== (editing?.include_replies ?? false) ||
    includeReposts !== (editing?.include_reposts ?? false) ||
    includeImages !== (editing?.include_images ?? true)
  const { confirmDiscard: confirmClose, markSaved } = useUnsavedChanges(showComposer && draftChanged, submitting || addingSource)
  const finishComposer = useCallback(() => {
    markSaved()
    setDrawerKeyboardFocus(false)
    setShowInlineAddSource(false)
    setInlineHandle('')
    setInlineSourceError('')
    setInlineSourceNote('')
    setShowComposer(false)
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current)
        const fromNew = next.get('new') === '1'
        next.delete('new')
        if (fromNew) {
          next.delete('source')
          next.delete('channel')
        }
        return next
      },
      { replace: true },
    )
  }, [markSaved, setSearchParams])
  const closeComposer = useCallback(() => {
    if (!mutationPending.current && !inlineAddPending.current && confirmClose()) finishComposer()
  }, [confirmClose, finishComposer])
  useDialogFocus(
    showComposer && removing === null,
    drawerRef,
    closeComposer,
    editing ? editTriggerRef : newRuleButtonRef,
    {
      preventDismiss: submitting || addingSource,
    },
  )

  const load = useCallback(
    async (silent = false) => {
      const seq = ++requestSeqRef.current
      if (silent) {
        setRefreshing(true)
      } else {
        setState('loading')
      }
      try {
        const bundle = await fetchRulesBundle(workspaceId, canManage)
        if (seq !== requestSeqRef.current) return
        setRules(bundle.ruleRows)
        setChannels(bundle.channelRows)
        setSources(bundle.sourceRows)
        setOverview(bundle.overview)
        setCredential(bundle.credential)
        setError('')
        setState('ready')
      } catch (reason) {
        if (seq !== requestSeqRef.current) return
        if (silent) {
          notify(reason instanceof Error ? reason.message : '刷新失败，请重试')
        } else {
          setError(reason instanceof Error ? reason.message : '转发规则读取失败')
          setState('error')
        }
      } finally {
        if (seq === requestSeqRef.current) setRefreshing(false)
      }
    },
    [workspaceId, canManage, notify],
  )

  useEffect(() => {
    const seq = ++requestSeqRef.current
    void fetchRulesBundle(workspaceId, canManage)
      .then((bundle) => {
        if (seq !== requestSeqRef.current) return
        setRules(bundle.ruleRows)
        setChannels(bundle.channelRows)
        setSources(bundle.sourceRows)
        setOverview(bundle.overview)
        setCredential(bundle.credential)
        if (!preselectedRef.current && initialUrlNew.current && (initialUrlSource.current || initialUrlChannel.current)) {
          preselectedRef.current = true
          const validSources = bundle.sourceRows.filter((source) => !sourceUnavailableReason(source))
          const validChannels = bundle.channelRows.filter((channel) => !channelUnavailableReason(channel))
          const preSource =
            initialUrlSource.current && validSources.some((source) => source.id === initialUrlSource.current)
              ? initialUrlSource.current
              : ''
          const preChannel =
            initialUrlChannel.current && validChannels.some((channel) => channel.id === initialUrlChannel.current)
              ? initialUrlChannel.current
              : preSource && validChannels.length === 1
                ? validChannels[0]!.id
                : ''
          setSourceId(preSource)
          setChannelId(preChannel)
          setInitialSelection({ sourceId: preSource, channelId: preChannel })
        }
        setError('')
        setState('ready')
      })
      .catch((reason: unknown) => {
        if (seq !== requestSeqRef.current) return
        setError(reason instanceof Error ? reason.message : '转发规则读取失败')
        setState('error')
      })
    return () => {
      requestSeqRef.current += 1
    }
  }, [workspaceId, canManage])

  useEffect(() => {
    if (state === 'ready') onReady?.(workspaceId)
  }, [state, workspaceId, onReady])

  const openComposer = useCallback((rule: Subscription | null = null, prefill?: { sourceId?: string; channelId?: string }) => {
    if (mutationPending.current || inlineAddPending.current) return
    editTriggerRef.current = rule && document.activeElement instanceof HTMLElement ? document.activeElement : null
    setEditing(rule)
    setFormError('')
    setExtraChannels([])
    setCreationResults([])
    setNeedsRead(false)
    setShowInlineAddSource(false)
    setInlineHandle('')
    setInlineSourceError('')
    setInlineSourceNote('')
    setRequireImage(rule?.require_image ?? false)
    setRequireVideo(rule?.require_video ?? false)
    const nextChannel = rule?.channel_id ?? prefill?.channelId ?? ''
    const nextSource = rule?.x_source_id ?? prefill?.sourceId ?? ''
    setInitialSelection({ sourceId: nextSource, channelId: nextChannel })
    setChannelId(nextChannel)
    setSourceId(nextSource)
    setIncludeOriginals(rule?.include_originals ?? true)
    setIncludeQuotes(rule?.include_quotes ?? true)
    setIncludeReplies(rule?.include_replies ?? false)
    setIncludeReposts(rule?.include_reposts ?? false)
    setIncludeImages(rule?.include_images ?? true)
    setMoreFiltersOpen(rule ? detectRulePreset(rule) === 'custom' : false)
    setDrawerKeyboardFocus(false)
    setShowComposer(true)
  }, [])

  useEffect(() => {
    const wasCreating = prevCreatingFromUrl.current
    prevCreatingFromUrl.current = creatingFromUrl
    if (!wasCreating && creatingFromUrl && !showComposer) {
      const urlSource = searchParams.get('source') ?? ''
      const urlChannel = searchParams.get('channel') ?? ''
      const validSources = sources.filter((source) => !sourceUnavailableReason(source))
      const validChannels = channels.filter((channel) => !channelUnavailableReason(channel))
      const preSource = urlSource && validSources.some((source) => source.id === urlSource) ? urlSource : ''
      const preChannel =
        urlChannel && validChannels.some((channel) => channel.id === urlChannel)
          ? urlChannel
          : preSource && validChannels.length === 1
            ? validChannels[0]!.id
            : ''
      openComposer(null, { sourceId: preSource, channelId: preChannel })
    }
  }, [channels, creatingFromUrl, openComposer, searchParams, showComposer, sources])

  const allTargetsExist =
    !editing &&
    creationResults.length > 0 &&
    [channelId, ...extraChannels]
      .filter(Boolean)
      .every((target) => rules.some((rule) => rule.channel_id === target && rule.x_source_id === sourceId))

  const sourceMap = useMemo(() => new Map(sources.map((item) => [item.id, item])), [sources])
  const channelMap = useMemo(() => new Map(channels.map((item) => [item.id, item])), [channels])

  const filtered = useMemo(
    () =>
      rules.filter((rule) => {
        const source = sourceMap.get(rule.x_source_id)
        const searchable = `${rule.x_source_username}${source?.display_name ?? ''}${rule.channel_title}`.toLowerCase()
        const matchesQuery = searchable.includes(query.toLowerCase())
        const label = rule.status === 'active' ? '运行中' : '已暂停'
        return (
          matchesQuery &&
          (status === '全部状态' || label === status) &&
          (!channelFilter || rule.channel_id === channelFilter) &&
          (!sourceFilter || rule.x_source_id === sourceFilter)
        )
      }),
    [query, rules, status, channelFilter, sourceFilter, sourceMap],
  )

  const activeRuleCount = useMemo(() => rules.filter((rule) => rule.status === 'active').length, [rules])
  const pausedRuleCount = rules.length - activeRuleCount

  const inspectedRule = useMemo(() => {
    if (filtered.length === 0) return null
    return filtered.find((rule) => rule.id === inspectedId) ?? filtered[0] ?? null
  }, [filtered, inspectedId])

  const setStatusFilter = useCallback(
    (nextStatus: RuleStatusFilter) => {
      setSelectedIds([])
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current)
          if (nextStatus === '全部状态') next.delete('status')
          else next.set('status', nextStatus === '运行中' ? 'active' : 'paused')
          return next
        },
        { replace: true },
      )
    },
    [setSearchParams],
  )

  async function toggleRule(rule: Subscription) {
    const nextStatus = rule.status === 'active' ? 'paused' : 'active'
    if (nextStatus === 'paused' && !canPause) return
    if (nextStatus === 'active' && !canManage) return
    if (mutationPending.current) return
    mutationPending.current = true
    setBusyId(rule.id)
    try {
      const updated = await setSubscriptionStatus(workspaceId, rule.id, nextStatus)
      setRules((current) => current.map((item) => (item.id === updated.id ? updated : item)))
      notify(updated.status === 'active' ? '转发规则已启用。' : '转发规则已暂停。')
    } catch (reason) {
      notify(reason instanceof Error ? reason.message : '规则状态更新失败')
    } finally {
      mutationPending.current = false
      setBusyId(null)
    }
  }

  function toggleRowSelected(ruleId: string) {
    if (busyId !== null) return
    setSelectedIds((current) => (current.includes(ruleId) ? current.filter((id) => id !== ruleId) : [...current, ruleId]))
  }

  function openInlineAddSource() {
    setInlineSourceError('')
    setInlineSourceNote('')
    setShowInlineAddSource(true)
    window.requestAnimationFrame(() => inlineHandleInputRef.current?.focus())
  }

  async function handleInlineAddSource() {
    if (!canManage || inlineAddPending.current || submitting || needsRead) return
    const trimmed = inlineHandle.trim()
    if (!trimmed) {
      setInlineSourceError('请输入 X 用户名，例如 @openai。')
      inlineHandleInputRef.current?.focus()
      return
    }
    inlineAddPending.current = true
    setAddingSource(true)
    setInlineSourceError('')
    setInlineSourceNote('')
    try {
      const created = await createXSource(workspaceId, trimmed)
      if (!alive.current) return
      if (!created?.id) {
        throw new Error('账号验证结果未完整返回，请重试或前往 X 账号列表核对。')
      }
      setSources((current) => [...current.filter((item) => item.id !== created.id), created])
      const unavailable = sourceUnavailableReason(created)
      if (!unavailable) {
        setSourceId(created.id)
        setCreationResults([])
        setInlineHandle('')
        setShowInlineAddSource(false)
        notify(`已添加并选中 @${created.username}。`)
      } else {
        setInlineHandle('')
        setShowInlineAddSource(true)
        setInlineSourceNote(`已添加 @${created.username}，但暂不可直接用于转发：${unavailable}。`)
      }
    } catch (reason) {
      if (alive.current) {
        setInlineSourceError(reason instanceof Error ? reason.message : 'X 账号验证失败，请检查用户名后重试')
      }
    } finally {
      inlineAddPending.current = false
      if (alive.current) setAddingSource(false)
    }
  }

  function handleGrabberPointerDown(event: PointerEvent<HTMLDivElement>) {
    if (submitting || addingSource) return
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    if (!window.matchMedia('(max-width: 760px)').matches) return
    const drawerEl = drawerRef.current
    if (!drawerEl) return
    event.currentTarget.setPointerCapture?.(event.pointerId)
    swipeState.current = {
      pointerId: event.pointerId,
      startY: event.clientY,
      lastY: event.clientY,
      lastTime: performance.now(),
      velocity: 0,
      dy: 0,
    }
    drawerEl.dataset.swiping = 'true'
  }

  function handleGrabberPointerMove(event: PointerEvent<HTMLDivElement>) {
    const stateRef = swipeState.current
    if (!stateRef || stateRef.pointerId !== event.pointerId) return
    const drawerEl = drawerRef.current
    if (!drawerEl) return
    const now = performance.now()
    const dt = Math.max(1, now - stateRef.lastTime)
    stateRef.velocity = (event.clientY - stateRef.lastY) / dt
    stateRef.lastY = event.clientY
    stateRef.lastTime = now
    const rawDy = event.clientY - stateRef.startY
    stateRef.dy = rawDy
    const translate = rawDy >= 0 ? rawDy : Math.max(-28, rawDy * 0.18)
    drawerEl.style.transform = `translateY(${translate}px)`
    const backdropEl = drawerBackdropRef.current
    if (backdropEl && rawDy >= 0) {
      backdropEl.style.opacity = String(Math.max(0.18, 1 - rawDy / 440))
    }
  }

  function finishGrabberSwipe(event: PointerEvent<HTMLDivElement>, cancelled: boolean) {
    const stateRef = swipeState.current
    if (!stateRef || stateRef.pointerId !== event.pointerId) return
    swipeState.current = null
    event.currentTarget.releasePointerCapture?.(event.pointerId)
    const drawerEl = drawerRef.current
    if (drawerEl) {
      delete drawerEl.dataset.swiping
      drawerEl.style.transform = ''
    }
    const backdropEl = drawerBackdropRef.current
    if (backdropEl) {
      backdropEl.style.opacity = ''
    }
    if (!cancelled && (stateRef.dy > 110 || stateRef.velocity > 0.55)) {
      closeComposer()
    }
  }

  async function reconcileRules() {
    if (mutationPending.current) return
    mutationPending.current = true
    setSubmitting(true)
    setFormError('')
    try {
      const current = await fetchSubscriptions(workspaceId)
      if (!alive.current) return
      setRules(current)
      setNeedsRead(false)
      setCreationResults((results) =>
        results.map((result) => ({
          ...result,
          message: current.some((rule) => rule.channel_id === result.channelId && rule.x_source_id === sourceId)
            ? '已查到此来源的规则，请核对现有配置；不会重复创建。'
            : '暂未查到规则。核对后可明确重试创建。',
        })),
      )
    } catch (reason) {
      if (alive.current) setFormError(reason instanceof Error ? reason.message : '核对失败，请重试')
    } finally {
      mutationPending.current = false
      if (alive.current) setSubmitting(false)
    }
  }

  async function saveRule(event: FormEvent) {
    event.preventDefault()
    if (!canManage || mutationPending.current || inlineAddPending.current || needsRead) return
    if (!editing && !creationReady) {
      setFormError('请选择已验证且启用的 X 账号，以及具备发布权限的目标频道。')
      return
    }
    if (!includeOriginals && !includeQuotes && !includeReplies && !includeReposts) {
      setFormError('至少需要选择一种帖子类型。')
      return
    }
    mutationPending.current = true
    setSubmitting(true)
    setFormError('')
    const options = {
      include_originals: includeOriginals,
      include_quotes: includeQuotes,
      include_replies: includeReplies,
      include_reposts: includeReposts,
      include_images: includeImages,
      require_image: requireImage,
      require_video: requireVideo,
    }
    try {
      if (editing) {
        const saved = await updateSubscription(workspaceId, editing.id, options)
        if (alive.current) {
          setRules((current) => current.map((item) => (item.id === saved.id ? saved : item)))
          setInspectedId(saved.id)
          finishComposer()
          notify('转发内容已更新，规则状态保持不变。')
        }
      } else {
        const targets = [...new Set([channelId, ...extraChannels])].filter(Boolean)
        const results: { channelId: string; message: string }[] = []
        const created: Subscription[] = []
        for (const target of targets) {
          if (!alive.current) break
          if (rules.some((rule) => rule.channel_id === target && rule.x_source_id === sourceId)) {
            results.push({ channelId: target, message: '已存在同来源规则，已跳过；请在列表核对配置。' })
            continue
          }
          try {
            const saved = await createSubscription(workspaceId, { channel_id: target, x_source_id: sourceId, ...options })
            if (saved.status !== 'active') throw new Error('规则运行状态未完整返回，请读取规则核对。')
            created.push(saved)
            results.push({ channelId: target, message: '创建成功，已开始运行。' })
          } catch (reason) {
            const uncertain = !(reason instanceof ApiError) || reason.status >= 500
            results.push({ channelId: target, message: uncertain ? '创建结果未知，请先读取规则核对。' : reason.message })
            if (uncertain) {
              if (alive.current) setNeedsRead(true)
              for (const unstarted of targets.slice(targets.indexOf(target) + 1)) {
                results.push({ channelId: unstarted, message: '尚未执行：前一目标结果未知。' })
              }
              break
            }
          }
        }
        if (alive.current) {
          setRules((current) => [...current, ...created.filter((saved) => !current.some((rule) => rule.id === saved.id))])
          setCreationResults(results)
          if (targets.length === 1 && created.length === 1) {
            setInspectedId(created[0]!.id)
            finishComposer()
            notify('转发规则已创建并运行，将自动转发后续符合条件的新帖。')
          }
        }
      }
    } catch (reason) {
      if (alive.current) {
        if (!(reason instanceof ApiError) || reason.status >= 500) setNeedsRead(true)
        setFormError(reason instanceof Error ? reason.message : '规则保存失败，请重试')
      }
    } finally {
      mutationPending.current = false
      if (alive.current) setSubmitting(false)
    }
  }

  async function confirmDelete() {
    if (!removing || !canManage || mutationPending.current) return
    const targetId = removing.id
    mutationPending.current = true
    setBusyId(targetId)
    setDeleteError('')
    try {
      await deleteSubscription(workspaceId, targetId)
      setRules((current) => current.filter((item) => item.id !== targetId))
      setSelectedIds((current) => current.filter((id) => id !== targetId))
      setRemoving(null)
      if (editing?.id === targetId) {
        finishComposer()
      }
      notify('规则已删除，已有投递记录保留。')
      window.requestAnimationFrame(() => (listRef.current ?? newRuleButtonRef.current)?.focus())
    } catch (reason) {
      setDeleteError(reason instanceof Error ? reason.message : '删除失败，请重试')
    } finally {
      mutationPending.current = false
      setBusyId(null)
    }
  }

  const inSelectionMode = selectionMode && canPause && rules.length > 0
  const selectedVisible = filtered.filter((rule) => selectedIds.includes(rule.id))
  const hasBatchSelection = inSelectionMode && (selectedVisible.length > 0 || busyId === 'batch')

  async function batchStatus(nextStatus: 'paused' | 'active') {
    if (mutationPending.current || (nextStatus === 'active' ? !canManage : !canPause)) return
    const targets = selectedVisible.filter((rule) => rule.status !== nextStatus)
    if (!targets.length) return
    mutationPending.current = true
    setBusyId('batch')
    setBatchResult(null)
    let succeeded = 0
    const failures: string[] = []
    const failedIds: string[] = []
    for (const rule of targets) {
      try {
        const updated = await setSubscriptionStatus(workspaceId, rule.id, nextStatus)
        setRules((current) => current.map((item) => (item.id === updated.id ? updated : item)))
        succeeded += 1
      } catch (reason) {
        failedIds.push(rule.id)
        failures.push(`@${rule.x_source_username} → ${rule.channel_title}：${reason instanceof Error ? reason.message : '状态更新失败'}`)
      }
    }
    setSelectedIds(failedIds)
    if (failedIds.length === 0) {
      setSelectionMode(false)
    }
    setBatchResult({
      summary: `${nextStatus === 'paused' ? '批量暂停' : '批量恢复'}完成：成功 ${succeeded} 条，失败 ${failures.length} 条，跳过 ${selectedVisible.length - targets.length} 条（状态已一致）。`,
      failures,
    })
    mutationPending.current = false
    setBusyId(null)
    focusBatchResult.current = true
    setBatchAction(null)
  }

  const chosenSource = sourceMap.get(sourceId)
  const chosenChannel = channelMap.get(channelId)
  const availableSources = useMemo(() => sources.filter((source) => !sourceUnavailableReason(source)), [sources])
  const availableChannels = useMemo(() => channels.filter((channel) => !channelUnavailableReason(channel)), [channels])
  const creationReady =
    state === 'ready' &&
    availableSources.some((source) => source.id === sourceId) &&
    Boolean(channelId) &&
    [channelId, ...extraChannels].every((id) => availableChannels.some((channel) => channel.id === id))

  const hasActiveFilters = Boolean(query || hasDropdownFilters)
  function resetFilters() {
    setQuery('')
    setSelectedIds([])
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current)
        next.delete('status')
        next.delete('channel')
        next.delete('source')
        return next
      },
      { replace: true },
    )
  }

  const draftRule = {
    x_source_id: sourceId,
    include_originals: includeOriginals,
    include_quotes: includeQuotes,
    include_replies: includeReplies,
    include_reposts: includeReposts,
    include_images: includeImages,
    require_image: requireImage,
    require_video: requireVideo,
  }
  const activePreset = detectRulePreset(draftRule)

  function applyPreset(nextPreset: RulePresetKey) {
    setIncludeOriginals(true)
    setIncludeQuotes(nextPreset !== 'pure')
    setIncludeReplies(nextPreset === 'all')
    setIncludeReposts(nextPreset === 'all')
    setIncludeImages(true)
    setRequireImage(nextPreset === 'media')
    setRequireVideo(false)
  }

  const composerControlsDisabled = submitting || addingSource || needsRead
  const rulePresetOptions: ReadonlyArray<SegmentedOption<ActiveRulePreset>> = useMemo(
    () => [
      { value: 'all', label: '全部帖子', disabled: composerControlsDisabled },
      { value: 'originals', label: '原帖与引用', disabled: composerControlsDisabled },
      { value: 'pure', label: '仅原帖', disabled: composerControlsDisabled },
      { value: 'media', label: '含照片', disabled: composerControlsDisabled },
    ],
    [composerControlsDisabled],
  )

  const selectedTypes = [
    includeOriginals && '原帖',
    includeQuotes && '引用帖',
    includeReplies && '回复',
    includeReposts && '转帖',
  ].filter((item): item is string => Boolean(item))

  const summarySourceLabel = editing
    ? sourceMap.get(editing.x_source_id)?.display_name || `@${editing.x_source_username}`
    : chosenSource?.display_name || (chosenSource ? `@${chosenSource.username}` : '')
  const summaryChannelLabel = editing ? editing.channel_title : chosenChannel?.title ?? ''
  const targetChannelCount = editing ? 1 : [...new Set([channelId, ...extraChannels])].filter(Boolean).length

  const summaryText = (() => {
    if (!selectedTypes.length) return '至少选择一种要转发的内容。'
    if (!summarySourceLabel && !summaryChannelLabel) return '选择 X 账号和目标频道后，这里会生成转发说明。'
    if (summarySourceLabel && !summaryChannelLabel) return `已选择 ${summarySourceLabel}，请选择要转发到的目标频道。`
    if (!summarySourceLabel && summaryChannelLabel) return `已选择「${summaryChannelLabel}」，请选择要转发的 X 账号。`
    const typePhrase = joinChinese(selectedTypes)
    const imageFilterPhrase = mediaCondition(draftRule)
    const mediaPhrase = includeImages ? '，连同图片和视频，' : '（仅文字），'
    const destinationPhrase =
      targetChannelCount > 1 ? `分别出现在「${summaryChannelLabel}」等 ${targetChannelCount} 个频道` : `出现在「${summaryChannelLabel}」`
    return `${summarySourceLabel} 的${typePhrase}${imageFilterPhrase}${mediaPhrase}会${destinationPhrase}。`
  })()

  const typeState = {
    orig: { checked: includeOriginals, set: setIncludeOriginals },
    quote: { checked: includeQuotes, set: setIncludeQuotes },
    reply: { checked: includeReplies, set: setIncludeReplies },
    repost: { checked: includeReposts, set: setIncludeReposts },
  }

  const moreFiltersBadge = (() => {
    if (extraChannels.length > 0 && activePreset === 'custom') return `已自定义 · +${extraChannels.length} 频道`
    if (extraChannels.length > 0) return `+${extraChannels.length} 个附加频道`
    if (activePreset === 'custom') return '已自定义'
    return '可选'
  })()

  // Single actionable notice info (ONLY shown when real issues exist)
  const activeRuleChannelIds = useMemo(
    () => new Set(rules.filter((rule) => rule.status === 'active').map((rule) => rule.channel_id)),
    [rules],
  )
  const activeRuleSourceIds = useMemo(
    () => new Set(rules.filter((rule) => rule.status === 'active').map((rule) => rule.x_source_id)),
    [rules],
  )
  const problemChannels = useMemo(
    () =>
      channels.filter(
        (channel) =>
          (channel.status !== 'disabled' &&
            (channel.status !== 'active' || !channel.bot_can_post || (channel.consecutive_failures ?? 0) > 0)) ||
          (channel.status === 'disabled' && activeRuleChannelIds.has(channel.id)),
      ),
    [channels, activeRuleChannelIds],
  )
  const problemSources = useMemo(
    () =>
      sources.filter(
        (source) =>
          source.source_status === 'invalid' ||
          source.source_status === 'pending_verification' ||
          (!!source.collection_issue && source.collection_issue !== 'backfill' && activeRuleSourceIds.has(source.id)) ||
          ((source.source_status === 'disabled' || source.workspace_status !== 'enabled') &&
            activeRuleSourceIds.has(source.id)),
      ),
    [sources, activeRuleSourceIds],
  )
  const failedCount = overview?.delivery_counts?.failed ?? 0
  const uncertainCount = overview?.delivery_counts?.uncertain ?? 0
  const missingRequiredCredential = credential !== null && credential.required !== false && credential.configured === false
  const collectorStatus = overview?.services?.collector
  const workerStatus = overview?.services?.worker
  const serviceDegraded =
    collectorStatus === 'disconnected' ||
    collectorStatus === 'stale' ||
    collectorStatus === 'unavailable' ||
    workerStatus === 'stale' ||
    workerStatus === 'unavailable'

  const attentionCount =
    failedCount +
    uncertainCount +
    (missingRequiredCredential ? 1 : 0) +
    problemChannels.length +
    problemSources.length +
    (serviceDegraded ? 1 : 0)

  const noticeInfo = (() => {
    if (attentionCount === 0) return null
    if (failedCount > 0) {
      return { to: '/deliveries?status=failed', tone: 'danger' as const, reason: `${failedCount} 条发送失败` }
    }
    if (uncertainCount > 0) {
      return { to: '/deliveries?status=uncertain', tone: 'danger' as const, reason: `${uncertainCount} 条待确认` }
    }
    if (missingRequiredCredential) {
      return { to: '/settings#x-credential', tone: 'warning' as const, reason: '需配置 X 凭证' }
    }
    if (problemChannels.length > 0) {
      return {
        to: `/channels?channel=${encodeURIComponent(problemChannels[0]!.id)}`,
        tone: 'warning' as const,
        reason: `${problemChannels[0]!.title} 需检查`,
      }
    }
    if (problemSources.length > 0) {
      return {
        to: '/sources?status=attention',
        tone: 'warning' as const,
        reason: problemSources[0]!.collection_issue === 'history_gap'
          ? `@${problemSources[0]!.username} 的历史记录不完整`
          : `@${problemSources[0]!.username} 需检查`,
      }
    }
    if (workerStatus === 'stale' || workerStatus === 'unavailable') {
      return { to: '/deliveries', tone: 'warning' as const, reason: '发送服务需检查' }
    }
    return { to: '/settings#x-credential', tone: 'warning' as const, reason: '采集服务需检查' }
  })()

  const needsChannelSetup = availableChannels.length === 0
  const needsFirstRule = rules.length === 0
  const showFirstRunCard =
    state === 'ready' && canManage && (needsFirstRule || needsChannelSetup || missingRequiredCredential)

  const editingChannelUsername = editing ? channelMap.get(editing.channel_id)?.username : undefined
  const inlineSourceExpanded = sources.length === 0 || showInlineAddSource
  const allFilteredSelected = filtered.length > 0 && selectedVisible.length === filtered.length
  const mobileSearchVisible = mobileSearchOpen || Boolean(query)

  const toggleSelectionMode = () => {
    if (inSelectionMode) {
      setSelectionMode(false)
      setSelectedIds([])
    } else {
      setSelectionMode(true)
    }
  }

  // Inspector derived metadata for selected rule on Desktop (>= 1040px)
  const inspectedMeta = useMemo(() => {
    if (!inspectedRule) return null
    const source = sourceMap.get(inspectedRule.x_source_id)
    const channel = channelMap.get(inspectedRule.channel_id)
    const running = inspectedRule.status === 'active'
    const hasDisplayName = Boolean(source?.display_name && source.display_name !== `@${inspectedRule.x_source_username}`)
    const sourcePrimary = hasDisplayName ? source!.display_name : `@${inspectedRule.x_source_username}`
    const channelTitle = channel?.title ?? inspectedRule.channel_title
    const sourceIssue = source ? sourceUnavailableReason(source) : ''
    const channelIssue = channel ? channelUnavailableReason(channel) : ''
    const failures = channel?.consecutive_failures ?? 0
    const hasWarning = running && Boolean(channelIssue || sourceIssue || failures > 0)
    const canToggle = running ? canPause : canManage

    let issueTitle = ''
    let issueDesc = ''
    let issueTo = `/deliveries?channel=${encodeURIComponent(inspectedRule.channel_id)}`
    let issueActionLabel = '查看记录'

    if (hasWarning) {
      if (failures > 0 && !channelIssue && !sourceIssue) {
        issueTitle = `频道投递连续失败 ${failures} 次`
        issueDesc = '建议查看投递记录排查失败原因，或核对目标频道权限'
        issueTo = `/deliveries?channel=${encodeURIComponent(inspectedRule.channel_id)}`
        issueActionLabel = '查看记录'
      } else if (channel && channelIssue) {
        issueTitle = failures > 0 ? `频道投递连续失败 ${failures} 次` : `频道投递受阻 · ${channelIssue}`
        issueDesc = describeChannelIssueDetail(channel)
        issueTo = `/channels?channel=${encodeURIComponent(inspectedRule.channel_id)}`
        issueActionLabel = '查看记录'
      } else if (sourceIssue) {
        issueTitle = `来源账号异常 · ${sourceIssue}`
        issueDesc = '请前往 X 账号页核对状态或重新验证该账号'
        issueTo = '/sources?status=attention'
        issueActionLabel = '查看记录'
      }
    }

    return {
      rule: inspectedRule,
      source,
      channel,
      running,
      sourcePrimary,
      channelTitle,
      hasWarning,
      canToggle,
      issueTitle,
      issueDesc,
      issueTo,
      issueActionLabel,
    }
  }, [inspectedRule, sourceMap, channelMap, canPause, canManage])

  const statusFilterOptions: ReadonlyArray<{ value: RuleStatusFilter; label: string; count: number }> = [
    { value: '全部状态', label: '全部', count: rules.length },
    { value: '运行中', label: '运行中', count: activeRuleCount },
    { value: '已暂停', label: '已暂停', count: pausedRuleCount },
  ]

  return (
    <>
      <div className={inSelectionMode ? 'rules-page is-selecting' : 'rules-page'} inert={showComposer || removing !== null || batchAction !== null}>
        <section className="rules-top-region" aria-label={state === 'ready' ? '运行状态' : undefined}>
          {isMobile ? (
            /* ───────── Mobile iOS 26 Liquid Glass Hero & Floating Controls ───────── */
            <div className="rules-mobile-top">
              <header className="rules-mobile-hero">
                <div className="rules-mobile-title-row">
                  <h1 className="rules-title">转发</h1>
                  <div className="rules-mobile-actions">
                    {state === 'ready' && rules.length > 0 && canPause && (
                      <button
                        type="button"
                        className={`lg-glass lg-pill rules-mobile-select-btn${inSelectionMode ? ' is-active' : ''}`}
                        disabled={busyId !== null}
                        onClick={toggleSelectionMode}
                      >
                        {inSelectionMode ? '完成' : '选择'}
                      </button>
                    )}
                    {state === 'ready' && rules.length > 0 && (
                      <button
                        type="button"
                        className={`lg-glass lg-orb rules-mobile-orb${mobileSearchVisible ? ' is-active' : ''}`}
                        aria-label="展开搜索"
                        aria-expanded={mobileSearchVisible}
                        disabled={busyId !== null}
                        onClick={() => {
                          if (mobileSearchVisible && !query) {
                            setMobileSearchOpen(false)
                          } else {
                            setMobileSearchOpen(true)
                            window.requestAnimationFrame(() => searchInputRef.current?.focus())
                          }
                        }}
                      >
                        <Icon name="search" size={18} />
                      </button>
                    )}
                    <button
                      type="button"
                      className="lg-glass lg-orb rules-mobile-orb"
                      aria-label="刷新转发状态"
                      title="刷新"
                      disabled={refreshing || state === 'loading' || busyId !== null}
                      onClick={() => void load(true)}
                    >
                      <Icon name="refresh" size={18} motion={refreshing ? 'spin' : 'none'} />
                    </button>
                  </div>
                </div>

                {state === 'ready' ? (
                  <p className="rules-mobile-subtitle">
                    <span className="rules-header-meta">
                      {rules.length > 0 ? (
                        <span>
                          {pausedRuleCount === 0
                            ? `${activeRuleCount} 条运行中`
                            : `${activeRuleCount} 条运行中 · ${pausedRuleCount} 条已暂停`}
                        </span>
                      ) : (
                        <span>待配置</span>
                      )}
                      <span className="rules-meta-sep" aria-hidden="true">
                        ·
                      </span>
                      <Link className="rules-meta-link" to="/deliveries">
                        {overview !== null ? (
                          <>
                            今日 <span className="rules-meta-num">{overview.sent_today}</span> 条
                          </>
                        ) : (
                          '投递记录'
                        )}
                      </Link>
                    </span>
                  </p>
                ) : (
                  <p className="rules-mobile-subtitle">自动转发 X 公开新帖到 Telegram 频道</p>
                )}
              </header>

              {state === 'ready' && rules.length > 0 && mobileSearchVisible && (
                <div className="rules-mobile-search-row">
                  <label className="rules-mobile-search-field">
                    <Icon name="search" size={16} />
                    <span className="sr-only">搜索规则</span>
                    <input
                      ref={searchInputRef}
                      name="search"
                      type="search"
                      enterKeyHint="search"
                      autoComplete="off"
                      value={query}
                      disabled={busyId !== null}
                      onChange={(event) => {
                        setQuery(event.target.value)
                        setSelectedIds([])
                      }}
                      placeholder="搜索账号或频道…"
                    />
                    {query && (
                      <button
                        type="button"
                        className="rules-search-clear"
                        aria-label="清空搜索"
                        onClick={() => {
                          setQuery('')
                          setSelectedIds([])
                          searchInputRef.current?.focus()
                        }}
                      >
                        <Icon name="close" size={14} />
                      </button>
                    )}
                  </label>
                  <button
                    type="button"
                    className={`rules-mobile-filter-btn${hasSecondaryFilters ? ' has-active' : ''}${filtersOpen ? ' is-open' : ''}`}
                    aria-label="筛选条件"
                    aria-expanded={filtersOpen}
                    aria-controls="rules-filter-panel"
                    disabled={busyId !== null}
                    onClick={() => setFiltersOpen((open) => !open)}
                  >
                    <Icon name="filter" size={18} />
                    {hasSecondaryFilters && <span className="rules-filter-dot" aria-hidden="true" />}
                  </button>
                </div>
              )}

              {state === 'ready' && noticeInfo && (
                <Link
                  className="rules-attention-strip"
                  to={noticeInfo.to}
                  aria-label={`${attentionCount} 项待处理 · ${noticeInfo.reason}，去排查`}
                >
                  <span className="rules-attention-left">
                    <span className="rules-signal-dot" aria-hidden="true" />
                    <span className="rules-attention-text">{noticeInfo.reason}</span>
                  </span>
                  <span className="rules-attention-right">
                    <span>去排查</span>
                    <Icon name="next" size={14} />
                  </span>
                </Link>
              )}

              {state === 'ready' && rules.length > 0 && (
                <div className="rules-mobile-pills-row">
                  <div className="rules-mobile-filter-pills" role="group" aria-label="状态筛选">
                    {statusFilterOptions.map((option) => {
                      const active = status === option.value
                      return (
                        <button
                          key={option.value}
                          type="button"
                          className="rules-mobile-pill-btn"
                          aria-pressed={active}
                          disabled={busyId !== null}
                          onClick={() => setStatusFilter(option.value)}
                        >
                          <span className={`rules-pill-face${active ? ' is-active' : ''}`}>
                            <span>{option.label}</span>
                            <span className="rules-pill-count">{option.count}</span>
                          </span>
                        </button>
                      )
                    })}
                  </div>
                  {hasActiveFilters && !filtersOpen && (
                    <button
                      type="button"
                      className="rules-reset-link"
                      disabled={busyId !== null}
                      onClick={resetFilters}
                    >
                      重置筛选
                    </button>
                  )}
                </div>
              )}
            </div>
          ) : (
            /* ───────── Desktop macOS 26 Translucent Toolbar + Summary & Filter Strip ───────── */
            <div className="rules-desktop-top">
              <header className="rules-desktop-toolbar">
                <div className="rules-toolbar-title-group">
                  <h1 className="rules-title">转发</h1>
                  {state === 'ready' && (
                    <span className="rules-toolbar-count">{rules.length} 条规则</span>
                  )}
                </div>

                <div className="rules-toolbar-actions">
                  {state === 'ready' && rules.length > 0 && (
                    <label className="lg-glass rules-glass-search">
                      <Icon name="search" size={14} className="rules-glass-search-icon" />
                      <span className="sr-only">搜索规则</span>
                      <input
                        ref={searchInputRef}
                        className="rules-glass-search-input"
                        name="search"
                        type="search"
                        enterKeyHint="search"
                        autoComplete="off"
                        value={query}
                        disabled={busyId !== null}
                        onChange={(event) => {
                          setQuery(event.target.value)
                          setSelectedIds([])
                        }}
                        placeholder="搜索账号或频道…"
                      />
                      {query ? (
                        <button
                          type="button"
                          className="rules-search-clear"
                          aria-label="清空搜索"
                          onClick={() => {
                            setQuery('')
                            setSelectedIds([])
                            searchInputRef.current?.focus()
                          }}
                        >
                          <Icon name="close" size={14} />
                        </button>
                      ) : (
                        <span className="rules-kbd-hint" aria-hidden="true">
                          ⌘K
                        </span>
                      )}
                    </label>
                  )}

                  <button
                    ref={newRuleButtonRef}
                    className="rules-new-pill"
                    type="button"
                    aria-label="新建规则"
                    disabled={!canManage || busyId !== null}
                    title={canManage ? '新建规则' : '当前角色无权创建规则'}
                    onClick={() => openComposer()}
                  >
                    <Icon name="add" size={14} weight="bold" />
                    <span>新建规则</span>
                  </button>
                </div>
              </header>

              {state === 'ready' && (
                <div className="rules-summary-bar">
                  <div className="rules-metric-pills" aria-label="运行概览">
                    <div className="rules-metric-pill">
                      {rules.length === 0 ? (
                        <span>待配置</span>
                      ) : (
                        <>
                          <span>运行中</span>
                          <strong className="rules-tabular">{activeRuleCount}</strong>
                        </>
                      )}
                    </div>

                    <Link className="rules-metric-pill rules-metric-link" to="/deliveries">
                      {overview !== null ? (
                        <>
                          <span>今日投递</span>
                          <strong className="rules-tabular">{overview.sent_today}</strong>
                        </>
                      ) : (
                        <span>投递记录</span>
                      )}
                    </Link>

                    {noticeInfo && (
                      <Link
                        className="rules-metric-pill rules-metric-link rules-metric-attention"
                        to={noticeInfo.to}
                        title={noticeInfo.reason}
                        aria-label={`${attentionCount} 项待处理 · ${noticeInfo.reason}`}
                      >
                        <span className="rules-signal-dot" aria-hidden="true" />
                        <span>需关注</span>
                        <strong className="rules-tabular">{attentionCount}</strong>
                      </Link>
                    )}
                  </div>

                  <div className="rules-toolbar-filters">
                    {rules.length > 0 && (
                      <div className="rules-segmented-mono" role="group" aria-label="状态筛选">
                        {statusFilterOptions.map((option) => (
                          <button
                            key={option.value}
                            type="button"
                            className="rules-segmented-mono-btn"
                            aria-pressed={status === option.value}
                            disabled={busyId !== null}
                            onClick={() => setStatusFilter(option.value)}
                          >
                            {option.label}
                          </button>
                        ))}
                      </div>
                    )}

                    {rules.length > 0 && canPause && (
                      <button
                        type="button"
                        className={`rules-quiet-btn${inSelectionMode ? ' is-active' : ''}`}
                        disabled={busyId !== null}
                        onClick={toggleSelectionMode}
                      >
                        {inSelectionMode ? '完成' : '选择'}
                      </button>
                    )}

                    {rules.length > 0 && (
                      <button
                        type="button"
                        className={`rules-icon-ghost${hasDropdownFilters ? ' has-active' : ''}${filtersOpen ? ' is-open' : ''}`}
                        aria-label="筛选条件"
                        title="筛选频道或来源"
                        aria-expanded={filtersOpen}
                        aria-controls="rules-filter-panel"
                        disabled={busyId !== null}
                        onClick={() => setFiltersOpen((open) => !open)}
                      >
                        <Icon name="filter" size={16} />
                        {hasSecondaryFilters && <span className="rules-filter-dot" aria-hidden="true" />}
                      </button>
                    )}

                    {rules.length > 0 && hasActiveFilters && !filtersOpen && (
                      <button
                        type="button"
                        className="rules-quiet-btn"
                        disabled={busyId !== null}
                        onClick={resetFilters}
                      >
                        重置筛选
                      </button>
                    )}

                    <button
                      type="button"
                      className="rules-icon-ghost"
                      aria-label="刷新转发状态"
                      title="刷新"
                      disabled={refreshing || busyId !== null}
                      onClick={() => void load(true)}
                    >
                      <Icon name="refresh" size={16} motion={refreshing ? 'spin' : 'none'} />
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          {state === 'ready' && rules.length > 0 && filtersOpen && (
            <div id="rules-filter-panel" className="rules-filter-drawer" aria-label="高级筛选">
              <label className={`select-field rules-select-field${status !== '全部状态' ? ' is-active' : ''}`}>
                <span className="sr-only">按状态筛选</span>
                <select
                  name="status"
                  aria-label="按状态筛选"
                  value={status}
                  disabled={busyId !== null}
                  onChange={(event) => setStatusFilter(event.target.value as RuleStatusFilter)}
                >
                  <option value="全部状态">全部状态</option>
                  <option value="运行中">运行中</option>
                  <option value="已暂停">已暂停</option>
                </select>
              </label>
              <label className={`select-field rules-select-field${channelFilter ? ' is-active' : ''}`}>
                <span className="sr-only">按目标频道筛选</span>
                <select
                  aria-label="按目标频道筛选"
                  value={channelFilter}
                  disabled={busyId !== null}
                  onChange={(event) => {
                    const value = event.target.value
                    setSelectedIds([])
                    setSearchParams(
                      (current) => {
                        const next = new URLSearchParams(current)
                        if (value) next.set('channel', value)
                        else next.delete('channel')
                        return next
                      },
                      { replace: true },
                    )
                  }}
                >
                  <option value="">全部频道</option>
                  {channels.map((channel) => (
                    <option key={channel.id} value={channel.id}>
                      {channel.title}
                    </option>
                  ))}
                  {channelFilter && !channels.some((channel) => channel.id === channelFilter) && (
                    <option value={channelFilter}>指定频道（当前不可用）</option>
                  )}
                </select>
              </label>
              <label className={`select-field rules-select-field${sourceFilter ? ' is-active' : ''}`}>
                <span className="sr-only">按来源筛选</span>
                <select
                  aria-label="按来源筛选"
                  value={sourceFilter}
                  disabled={busyId !== null}
                  onChange={(event) => {
                    const value = event.target.value
                    setSelectedIds([])
                    setSearchParams(
                      (current) => {
                        const next = new URLSearchParams(current)
                        if (value) next.set('source', value)
                        else next.delete('source')
                        return next
                      },
                      { replace: true },
                    )
                  }}
                >
                  <option value="">全部来源</option>
                  {sources.map((source) => (
                    <option key={source.id} value={source.id}>
                      @{source.username}
                    </option>
                  ))}
                  {sourceFilter && !sources.some((source) => source.id === sourceFilter) && (
                    <option value={sourceFilter}>指定来源（当前不可用）</option>
                  )}
                </select>
              </label>
              {hasActiveFilters && (
                <button
                  className="rules-reset-link rules-reset-inline"
                  type="button"
                  disabled={busyId !== null}
                  onClick={resetFilters}
                >
                  重置筛选
                </button>
              )}
            </div>
          )}
        </section>

        {state === 'loading' && <ResourceLoading label="正在读取转发规则…" />}
        {state === 'error' && <ResourceError message={error} retry={() => void load(false)} />}

        {showFirstRunCard && (
          <GroupedSection className="rules-setup-section" title={needsFirstRule ? '开始配置' : '待完成配置'}>
            <GroupedList>
              {missingRequiredCredential && (
                <GroupedRow
                  to="/settings#x-credential"
                  icon="key"
                  iconTone="neutral"
                  title="配置 X 凭证"
                  subtitle="填写 Bearer Token 读取公开新帖"
                  disclosure
                />
              )}
              {needsChannelSetup && (
                <GroupedRow
                  to={channels.length > 0 ? '/channels' : '/channels?connect=1'}
                  icon="channel"
                  iconTone="neutral"
                  title="绑定 Telegram 频道"
                  subtitle={channels.length > 0 ? '检查并修复频道发布权限' : '在 Bot 的「频道管理」点「绑定频道」'}
                  disclosure
                />
              )}
              {needsFirstRule && (
                <GroupedRow
                  as="button"
                  icon="add"
                  iconTone="neutral"
                  title="新建第一条转发规则"
                  subtitle="可在弹窗内直接添加 @X 账号"
                  onClick={() => openComposer()}
                  disclosure
                />
              )}
            </GroupedList>
          </GroupedSection>
        )}

        {state === 'ready' && rules.length === 0 && !canManage && (
          <ResourceEmpty
            title="还没有转发规则"
            description="请联系空间所有者或管理员完成配置并创建第一条转发规则。"
          />
        )}

        {state === 'ready' && rules.length > 0 && (
          <section ref={listRef} tabIndex={-1} aria-label="规则及操作" className="rules-list-section">
            {inSelectionMode && (
              <div className="rules-selection-bar">
                <label className="rule-selection">
                  <span className={`rule-check-circle${allFilteredSelected ? ' is-checked' : ''}`} aria-hidden="true">
                    <Icon name="check" size={14} />
                  </span>
                  <input
                    type="checkbox"
                    aria-label="选择当前筛选的全部规则"
                    checked={allFilteredSelected}
                    disabled={busyId !== null || filtered.length === 0}
                    onChange={(event) => setSelectedIds(event.target.checked ? filtered.map((rule) => rule.id) : [])}
                  />
                  <span>{allFilteredSelected ? '取消全选' : '选择当前结果'}</span>
                </label>
                <span className="rules-list-total">
                  已选 {selectedVisible.length} / {filtered.length} 条
                </span>
              </div>
            )}

            {batchResult && (
              <div className="rule-batch-result" role="status">
                <p>{batchResult.summary}</p>
                {batchResult.failures.length > 0 && (
                  <ul>
                    {batchResult.failures.map((failure, index) => (
                      <li key={index}>{failure}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            {filtered.length > 0 ? (
              <div className={`rules-split-grid${!isCompactLayout && inspectedMeta ? ' has-inspector' : ''}`}>
                <div
                  className={`rules-cards-list${inSelectionMode ? ' is-selecting' : ''}`}
                  role="list"
                  aria-label="转发规则列表"
                >
                  {filtered.map((rule) => {
                    const running = rule.status === 'active'
                    const allowed = running ? canPause : canManage
                    const source = sourceMap.get(rule.x_source_id)
                    const channel = channelMap.get(rule.channel_id)
                    const hasDisplayName = Boolean(source?.display_name && source.display_name !== `@${rule.x_source_username}`)
                    const sourcePrimary = hasDisplayName ? source!.display_name : `@${rule.x_source_username}`
                    const channelTitle = channel?.title ?? rule.channel_title
                    const sourceIssue = source ? sourceUnavailableReason(source) : ''
                    const channelIssue = channel ? channelUnavailableReason(channel) : ''
                    const failures = channel?.consecutive_failures ?? 0
                    const warningText = !running
                      ? ''
                      : channelIssue || sourceIssue || (failures > 0 ? `频道连续失败 ${failures} 次` : '')
                    const hasWarning = running && Boolean(warningText)
                    const isBusy = busyId === rule.id
                    const selected = selectedIds.includes(rule.id)
                    const isInspected = !isCompactLayout && !inSelectionMode && inspectedRule?.id === rule.id
                    const scopeLabel = describeRuleScope(rule)
                    const mediaChip = describeRuleMediaChip(rule)

                    const cardIdentity = (
                      <>
                        <span className="rule-title-line">
                          <span className="rule-source-name">{sourcePrimary}</span>
                          <span className={`rule-route-arrow rpath${hasWarning ? ' warn' : ''}`} aria-hidden="true">
                            <Icon name="forward" size={14} />
                          </span>
                          <span className="rule-channel-name">{channelTitle}</span>
                        </span>
                        <span className="rule-meta-line">
                          {hasDisplayName && (
                            <>
                              <span className="rule-sub-handle">@{rule.x_source_username}</span>
                              <span className="rule-sub-sep" aria-hidden="true">
                                ·
                              </span>
                            </>
                          )}
                          <span className="rule-scope">{scopeLabel}</span>
                        </span>
                      </>
                    )

                    return (
                      <article
                        className={`rule-card${running ? '' : ' off'}${isInspected ? ' is-inspected' : ''}${selected && inSelectionMode ? ' is-selected' : ''}`}
                        data-paused={running ? 'false' : 'true'}
                        role="listitem"
                        key={rule.id}
                      >
                        <div className="rule-card-main">
                          {inSelectionMode && (
                            <label className="rule-card-check">
                              <span className={`rule-check-circle${selected ? ' is-checked' : ''}`} aria-hidden="true">
                                <Icon name="check" size={14} />
                              </span>
                              <input
                                type="checkbox"
                                aria-label={`选择 @${rule.x_source_username} 到 ${channelTitle}`}
                                checked={selected}
                                disabled={busyId !== null}
                                onChange={(event) =>
                                  setSelectedIds((current) =>
                                    event.target.checked ? [...current, rule.id] : current.filter((id) => id !== rule.id),
                                  )
                                }
                              />
                            </label>
                          )}

                          {inSelectionMode ? (
                            <button
                              type="button"
                              className="rule-card-trigger is-selectable"
                              aria-pressed={selected}
                              disabled={busyId !== null}
                              onClick={() => toggleRowSelected(rule.id)}
                            >
                              {cardIdentity}
                            </button>
                          ) : !isCompactLayout ? (
                            <button
                              type="button"
                              className="rule-card-trigger is-inspectable"
                              aria-pressed={isInspected}
                              aria-label={`查看 @${rule.x_source_username} 到 ${channelTitle} 详情`}
                              disabled={busyId !== null}
                              onClick={() => setInspectedId(rule.id)}
                              onDoubleClick={() => {
                                if (canManage && busyId === null) openComposer(rule)
                              }}
                            >
                              {cardIdentity}
                            </button>
                          ) : canManage ? (
                            <button
                              type="button"
                              className="rule-card-trigger is-editable"
                              disabled={busyId !== null}
                              aria-label={`编辑 @${rule.x_source_username} 到 ${channelTitle}`}
                              onClick={() => openComposer(rule)}
                            >
                              {cardIdentity}
                            </button>
                          ) : (
                            <div className="rule-card-trigger">{cardIdentity}</div>
                          )}

                          <button
                            className="toggle rule-switch"
                            type="button"
                            role="switch"
                            aria-checked={running}
                            disabled={!allowed || busyId !== null || inSelectionMode}
                            title={allowed ? undefined : '当前角色无权执行此操作'}
                            aria-label={running ? `暂停 @${rule.x_source_username}` : `恢复 @${rule.x_source_username}`}
                            onClick={() => void toggleRule(rule)}
                          >
                            <span />
                          </button>
                        </div>

                        <div className="rule-card-footer">
                          <span className={`rule-card-status${hasWarning ? ' is-attention' : ''}`}>
                            {hasWarning && <span className="rules-signal-dot" aria-hidden="true" />}
                            <span>
                              {hasWarning
                                ? warningText
                                : isBusy
                                  ? '更新中…'
                                  : running
                                    ? '运行中'
                                    : '已暂停'}
                            </span>
                          </span>
                          <span className="rule-media-chip">{mediaChip}</span>
                        </div>
                      </article>
                    )
                  })}
                </div>

                {/* ───────── macOS 26 Sticky Right Column: Live Rule Inspector ───────── */}
                {!isCompactLayout && inspectedMeta && (
                  <aside className="rules-inspector" aria-label="规则详情">
                    <div className="rules-inspector-head">
                      <div className="rules-inspector-identity">
                        <Avatar
                          className="rules-inspector-emblem"
                          name={inspectedMeta.sourcePrimary}
                          src={inspectedMeta.source?.avatar_url}
                        />
                        <div className="rules-inspector-heading">
                          <h2 className="rules-inspector-title">
                            <span className="rules-inspector-entity">{inspectedMeta.sourcePrimary}</span>
                            <Icon name="forward" size={14} className="rules-inspector-arrow" />
                            <span className="rules-inspector-entity">{inspectedMeta.channelTitle}</span>
                          </h2>
                          <p className="rules-inspector-sub">
                            @{inspectedMeta.rule.x_source_username} · {inspectedMeta.running ? '运行中' : '已暂停'}
                          </p>
                        </div>
                      </div>

                      {canManage && (
                        <button
                          type="button"
                          className="rules-inspector-circle-btn"
                          aria-label={`编辑 @${inspectedMeta.rule.x_source_username} 到 ${inspectedMeta.channelTitle}`}
                          title="编辑配置"
                          disabled={busyId !== null}
                          onClick={() => openComposer(inspectedMeta.rule)}
                        >
                          <Icon name="edit" size={16} />
                        </button>
                      )}
                    </div>

                    {inspectedMeta.hasWarning && (
                      <div className="rules-inspector-notice">
                        <div className="rules-inspector-notice-copy">
                          <span className="rules-signal-dot" aria-hidden="true" />
                          <div className="rules-inspector-notice-text">
                            <div className="rules-inspector-notice-title">{inspectedMeta.issueTitle}</div>
                            {inspectedMeta.issueDesc && (
                              <div className="rules-inspector-notice-desc">{inspectedMeta.issueDesc}</div>
                            )}
                          </div>
                        </div>
                        <Link className="rules-inspector-notice-link" to={inspectedMeta.issueTo}>
                          {inspectedMeta.issueActionLabel}
                        </Link>
                      </div>
                    )}

                    <div className="rules-inspector-specs">
                      <div className="rules-spec-tile">
                        <div className="rules-spec-label">X 来源</div>
                        <div className="rules-spec-value">@{inspectedMeta.rule.x_source_username}</div>
                      </div>
                      <div className="rules-spec-tile">
                        <div className="rules-spec-label">目标频道</div>
                        <div className="rules-spec-value">{inspectedMeta.channelTitle}</div>
                      </div>
                      <div className="rules-spec-tile">
                        <div className="rules-spec-label">内容范围</div>
                        <div className="rules-spec-value">{describeRuleTypesTile(inspectedMeta.rule)}</div>
                      </div>
                      <div className="rules-spec-tile">
                        <div className="rules-spec-label">媒体策略</div>
                        <div className="rules-spec-value">{describeRuleMediaTile(inspectedMeta.rule)}</div>
                      </div>
                    </div>

                    <div className="rules-inspector-summary-wrap">
                      <div className="rules-summary-head">
                        <span className="rules-summary-title">规则摘要</span>
                        <span className="rules-summary-meta">{describeRule(inspectedMeta.rule)}</span>
                      </div>
                      <div className="rules-summary-card">
                        <p className="rules-summary-body">
                          {describeRuleSentence(
                            inspectedMeta.rule,
                            inspectedMeta.sourcePrimary,
                            inspectedMeta.channelTitle,
                          )}
                        </p>
                        <div className="rules-summary-footer">
                          <span>{inspectedMeta.running ? '自动转发后续新帖' : '暂停期间不转发新帖'}</span>
                          <Link
                            className="rules-summary-link"
                            to={`/deliveries?channel=${encodeURIComponent(inspectedMeta.rule.channel_id)}&source=${encodeURIComponent(inspectedMeta.rule.x_source_id)}`}
                          >
                            <span>投递记录</span>
                            <Icon name="external" size={14} />
                          </Link>
                        </div>
                      </div>
                    </div>

                    <div className="rules-inspector-actions">
                      <button
                        type="button"
                        className="rules-inspector-action-btn"
                        disabled={!inspectedMeta.canToggle || busyId !== null}
                        title={inspectedMeta.canToggle ? undefined : '当前角色无权执行此操作'}
                        onClick={() => void toggleRule(inspectedMeta.rule)}
                      >
                        <Icon name={inspectedMeta.running ? 'pause' : 'resume'} size={14} />
                        <span>{inspectedMeta.running ? '暂停规则' : '恢复规则'}</span>
                      </button>
                      <button
                        type="button"
                        className="rules-inspector-action-btn"
                        disabled={!canManage || busyId !== null}
                        title={canManage ? undefined : '当前角色无权编辑规则'}
                        onClick={() => openComposer(inspectedMeta.rule)}
                      >
                        <Icon name="edit" size={14} />
                        <span>编辑配置</span>
                      </button>
                    </div>
                  </aside>
                )}
              </div>
            ) : (
              <div className="empty-state rules-empty-filtered">
                <div className="resource-state-icon" aria-hidden="true">
                  <Icon name="filter" size={22} />
                </div>
                <h2>没有符合条件的规则</h2>
                <p>调整搜索内容或筛选条件。</p>
              </div>
            )}

            {inSelectionMode && (
              <div
                className={`lg-glass rule-batch-toolbar${hasBatchSelection ? ' has-selection' : ' is-idle'}`}
                role="group"
                aria-label="批量操作"
              >
                <div className="rule-batch-bar-main">
                  <span className="rule-batch-count">已选 {selectedVisible.length} 条</span>
                  <div className="rule-batch-buttons">
                    <button
                      className="btn secondary compact button"
                      type="button"
                      disabled={busyId !== null || !selectedVisible.some((rule) => rule.status === 'active')}
                      onClick={() => {
                        setLastBatchAction('paused')
                        setBatchAction('paused')
                      }}
                    >
                      批量暂停
                    </button>
                    {canManage && (
                      <button
                        className="btn secondary compact button"
                        type="button"
                        disabled={busyId !== null || !selectedVisible.some((rule) => rule.status === 'paused')}
                        onClick={() => {
                          setLastBatchAction('active')
                          setBatchAction('active')
                        }}
                      >
                        批量恢复
                      </button>
                    )}
                    {selectedVisible.length > 0 && busyId === null && (
                      <button
                        className="btn ghost compact button"
                        type="button"
                        onClick={() => setSelectedIds([])}
                      >
                        清除
                      </button>
                    )}
                  </div>
                </div>
                {(selectedIds.length > 0 || busyId === 'batch') && (
                  <small className="rule-batch-hint">
                    更改筛选会清空选择。{busyId === 'batch' ? '正在逐条更新，请稍候…' : '仅处理状态不同的规则。'}
                  </small>
                )}
              </div>
            )}
          </section>
        )}
      </div>

      {/* ───────── Pure Monochrome Rule Composer Sheet (New & Edit) ───────── */}
      <div
        ref={drawerBackdropRef}
        hidden={!showComposer}
        inert={!showComposer || removing !== null}
        className="drawer-backdrop rule-drawer-backdrop"
        role="presentation"
        onMouseDown={closeComposer}
      >
        <aside
          ref={drawerRef}
          className="drawer rule-drawer"
          data-keyboard-focus={drawerKeyboardFocus ? 'true' : undefined}
          role="dialog"
          aria-modal="true"
          aria-labelledby="rule-title"
          aria-describedby="rule-description"
          tabIndex={-1}
          onMouseDown={(event) => event.stopPropagation()}
          onPointerDownCapture={() => setDrawerKeyboardFocus(false)}
          onKeyDownCapture={(event) => {
            if (['Tab', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End', ' '].includes(event.key)) {
              setDrawerKeyboardFocus(true)
            }
          }}
        >
          <div
            className="drawer-grabber-zone"
            aria-hidden="true"
            onPointerDown={handleGrabberPointerDown}
            onPointerMove={handleGrabberPointerMove}
            onPointerUp={(event) => finishGrabberSwipe(event, false)}
            onPointerCancel={(event) => finishGrabberSwipe(event, true)}
          >
            <span className="drawer-grabber" />
          </div>

          <div className="rule-drawer-head">
            <div className="rule-drawer-head-copy">
              <h2 id="rule-title">{editing ? '编辑转发内容' : '新建转发规则'}</h2>
              <p id="rule-description" className="rule-drawer-desc">
                {editing ? '仅修改后续新帖的转发内容，运行状态保持不变。' : '创建成功后立即运行，自动转发符合条件的新帖。'}
              </p>
            </div>
            <button
              className="icon-button drawer-close-btn"
              type="button"
              aria-label="关闭抽屉"
              disabled={submitting || addingSource}
              onClick={closeComposer}
            >
              <Icon name="close" size={18} />
            </button>
          </div>

          <div className="rule-drawer-scroll">
            <form className="drawer-form" onSubmit={saveRule}>
              <div className="rule-drawer-body">
                {!editing && state === 'loading' && (
                  <p className="form-note" role="status">
                    正在读取账号与频道，请稍候。
                  </p>
                )}
                {!editing && state === 'error' && (
                  <ResourceError message="无法确认账号与频道状态，请重新读取。" retry={() => void load(false)} />
                )}

                {editing ? (
                  <div className="rule-fixed-route">
                    <div className="rule-fixed-entity">
                      <Avatar
                        className="rule-fixed-avatar"
                        name={sourceMap.get(editing.x_source_id)?.display_name || editing.x_source_username}
                        src={sourceMap.get(editing.x_source_id)?.avatar_url}
                      />
                      <div>
                        <strong>{sourceMap.get(editing.x_source_id)?.display_name || `@${editing.x_source_username}`}</strong>
                        <p>@{editing.x_source_username}</p>
                      </div>
                    </div>
                    <span className="rule-fixed-arrow" aria-hidden="true">
                      <Icon name="forward" size={14} />
                    </span>
                    <div className="rule-fixed-entity">
                      <Avatar
                        className="rule-fixed-avatar rule-avatar-channel"
                        name={editing.channel_title}
                        src={channelMap.get(editing.channel_id)?.avatar_url}
                      />
                      <div>
                        <strong>{editing.channel_title}</strong>
                        {editingChannelUsername && <p>@{editingChannelUsername}</p>}
                      </div>
                    </div>
                  </div>
                ) : (
                  <>
                    <div className="rule-picker-section">
                      <label className="rule-picker-label">
                        <span className="sh-label">从哪个 X 账号</span>
                        <select
                          className="rule-native-select"
                          name="source"
                          disabled={composerControlsDisabled}
                          data-autofocus={sources.length > 0 ? true : undefined}
                          aria-label="X 账号"
                          value={sourceId}
                          onChange={(event) => {
                            setSourceId(event.target.value)
                            setCreationResults([])
                          }}
                          required
                        >
                          <option value="" disabled>
                            选择已添加来源
                          </option>
                          {sources.map((source) => (
                            <option key={source.id} value={source.id} disabled={Boolean(sourceUnavailableReason(source))}>
                              @{source.username} · {sourceUnavailableReason(source) || '已验证'}
                            </option>
                          ))}
                        </select>
                      </label>
                      {!editing && state === 'ready' && availableSources.length === 0 && sources.length > 0 && (
                        <p className="inline-form-note">
                          没有已验证且启用的 X 账号。
                          <Link to="/sources">处理 X 账号状态</Link>
                        </p>
                      )}
                      {sources.length > 0 && (
                        <div className="acc-grid" role="presentation">
                          {sources.map((source) => {
                            const reason = sourceUnavailableReason(source)
                            const isSelected = source.id === sourceId
                            const displayName = source.display_name || source.username
                            return (
                              <button
                                key={source.id}
                                type="button"
                                tabIndex={-1}
                                aria-hidden="true"
                                data-source-option={source.id}
                                className={`acc${isSelected ? ' is-selected' : ''}${reason ? ' is-unavailable' : ''}`}
                                disabled={composerControlsDisabled || Boolean(reason)}
                                title={reason || `@${source.username}`}
                                onClick={() => {
                                  setSourceId(source.id)
                                  setCreationResults([])
                                }}
                              >
                                <span className="acc-check" aria-hidden="true">
                                  <Icon name="check" size={14} />
                                </span>
                                <Avatar className="acc-avatar" name={displayName} src={source.avatar_url} />
                                <span className="acc-n">{displayName}</span>
                                <span className="acc-h">{reason || `@${source.username}`}</span>
                              </button>
                            )
                          })}
                        </div>
                      )}

                      {inlineSourceExpanded ? (
                        <div className="rule-inline-add-box">
                          <div className="rule-inline-add-row">
                            <input
                              ref={inlineHandleInputRef}
                              className="rule-inline-add-input"
                              type="text"
                              name="inlineSourceHandle"
                              autoComplete="off"
                              autoCorrect="off"
                              autoCapitalize="none"
                              spellCheck={false}
                              enterKeyHint="done"
                              aria-label="添加 X 账号用户名"
                              data-autofocus={sources.length === 0 ? true : undefined}
                              placeholder="@openai"
                              value={inlineHandle}
                              disabled={composerControlsDisabled}
                              onChange={(event) => {
                                setInlineHandle(event.target.value)
                                if (inlineSourceError) setInlineSourceError('')
                              }}
                              onKeyDown={(event) => {
                                if (event.key === 'Enter') {
                                  event.preventDefault()
                                  void handleInlineAddSource()
                                }
                              }}
                            />
                            <button
                              type="button"
                              className="btn primary button rule-inline-add-submit"
                              disabled={composerControlsDisabled || !inlineHandle.trim()}
                              onClick={() => void handleInlineAddSource()}
                            >
                              {addingSource ? (
                                <>
                                  <Icon name="loading" size={16} motion="spin" />
                                  <span>验证中…</span>
                                </>
                              ) : (
                                '添加'
                              )}
                            </button>
                            {sources.length > 0 && (
                              <button
                                type="button"
                                className="icon-button rule-inline-add-cancel"
                                aria-label="收起添加账号"
                                disabled={addingSource}
                                onClick={() => {
                                  setShowInlineAddSource(false)
                                  setInlineHandle('')
                                  setInlineSourceError('')
                                  setInlineSourceNote('')
                                }}
                              >
                                <Icon name="close" size={16} />
                              </button>
                            )}
                          </div>
                          <p className="rule-extra-note">仅添加获授权的公开账号。验证会将用户名发给采集服务。</p>
                          {inlineSourceError && (
                            <p role="alert" className="rule-inline-feedback is-error">
                              {inlineSourceError}
                            </p>
                          )}
                          {inlineSourceNote && (
                            <p role="status" className="rule-inline-feedback is-note">
                              {inlineSourceNote}
                            </p>
                          )}
                        </div>
                      ) : (
                        <button
                          type="button"
                          className="rule-inline-add-trigger"
                          disabled={composerControlsDisabled}
                          onClick={openInlineAddSource}
                        >
                          <Icon name="add" size={16} />
                          <span>添加 @用户名</span>
                        </button>
                      )}
                    </div>

                    <div className="rule-picker-section">
                      <label className="rule-picker-label">
                        <span className="sh-label">转发到哪个频道</span>
                        <select
                          className="rule-native-select"
                          name="channel"
                          disabled={composerControlsDisabled}
                          aria-label="目标频道"
                          value={channelId}
                          onChange={(event) => {
                            const nextId = event.target.value
                            setChannelId(nextId)
                            setExtraChannels((current) => current.filter((id) => id !== nextId))
                          }}
                          required
                        >
                          <option value="" disabled>
                            选择已连接频道
                          </option>
                          {channels.map((channel) => (
                            <option key={channel.id} value={channel.id} disabled={Boolean(channelUnavailableReason(channel))}>
                              {channel.title} · {channelUnavailableReason(channel) || '权限正常'}
                            </option>
                          ))}
                        </select>
                      </label>
                      {!editing && state === 'ready' && availableChannels.length === 0 && channels.length > 0 && (
                        <p className="inline-form-note">
                          没有具备发布权限的频道。
                          <Link to="/channels">处理频道权限</Link>
                        </p>
                      )}
                      {!editing && state === 'ready' && channels.length === 0 && (
                        <div className="rule-inline-channel-empty">
                          <span className="rule-inline-channel-copy">还没有已绑定的 Telegram 频道</span>
                          <Link className="btn soft compact button rule-inline-channel-link" to="/channels?connect=1">
                            <Icon name="add" size={16} />
                            <span>绑定新频道</span>
                          </Link>
                        </div>
                      )}
                      {channels.length > 0 && (
                        <>
                          <div className="channel-opts" role="presentation">
                            {channels.map((channel) => {
                              const reason = channelUnavailableReason(channel)
                              const isSelected = channel.id === channelId
                              const desc = reason || (channel.username ? `@${channel.username}` : '')
                              return (
                                <button
                                  key={channel.id}
                                  type="button"
                                  tabIndex={-1}
                                  aria-hidden="true"
                                  data-channel-option={channel.id}
                                  className={`channel-opt${isSelected ? ' is-selected' : ''}${reason ? ' is-unavailable' : ''}`}
                                  disabled={composerControlsDisabled || Boolean(reason)}
                                  onClick={() => {
                                    setChannelId(channel.id)
                                    setExtraChannels((current) => current.filter((id) => id !== channel.id))
                                  }}
                                >
                                  <Avatar className="channel-opt-avatar" name={channel.title} src={channel.avatar_url} />
                                  <span className="channel-opt-main">
                                    <span className="channel-opt-title">{channel.title}</span>
                                    {desc && <span className="channel-opt-desc">{desc}</span>}
                                  </span>
                                  <span className="channel-opt-radio">
                                    <Icon name="check" size={14} />
                                  </span>
                                </button>
                              )
                            })}
                          </div>
                          <Link className="rule-inline-add-trigger rule-inline-bind-link" to="/channels?connect=1">
                            <Icon name="add" size={16} />
                            <span>绑定新频道</span>
                            <Icon name="next" size={14} className="rule-inline-bind-chevron" />
                          </Link>
                        </>
                      )}
                    </div>
                  </>
                )}

                <div className="rule-preset-section">
                  <span className="sh-label">转发内容</span>
                  {showComposer && (
                    <SegmentedControl
                      className="rule-preset-control"
                      ariaLabel="转发内容预设"
                      layoutId="rule-composer-preset"
                      fullWidth
                      value={activePreset}
                      onChange={(nextPreset) => {
                        if (nextPreset !== 'custom') applyPreset(nextPreset)
                      }}
                      options={rulePresetOptions}
                    />
                  )}
                </div>

                <div className="rule-disclosure-card">
                  <Disclosure
                    summary="更多筛选"
                    value={moreFiltersBadge}
                    open={moreFiltersOpen}
                    onToggle={setMoreFiltersOpen}
                  >
                    <fieldset className="rule-content-fieldset" disabled={composerControlsDisabled}>
                      <legend className="rule-sub-legend">帖子类型</legend>
                      <div className="rule-type-grid">
                        {contentTypeItems.map((item) => {
                          const entry = typeState[item.key]
                          return (
                            <label key={item.key} className={`rule-type-card${entry.checked ? ' is-checked' : ''}`}>
                              <input
                                className="rule-type-input"
                                type="checkbox"
                                name={item.name}
                                aria-label={item.label}
                                aria-describedby={`rule-type-desc-${item.key}`}
                                checked={entry.checked}
                                onChange={(event) => entry.set(event.target.checked)}
                              />
                              <span className="rule-type-copy">
                                <span className="rule-type-title">{item.label}</span>
                                <span className="rule-type-desc" id={`rule-type-desc-${item.key}`}>
                                  {item.desc}
                                </span>
                              </span>
                              <span className="rule-type-tick" aria-hidden="true">
                                <Icon name="check" size={14} />
                              </span>
                            </label>
                          )
                        })}
                      </div>

                      <div className="rule-media-options">
                        <label className="rule-switch-row">
                          <span className="rule-switch-copy">
                            <span className="rule-switch-title">包含图片/视频</span>
                            <span className="rule-switch-desc" id="rule-media-images-desc">
                              包括动图，关闭后只发文字和原帖链接
                            </span>
                          </span>
                          <span className={`rule-switch-track${includeImages ? ' is-on' : ''}`}>
                            <input
                              type="checkbox"
                              name="includeImages"
                              aria-label="包含图片/视频"
                              aria-describedby="rule-media-images-desc"
                              checked={includeImages}
                              onChange={(event) => setIncludeImages(event.target.checked)}
                            />
                            <span className="rule-switch-thumb" aria-hidden="true" />
                          </span>
                        </label>

                        <label className="rule-switch-row">
                          <span className="rule-switch-copy">
                            <span className="rule-switch-title">仅转发含图片的帖子</span>
                            <span className="rule-switch-desc" id="rule-media-require-desc">
                              至少一张照片，只有视频或动图时不转发
                            </span>
                          </span>
                          <span className={`rule-switch-track${requireImage ? ' is-on' : ''}`}>
                            <input
                              type="checkbox"
                              name="requireImage"
                              aria-label="仅转发含图片的帖子"
                              aria-describedby="rule-media-require-desc"
                              checked={requireImage}
                              onChange={(event) => setRequireImage(event.target.checked)}
                            />
                            <span className="rule-switch-thumb" aria-hidden="true" />
                          </span>
                        </label>
                        <label className="rule-switch-row">
                          <span className="rule-switch-copy">
                            <span className="rule-switch-title">仅转发含视频的帖子</span>
                            <span className="rule-switch-desc" id="rule-video-require-desc">
                              {requireImage ? '两项都开启时，必须同时有照片和视频' : '至少一段视频，动图不算视频'}
                            </span>
                          </span>
                          <span className={`rule-switch-track${requireVideo ? ' is-on' : ''}`}>
                            <input
                              type="checkbox" name="requireVideo" aria-label="仅转发含视频的帖子"
                              aria-describedby="rule-video-require-desc" checked={requireVideo}
                              onChange={(event) => setRequireVideo(event.target.checked)}
                            />
                            <span className="rule-switch-thumb" aria-hidden="true" />
                          </span>
                        </label>
                      </div>
                    </fieldset>

                    {!editing && channels.length > 1 && (
                      <fieldset
                        className="rule-extra-fieldset"
                        aria-label="同时创建到其他频道"
                        disabled={composerControlsDisabled}
                      >
                        <legend className="rule-sub-legend">同时创建到其他频道</legend>
                        <div className="rule-extra-list">
                          {channels
                            .filter((channel) => channel.id !== channelId)
                            .map((channel) => (
                              <label key={channel.id} className="check-field rule-extra-row">
                                <input
                                  type="checkbox"
                                  disabled={Boolean(channelUnavailableReason(channel))}
                                  checked={extraChannels.includes(channel.id)}
                                  onChange={(event) =>
                                    setExtraChannels((current) =>
                                      event.target.checked ? [...current, channel.id] : current.filter((id) => id !== channel.id),
                                    )
                                  }
                                />
                                <span>
                                  {channel.title}
                                  {channelUnavailableReason(channel) && ` · ${channelUnavailableReason(channel)}`}
                                  {rules.some((rule) => rule.channel_id === channel.id && rule.x_source_id === sourceId)
                                    ? '（已有规则，将跳过）'
                                    : ''}
                                </span>
                              </label>
                            ))}
                        </div>
                        <p className="rule-extra-note">每个频道独立创建，部分失败不影响已成功运行的规则。</p>
                      </fieldset>
                    )}
                  </Disclosure>
                </div>

                {canManage && creationReady && selectedTypes.length > 0 && !composerControlsDisabled && (
                  <RuleSamplePreview
                    key={JSON.stringify([workspaceId, sourceId])}
                    workspaceId={workspaceId}
                    draft={draftRule}
                    channels={availableChannels.filter((channel) => [channelId, ...extraChannels].includes(channel.id))}
                    primaryId={channelId}
                  />
                )}

                {creationResults.length > 0 && (
                  <section aria-label="逐频道创建结果" className="rule-creation-results">
                    <h3>逐频道结果</h3>
                    <ul>
                      {creationResults.map((result) => (
                        <li key={result.channelId}>
                          <strong>{channelMap.get(result.channelId)?.title ?? '目标频道'}</strong>：{result.message}
                        </li>
                      ))}
                    </ul>
                  </section>
                )}

                {formError && (
                  <p role="alert" className="inline-error">
                    {formError}
                  </p>
                )}
                {needsRead && (
                  <p role="alert" className="permission-note">
                    请求结果尚未确定，已停止继续操作。先读取服务端规则核对，不能直接重复提交。
                  </p>
                )}
                {(needsRead || creationResults.length > 0) && (
                  <button
                    className="btn btn-secondary button rule-reconcile-btn"
                    type="button"
                    disabled={submitting}
                    onClick={() => void reconcileRules()}
                  >
                    读取规则核对结果
                  </button>
                )}

                {editing && canManage && (
                  <div className="rule-delete-sheet-section">
                    <button
                      type="button"
                      className="rule-delete-sheet-btn"
                      disabled={submitting || addingSource || busyId !== null}
                      onClick={() => {
                        setRemoving(editing)
                        setDeleteError('')
                      }}
                    >
                      删除这条转发规则
                    </button>
                  </div>
                )}
              </div>

              <div className="rule-drawer-foot">
                <p className="rule-summary" aria-live="polite">
                  {summaryText}
                </p>
                <div className="drawer-actions">
                  <button
                    className="btn btn-secondary button"
                    type="button"
                    disabled={submitting || addingSource}
                    onClick={allTargetsExist && !needsRead ? finishComposer : closeComposer}
                  >
                    {allTargetsExist && !needsRead ? '完成' : '取消'}
                  </button>
                  <button
                    className="btn primary button"
                    type="submit"
                    disabled={submitting || addingSource || needsRead || allTargetsExist || (!editing && !creationReady)}
                  >
                    {submitting ? (
                      <>
                        <Icon name="loading" size={16} motion="spin" />
                        正在保存…
                      </>
                    ) : editing ? (
                      '保存转发内容'
                    ) : creationResults.length > 0 ? (
                      '明确重试未创建目标'
                    ) : (
                      '创建并运行'
                    )}
                  </button>
                </div>
              </div>
            </form>
          </div>
        </aside>
      </div>

      <ConfirmSheet
        open={batchAction !== null}
        onOpenChange={(open) => {
          if (!open) closeBatch()
        }}
        title={(batchAction ?? lastBatchAction) === 'paused' ? '批量暂停所选规则？' : '批量恢复所选规则？'}
        description={
          (batchAction ?? lastBatchAction) === 'paused'
            ? '暂停期间被领取的待发送任务会永久跳过，恢复后不会补发。'
            : '恢复需要频道权限与账号状态正常，此前跳过的任务不会补发。'
        }
        tone="primary"
        busy={busyId !== null}
        confirmLabel={busyId ? '正在逐条处理…' : (batchAction ?? lastBatchAction) === 'paused' ? '确认批量暂停' : '确认批量恢复'}
        onConfirm={() => {
          if (batchAction) void batchStatus(batchAction)
        }}
      >
        <p className="rule-batch-modal-meta">已选择 {selectedVisible.length} 条，仅处理状态不同的规则。</p>
        <ul className="rule-batch-targets">
          {selectedVisible.map((rule) => (
            <li key={rule.id}>
              <span className="rule-route-inline">
                <span>@{rule.x_source_username}</span>
                <Icon name="forward" size={14} />
                <span>{rule.channel_title}</span>
              </span>
            </li>
          ))}
        </ul>
      </ConfirmSheet>

      <ConfirmSheet
        open={removing !== null}
        onOpenChange={(open) => {
          if (!open) closeRemoval()
        }}
        title="删除这条转发规则？"
        description="停止此规则的后续转发；已有投递记录保留，不删除已发消息，也不影响其他工作空间。"
        tone="danger"
        busy={busyId !== null}
        confirmLabel={busyId ? '正在删除…' : '确认删除规则'}
        onConfirm={confirmDelete}
      >
        {removing && (
          <p className="rule-delete-route">
            <span className="rule-route-inline">
              <span>@{removing.x_source_username}</span>
              <Icon name="forward" size={14} />
              <span>{removing.channel_title}</span>
            </span>
          </p>
        )}
        {deleteError && (
          <p role="alert" className="inline-error">
            {deleteError}
          </p>
        )}
      </ConfirmSheet>
    </>
  )
}
