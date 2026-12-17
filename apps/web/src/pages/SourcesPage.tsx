import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Avatar } from '../components/Avatar'
import { Icon } from '../components/Icon'
import { PageHeader } from '../components/PageHeader'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { StatusBadge, type StatusTone } from '../components/StatusBadge'
import { AdaptiveSheet, ConfirmSheet } from '../components/ui/AdaptiveSheet'
import { GroupedList } from '../components/ui/GroupedList'
import { SegmentedControl, type SegmentedOption } from '../components/ui/SegmentedControl'
import {
  ApiError,
  createXSource,
  fetchXSources,
  setXSourceEnabled,
  unfollowXSource,
  type WorkspaceRole,
  type XSource,
  type XSourceStatus,
} from '../lib/api'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import './SourcesPage.css'

type SourceStatusFilter = 'all' | 'active' | 'attention'

const statusMeta: Record<XSourceStatus, { label: string; tone: StatusTone }> = {
  pending_verification: { label: '等待验证', tone: 'warning' },
  active: { label: '已验证', tone: 'success' },
  invalid: { label: '账号无效', tone: 'danger' },
  disabled: { label: '已停用', tone: 'neutral' },
}

const statusFilterOptions: ReadonlyArray<SegmentedOption<SourceStatusFilter>> = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '可用' },
  { value: 'attention', label: '需处理' },
]

export function SourcesPage({
  workspaceId,
  role,
  notify,
}: {
  workspaceId: string
  role: WorkspaceRole
  notify: (message: string) => void
}) {
  const [params, setParams] = useSearchParams()
  const rawFilter = params.get('status') ?? 'all'
  const statusFilter: SourceStatusFilter =
    rawFilter === 'active' || rawFilter === 'attention' ? rawFilter : 'all'
  const canManage = role === 'owner' || role === 'admin'
  const [sources, setSources] = useState<XSource[]>([])
  const [query, setQuery] = useState('')
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [showComposer, setShowComposer] = useState(params.get('new') === '1' && canManage)
  const [recentAdded, setRecentAdded] = useState<XSource | null>(null)
  const [username, setUsername] = useState('')
  const [composerInitialUsername, setComposerInitialUsername] = useState('')
  const [addError, setAddError] = useState('')
  const [addNeedsRead, setAddNeedsRead] = useState(false)
  const addLocked = useRef(false)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  const [submitting, setSubmitting] = useState(false)
  const [removing, setRemoving] = useState<XSource | null>(null)
  const [removeError, setRemoveError] = useState('')
  const [needsRead, setNeedsRead] = useState(false)
  const unknownRemovalIds = useRef(new Set<string>())
  const addButtonRef = useRef<HTMLButtonElement>(null)
  const composerTriggerRef = useRef<HTMLElement | null>(null)

  const closeRemoval = useCallback(() => {
    if (!submitting) {
      setRemoving(null)
      setRemoveError('')
      setNeedsRead(false)
    }
  }, [submitting])

  const isComposerDirty = showComposer && Boolean(username) && username !== composerInitialUsername
  const { confirmDiscard: confirmClose, markSaved } = useUnsavedChanges(isComposerDirty, submitting)

  const clearNewParam = useCallback(() => {
    setParams(
      (current) => {
        if (!current.has('new')) return current
        const next = new URLSearchParams(current)
        next.delete('new')
        return next
      },
      { replace: true },
    )
  }, [setParams])

  const closeComposer = useCallback(() => {
    if (!submitting && confirmClose()) {
      setShowComposer(false)
      setUsername('')
      setComposerInitialUsername('')
      setAddError('')
      setAddNeedsRead(false)
      clearNewParam()
    }
  }, [clearNewParam, confirmClose, submitting])

  const openAddComposer = useCallback((trigger?: HTMLElement | null) => {
    composerTriggerRef.current = trigger ?? addButtonRef.current
    setComposerInitialUsername('')
    setUsername('')
    setAddError('')
    setAddNeedsRead(false)
    setShowComposer(true)
  }, [])

  const openRetryComposer = useCallback((source: XSource, trigger: HTMLElement) => {
    composerTriggerRef.current = trigger
    const prefilled = `@${source.username}`
    setComposerInitialUsername(prefilled)
    setUsername(prefilled)
    setAddError('')
    setAddNeedsRead(false)
    setShowComposer(true)
  }, [])

  const handleStatusChange = useCallback(
    (nextStatus: SourceStatusFilter) => {
      setParams((current) => {
        const next = new URLSearchParams(current)
        if (nextStatus === 'all') next.delete('status')
        else next.set('status', nextStatus)
        return next
      })
    },
    [setParams],
  )

  const resetFilters = useCallback(() => {
    setQuery('')
    if (statusFilter !== 'all') {
      handleStatusChange('all')
    }
  }, [handleStatusChange, statusFilter])

  const load = useCallback(async () => {
    setState('loading')
    try {
      setSources(await fetchXSources(workspaceId))
      setError('')
      setState('ready')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'X 来源读取失败')
      setState('error')
    }
  }, [workspaceId])

  useEffect(() => {
    let active = true
    void fetchXSources(workspaceId)
      .then((rows) => {
        if (!active) return
        setSources(rows)
        setError('')
        setState('ready')
      })
      .catch((reason: unknown) => {
        if (!active) return
        setError(reason instanceof Error ? reason.message : 'X 来源读取失败')
        setState('error')
      })
    return () => {
      active = false
    }
  }, [workspaceId])

  const filtered = useMemo(
    () =>
      sources.filter(
        (source) =>
          `${source.username}${source.display_name}`.toLowerCase().includes(query.toLowerCase()) &&
          (statusFilter === 'active'
            ? source.source_status === 'active' && source.workspace_status === 'enabled'
            : statusFilter === 'attention'
              ? source.source_status !== 'active' || source.workspace_status !== 'enabled'
              : true),
      ),
    [query, sources, statusFilter],
  )

  const readyCount = useMemo(
    () =>
      sources.filter(
        (source) => source.source_status === 'active' && source.workspace_status === 'enabled',
      ).length,
    [sources],
  )

  async function unfollow() {
    if (!removing || submitting || needsRead) return
    setSubmitting(true)
    setRemoveError('')
    try {
      const result = await unfollowXSource(workspaceId, removing.id)
      setSources((current) => current.filter((item) => item.id !== removing.id))
      setRemoving(null)
      setRecentAdded((current) => (current?.id === removing.id ? null : current))
      window.requestAnimationFrame(() => addButtonRef.current?.focus())
      notify(
        `已取消关注 @${removing.username}，暂停 ${result.paused_subscriptions} 条规则，取消 ${result.skipped_deliveries} 条待发送任务。`,
      )
    } catch (reason) {
      setRemoveError(reason instanceof Error ? reason.message : '取消关注失败')
      if (!(reason instanceof ApiError) || reason.status >= 500) {
        unknownRemovalIds.current.add(removing.id)
        setNeedsRead(true)
      }
    } finally {
      setSubmitting(false)
    }
  }

  async function readRemovalResult() {
    setSubmitting(true)
    try {
      const current = await fetchXSources(workspaceId)
      setSources(current)
      setNeedsRead(false)
      if (removing) unknownRemovalIds.current.delete(removing.id)
      if (!current.some((item) => item.id === removing?.id)) {
        setRemoving(null)
        window.requestAnimationFrame(() => addButtonRef.current?.focus())
        notify('已确认该账号不在当前关注列表中。')
      } else {
        setRemoveError('该账号仍在关注列表中，可再次确认取消关注。')
      }
    } catch {
      setRemoveError('仍无法读取结果，请稍后刷新核对，避免重复提交。')
    } finally {
      setSubmitting(false)
    }
  }

  async function addSource(event: FormEvent) {
    event.preventDefault()
    if (!canManage || addLocked.current || addNeedsRead || !username.trim()) return
    addLocked.current = true
    setSubmitting(true)
    setAddError('')
    try {
      const created = await createXSource(workspaceId, username)
      if (!alive.current) return
      if (!created?.id || created.source_status !== 'active' || !created.x_user_id) {
        throw new Error('账号验证结果未完整返回，请读取关注列表核对。')
      }
      setSources((current) => [...current.filter((item) => item.id !== created.id), created])
      setQuery('')
      setUsername('')
      setComposerInitialUsername('')
      markSaved()
      setShowComposer(false)
      if (params.has('status') || params.has('new')) {
        setParams(
          (current) => {
            const next = new URLSearchParams(current)
            next.delete('status')
            next.delete('new')
            return next
          },
          { replace: true },
        )
      }
      setRecentAdded(created.workspace_status === 'enabled' ? created : null)
      notify(
        created.workspace_status === 'enabled'
          ? 'X 账号已验证并添加，可以直接创建转发规则。'
          : 'X 账号已通过验证，当前空间仍保持停用。',
      )
    } catch (reason) {
      if (!alive.current) return
      const unknown = !(reason instanceof ApiError) || reason.status >= 500
      setAddNeedsRead(unknown)
      setAddError(
        `${reason instanceof Error ? reason.message : 'X 账号验证失败'}${unknown ? ' 添加结果尚未确认，请先读取关注列表核对。' : ''}`,
      )
    } finally {
      addLocked.current = false
      if (alive.current) setSubmitting(false)
    }
  }

  async function readAddResult() {
    if (addLocked.current) return
    addLocked.current = true
    setSubmitting(true)
    try {
      const current = await fetchXSources(workspaceId)
      if (!alive.current) return
      setSources(current)
      const expected = username
        .trim()
        .replace(/^(?:https:\/\/)?(?:www\.)?(?:x|twitter)\.com\//i, '')
        .replace(/[?#].*$/, '')
        .replace(/^\/+|\/+$/g, '')
        .replace(/^@/, '')
        .toLowerCase()
      const found = current.find(
        (item) =>
          item.username.toLowerCase() === expected &&
          item.source_status === 'active' &&
          item.x_user_id,
      )
      setAddNeedsRead(false)
      if (found) {
        setQuery('')
        setUsername('')
        setComposerInitialUsername('')
        markSaved()
        setShowComposer(false)
        setAddError('')
        if (params.has('status') || params.has('new')) {
          setParams(
            (currentParams) => {
              const next = new URLSearchParams(currentParams)
              next.delete('status')
              next.delete('new')
              return next
            },
            { replace: true },
          )
        }
        notify('该账号已在关注列表中，本次验证结果仍需核对。')
      } else {
        setAddError('尚未找到验证通过的账号，可检查凭证、额度与用户名后重试。')
      }
    } catch {
      if (alive.current) setAddError('仍无法读取关注列表，请稍后再次核对，避免重复提交。')
    } finally {
      addLocked.current = false
      if (alive.current) setSubmitting(false)
    }
  }

  async function toggle(source: XSource) {
    setBusyId(source.id)
    try {
      const updated = await setXSourceEnabled(
        workspaceId,
        source.id,
        source.workspace_status !== 'enabled',
      )
      setSources((current) => current.map((item) => (item.id === updated.id ? updated : item)))
      if (updated.workspace_status !== 'enabled') {
        setRecentAdded((current) => (current?.id === updated.id ? null : current))
      }
      notify(
        updated.workspace_status === 'enabled'
          ? 'X 来源已启用。'
          : 'X 来源已停用，相关运行规则已暂停。',
      )
    } catch (reason) {
      notify(reason instanceof Error ? reason.message : 'X 来源状态更新失败')
    } finally {
      setBusyId(null)
    }
  }

  const subtitle =
    state === 'ready'
      ? `${sources.length} 个账号 · ${readyCount} 个可用`
      : '管理关注的公开 X 账号'

  return (
    <>
      <div className="page-wrap sources-page" inert={showComposer || removing !== null}>
        <div className="sources-header">
          <Link to="/settings" className="subpage-back-link">
            <Icon name="back" size={14} />
            <span>返回设置</span>
          </Link>
          <PageHeader
            className="sources-page-header"
            title="X 账号"
            description={subtitle}
            actions={
              <button
                ref={addButtonRef}
                className="btn primary button sources-add-btn"
                type="button"
                disabled={!canManage}
                title={canManage ? undefined : '当前角色无权添加来源'}
                onClick={(event) => openAddComposer(event.currentTarget)}
              >
                <Icon name="add" size={16} />
                添加 X 账号
              </button>
            }
          />
        </div>

        <section className="sources-toolbar" aria-label="筛选 X 账号">
          <div className="sources-toolbar-search-row">
            <label className="search-field sources-search">
              <Icon name="search" size={16} />
              <span className="sr-only">搜索 X 账号</span>
              <input
                name="search"
                type="search"
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                enterKeyHint="search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索用户名或显示名称"
              />
            </label>
            <span className="sources-count-pill" aria-live="polite">
              {filtered.length} 个来源
            </span>
          </div>
          <SegmentedControl
            className="sources-status-control"
            ariaLabel="来源状态"
            layoutId="sources-status-filter"
            size="sm"
            value={statusFilter}
            onChange={handleStatusChange}
            options={statusFilterOptions}
          />
        </section>

        {recentAdded && (
          <div className="source-next-banner" role="status">
            <div className="source-next-banner-body">
              <span className="source-next-icon" aria-hidden="true">
                <Icon name="check" size={14} weight="bold" />
              </span>
              <span className="source-next-copy">
                已添加 <strong>@{recentAdded.username}</strong>，可立即创建转发规则。
              </span>
            </div>
            <div className="source-next-banner-actions">
              <Link
                className="source-next-cta"
                to={`/rules?new=1&source=${encodeURIComponent(recentAdded.id)}`}
              >
                为其创建转发规则
                <Icon name="forward" size={14} />
              </Link>
              <button
                className="source-next-close"
                type="button"
                aria-label="关闭下一步提示"
                onClick={() => setRecentAdded(null)}
              >
                <Icon name="close" size={16} />
              </button>
            </div>
          </div>
        )}

        {state === 'loading' && <ResourceLoading label="正在读取 X 来源…" />}
        {state === 'error' && <ResourceError message={error} retry={() => void load()} />}
        {state === 'ready' && sources.length === 0 && (
          <ResourceEmpty
            title="还没有关注 X 账号"
            description="添加公开 X 用户名后，系统会自动验证账号并准备采集。"
            action={
              canManage ? (
                <button
                  className="btn primary button"
                  type="button"
                  onClick={(event) => openAddComposer(event.currentTarget)}
                >
                  添加第一个账号
                </button>
              ) : undefined
            }
          />
        )}
        {state === 'ready' && sources.length > 0 && filtered.length > 0 && (
          <GroupedList as="ul" inset="none" className="sources-list" aria-label="已关注的 X 账号">
            {filtered.map((source) => {
              const meta = statusMeta[source.source_status]
              const enabled = source.workspace_status === 'enabled'
              const needsVerificationRetry =
                source.source_status === 'pending_verification' ||
                source.source_status === 'invalid'
              const showPausedHint = !enabled && source.source_status !== 'disabled'
              const showPlatformDisabledHint = source.source_status === 'disabled'
              const showRetryHint = canManage && needsVerificationRetry
              const isBusy = busyId === source.id

              return (
                <li
                  className={enabled ? 'source-row' : 'source-row is-paused'}
                  key={source.id}
                >
                  <div className="source-row-main">
                    <Avatar
                      className="source-row-avatar"
                      size="md"
                      tone="source"
                      name={source.display_name || source.username}
                      src={source.avatar_url}
                    />
                    <div className="source-row-identity">
                      <h2 className="source-row-name">{source.display_name}</h2>
                      <div className="source-row-meta">
                        <span className="source-row-handle">@{source.username}</span>
                        <StatusBadge
                          tone={enabled ? meta.tone : 'neutral'}
                          variant="dot"
                        >
                          {enabled ? meta.label : '已停用'}
                        </StatusBadge>
                      </div>
                      {(showPausedHint || showPlatformDisabledHint || showRetryHint) && (
                        <div className="source-row-notes">
                          {showPlatformDisabledHint && (
                            <p className="source-row-note">账号已被平台停用</p>
                          )}
                          {showPausedHint && <p className="source-row-note">请先启用此账号</p>}
                          {showRetryHint && (
                            <p className="source-row-note is-warn">
                              {source.source_status === 'invalid'
                                ? '账号验证失败，可重试自动验证'
                                : '验证尚未完成，可重试自动验证'}
                            </p>
                          )}
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="source-row-actions">
                    {canManage && enabled && source.source_status === 'active' && (
                      <Link
                        className="source-row-btn source-row-btn-accent"
                        to={`/rules?new=1&source=${encodeURIComponent(source.id)}`}
                        aria-label={`为 @${source.username} 创建转发规则`}
                      >
                        <Icon name="rules" size={16} />
                        <span>创建规则</span>
                      </Link>
                    )}
                    {showRetryHint && (
                      <button
                        className="source-row-btn source-row-btn-accent"
                        type="button"
                        disabled={busyId !== null || submitting}
                        aria-label={`重试验证 @${source.username}`}
                        onClick={(event) => openRetryComposer(source, event.currentTarget)}
                      >
                        <Icon name="retry" size={16} />
                        <span>重试验证</span>
                      </button>
                    )}
                    <button
                      className="source-row-btn source-row-btn-neutral"
                      type="button"
                      disabled={!canManage || isBusy}
                      aria-label={enabled ? `停用 @${source.username}` : `启用 @${source.username}`}
                      onClick={() => void toggle(source)}
                    >
                      {isBusy ? (
                        <Icon name="loading" size={16} motion="spin" />
                      ) : enabled ? (
                        <Icon name="pause" size={16} />
                      ) : (
                        <Icon name="resume" size={16} />
                      )}
                      <span>{enabled ? '停用' : '启用'}</span>
                    </button>
                    {canManage && (
                      <button
                        className="source-row-btn source-row-btn-danger"
                        type="button"
                        disabled={busyId !== null || submitting}
                        onClick={() => {
                          setRemoveError('')
                          setNeedsRead(unknownRemovalIds.current.has(source.id))
                          setRemoving(source)
                        }}
                        aria-label={`取消关注 @${source.username}`}
                      >
                        <span>取消关注</span>
                      </button>
                    )}
                  </div>
                </li>
              )
            })}
          </GroupedList>
        )}
        {state === 'ready' && sources.length > 0 && filtered.length === 0 && (
          <div className="source-empty">
            <span className="source-empty-icon" aria-hidden="true">
              <Icon name="search" size={22} />
            </span>
            <h2>没有找到账号</h2>
            <p>
              {query.trim()
                ? `没有匹配「${query.trim()}」的关注账号。`
                : '当前筛选条件下没有符合的账号。'}
            </p>
            <button className="btn ghost button" type="button" onClick={resetFilters}>
              清除筛选
            </button>
          </div>
        )}
      </div>

      <ConfirmSheet
        open={removing !== null}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeRemoval()
        }}
        title={removing ? `取消关注 @${removing.username}？` : '取消关注'}
        description="将暂停关联规则并跳过未开始的任务；历史投递和规则会保留，其他工作空间不受影响。"
        tone={needsRead ? 'primary' : 'danger'}
        confirmLabel={
          needsRead ? (
            '读取最新结果'
          ) : submitting ? (
            <>
              <Icon name="loading" size={16} motion="spin" />
              正在处理…
            </>
          ) : (
            '确认取消关注'
          )
        }
        cancelLabel="取消"
        busy={submitting}
        onConfirm={needsRead ? readRemovalResult : unfollow}
      >
        {removeError && (
          <p role="alert" className="inline-error">
            {removeError}
          </p>
        )}
        {needsRead && (
          <p className="form-note">请求结果尚不明确，先读取关注列表核对后再决定是否重试。</p>
        )}
      </ConfirmSheet>

      <AdaptiveSheet.Root
        open={showComposer}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeComposer()
        }}
        size="md"
        desktopVariant="center"
        busy={submitting}
        closeLabel="关闭添加窗口"
        className="source-add-sheet"
        finalFocus={composerTriggerRef}
      >
        <AdaptiveSheet.Header
          title="输入公开用户名"
          description="支持 @用户名 或主页链接，提交后自动验证该公开账号是否有效，仅读取公开内容。"
          closeLabel="关闭添加窗口"
        />
        <form className="source-sheet-form" onSubmit={addSource}>
          <AdaptiveSheet.Body hasFooter className="source-sheet-body">
            <label className="field source-sheet-field">
              <span>X 用户名</span>
              <input
                name="username"
                type="text"
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                enterKeyHint="done"
                data-autofocus
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                placeholder="例如 @OpenAI 或 https://x.com/OpenAI"
                disabled={submitting || addNeedsRead}
                required
              />
            </label>
            {addError && (
              <p className="inline-error" role="alert">
                {addError}
              </p>
            )}
          </AdaptiveSheet.Body>
          <AdaptiveSheet.Footer className="source-sheet-footer">
            <button
              className="btn secondary button"
              type="button"
              disabled={submitting}
              onClick={closeComposer}
            >
              取消
            </button>
            {addNeedsRead ? (
              <button
                className="btn primary button"
                type="button"
                disabled={submitting}
                onClick={() => void readAddResult()}
              >
                {submitting ? (
                  <>
                    <Icon name="loading" size={16} motion="spin" />
                    正在核对…
                  </>
                ) : (
                  '读取关注列表核对'
                )}
              </button>
            ) : (
              <button
                className="btn primary button"
                type="submit"
                disabled={submitting || !username.trim()}
              >
                {submitting ? (
                  <>
                    <Icon name="loading" size={16} motion="spin" />
                    正在验证账号…
                  </>
                ) : (
                  '验证并添加账号'
                )}
              </button>
            )}
          </AdaptiveSheet.Footer>
        </form>
      </AdaptiveSheet.Root>
    </>
  )
}
