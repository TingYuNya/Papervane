import { useCallback, useRef, useState, type FormEvent } from 'react'
import { ApiError } from '../lib/api'
import {
  fetchPlatformResources,
  pauseOwnedWorkspace,
  type PlatformResource,
  type ResourceKind,
  type ResourceScope,
} from '../lib/platformResources'
import { useResource } from '../lib/useResource'
import { Icon } from './Icon'
import { ResourceEmpty, ResourceError, ResourceLoading } from './ResourceState'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { ConfirmSheet } from './ui/AdaptiveSheet'
import { InfoPopover } from './ui/Disclosure'
import { GroupedList } from './ui/GroupedList'
import './PlatformResourcesPanel.css'

const kinds: Record<ResourceKind, string> = {
  users: '用户',
  workspaces: '工作空间',
  channels: '频道',
  sources: 'X 来源',
  subscriptions: '转发规则',
}

const states: Record<string, string> = {
  active: '已启用',
  paused: '已暂停',
  pending_verification: '待验证',
  permission_lost: '权限丢失',
  disabled: '已停用',
  invalid: '已失效',
}

const statusTones: Record<string, StatusTone> = {
  active: 'success',
  paused: 'neutral',
  pending_verification: 'warning',
  permission_lost: 'danger',
  disabled: 'neutral',
  invalid: 'danger',
}

const workspaceDrillKinds: readonly Exclude<ResourceKind, 'users' | 'workspaces'>[] = [
  'channels',
  'sources',
  'subscriptions',
]

export function PlatformResourcesPanel() {
  const [scope, setScope] = useState<ResourceScope>({ kind: 'users', query: '' })
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<PlatformResource | null>(null)
  const [confirmTarget, setConfirmTarget] = useState<PlatformResource | null>(null)
  const [acknowledged, setAcknowledged] = useState(false)
  const [busy, setBusy] = useState(false)
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const [message, setMessage] = useState('')
  const [mutationError, setMutationError] = useState('')
  const pauseLock = useRef(false)
  const refreshButton = useRef<HTMLButtonElement>(null)

  const load = useCallback(() => fetchPlatformResources(scope), [scope])
  const { data, error, loading, reload } = useResource(load)

  const changeScope = (next: ResourceScope) => {
    if (pauseLock.current) return
    setSelected(null)
    setAcknowledged(false)
    setQuery(next.query)
    setScope(next)
    setNeedsRefresh(false)
    setMutationError('')
    setMessage('')
    reload()
  }

  const refresh = () => {
    if (pauseLock.current) return
    setSelected(null)
    setAcknowledged(false)
    setNeedsRefresh(false)
    setMutationError('')
    reload()
  }

  const search = (event: FormEvent) => {
    event.preventDefault()
    changeScope({ ...scope, query, cursor: undefined })
  }

  async function pause() {
    if (!selected || !acknowledged || pauseLock.current || needsRefresh) return
    pauseLock.current = true
    setBusy(true)
    setMutationError('')
    setMessage('')
    try {
      const result = await pauseOwnedWorkspace(selected.id, scope.owner?.id)
      setMessage(`已暂停「${selected.name}」的 ${result.paused_count} 条规则，请刷新资源核对状态。`)
      setSelected(null)
      setAcknowledged(false)
    } catch (reason) {
      const known = reason instanceof ApiError && reason.status >= 400 && reason.status < 500
      setMutationError(
        known
          ? `${reason.message}。请刷新资源后重新核对。`
          : '暂停结果未确定，请刷新资源核对后再操作。',
      )
      setSelected(null)
      setAcknowledged(false)
    } finally {
      pauseLock.current = false
      setBusy(false)
      setNeedsRefresh(true)
      requestAnimationFrame(() => refreshButton.current?.focus())
    }
  }

  const openPause = (item: PlatformResource) => {
    if (pauseLock.current || busy || needsRefresh) return
    setSelected(item)
    setConfirmTarget(item)
    setAcknowledged(false)
    setMutationError('')
  }

  const hasScopeChip = Boolean(scope.owner || scope.workspace)
  const hasActiveFilter = hasScopeChip || Boolean(scope.query.trim())

  return (
    <section className="platform-resources" aria-labelledby="platform-resources-title">
      <div className="platform-resource-head">
        <div className="platform-resource-heading">
          <h2 id="platform-resources-title">平台资源明细</h2>
          <InfoPopover label="平台资源与统计口径说明" title="资源与统计口径" align="start">
            <p>按用户筛选仅列出其拥有的个人或团队空间，不含仅作为成员加入的空间。</p>
            <p>
              {data?.day_utc
                ? `今日发送基于 ${data.day_utc}（UTC）的正式 Worker 成功观测（当日尚未结束，缺少观测显示「未知」，不构成完整投递审计）。活跃频道指已验证且 Bot 可发布的频道。`
                : '今日发送基于 UTC 当日正式 Worker 成功观测，缺少观测显示「未知」，不构成完整投递审计。活跃频道指已验证且 Bot 可发布的频道。'}
            </p>
          </InfoPopover>
        </div>

        <button
          ref={refreshButton}
          className={
            needsRefresh
              ? 'btn btn-soft btn-sm platform-resource-refresh'
              : 'btn btn-secondary btn-sm platform-resource-refresh'
          }
          type="button"
          onClick={refresh}
          disabled={loading || busy}
        >
          <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
          <span>刷新资源</span>
        </button>
      </div>

      <form className="platform-resource-search" onSubmit={search} role="search" aria-label="筛选平台资源">
        <div className="platform-resource-kind-wrap">
          <label className="sr-only" htmlFor="platform-resource-kind">
            资源类型
          </label>
          <select
            id="platform-resource-kind"
            name="resource-kind"
            className="platform-resource-kind-select"
            value={scope.kind}
            disabled={busy}
            onChange={(event) =>
              changeScope({ kind: event.target.value as ResourceKind, query: '' })
            }
          >
            {Object.entries(kinds).map(([kind, label]) => (
              <option value={kind} key={kind}>
                {label}
              </option>
            ))}
          </select>
          <span className="platform-resource-select-caret" aria-hidden="true">
            <Icon name="next" size={14} />
          </span>
        </div>

        <div className="platform-resource-searchbox">
          <label className="sr-only" htmlFor="platform-resource-query">
            搜索名称、用户名或 ID
          </label>
          <Icon name="search" size={16} className="platform-resource-search-icon" />
          <input
            id="platform-resource-query"
            name="resource-query"
            type="search"
            enterKeyHint="search"
            autoComplete="off"
            autoCorrect="off"
            spellCheck={false}
            maxLength={120}
            placeholder="名称、@用户名或 ID"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            disabled={busy}
          />
          {query && (
            <button
              type="button"
              className="platform-resource-search-clear"
              aria-label="清空搜索"
              disabled={busy}
              onClick={() => {
                setQuery('')
                if (scope.query) {
                  changeScope({ ...scope, query: '', cursor: undefined })
                }
              }}
            >
              <Icon name="close" size={14} />
            </button>
          )}
        </div>

        <button
          type="submit"
          className="btn btn-secondary btn-sm platform-resource-submit"
          aria-label="查询资源"
          disabled={busy || loading}
        >
          查询
        </button>
      </form>

      {hasScopeChip && (
        <div className="platform-resource-scope-bar">
          <span className="platform-resource-scope-chip">
            <span className="platform-resource-scope-label">
              {scope.owner
                ? `仅显示「${scope.owner.name}」拥有的空间`
                : `仅显示空间「${scope.workspace?.name}」的${kinds[scope.kind]}`}
            </span>
            <button
              type="button"
              className="platform-resource-scope-clear"
              aria-label="清除范围"
              disabled={busy}
              onClick={() => changeScope({ kind: scope.kind, query: '' })}
            >
              <Icon name="close" size={14} />
            </button>
          </span>
        </div>
      )}

      {message && (
        <p role="status" className="platform-resource-status">
          {message}
        </p>
      )}
      {mutationError && (
        <p role="alert" className="form-error platform-resource-alert">
          {mutationError}
        </p>
      )}

      {loading && <ResourceLoading label="正在读取平台资源…" />}
      {!loading && error && <ResourceError message={error} retry={refresh} />}
      {!loading && !error && data && (
        <>
          {data.items.length === 0 ? (
            <ResourceEmpty
              title="没有匹配的资源"
              description={hasActiveFilter ? '调整搜索关键词或清除筛选范围。' : '当前分类下暂无记录。'}
              action={
                hasActiveFilter ? (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    disabled={busy}
                    onClick={() => changeScope({ kind: scope.kind, query: '' })}
                  >
                    清除筛选
                  </button>
                ) : undefined
              }
            />
          ) : (
            <GroupedList as="ul" inset="default" className="platform-resource-list">
              {data.items.map((item) => {
                const displayName = item.name || '未命名'
                const hasActions = scope.kind === 'users' || scope.kind === 'workspaces'

                return (
                  <li key={item.id} className="platform-resource-item">
                    <div className="platform-resource-row">
                      <div className="platform-resource-identity">
                        <div className="platform-resource-title-line">
                          <strong>{displayName}</strong>
                          {item.username && (
                            <span className="platform-resource-handle">@{item.username}</span>
                          )}
                          {scope.kind === 'workspaces' && (
                            <span className="platform-resource-kind-tag">
                              {item.personal ? '个人空间' : '团队空间'}
                            </span>
                          )}
                          {item.status && (
                            <StatusBadge
                              variant="dot"
                              tone={statusTones[item.status] ?? 'neutral'}
                            >
                              {states[item.status] ?? '未知状态'}
                            </StatusBadge>
                          )}
                        </div>

                        {scope.kind === 'users' && (
                          <p className="platform-resource-metrics">
                            Telegram ID：{item.telegram_id} · 拥有 {item.owned_workspaces} 个空间
                          </p>
                        )}
                        {scope.kind === 'workspaces' && (
                          <p className="platform-resource-metrics">
                            活跃频道 {item.active_channels} · 活跃规则 {item.active_subscriptions} ·
                            今日发送 {item.today_sent === null ? '未知' : item.today_sent}
                          </p>
                        )}
                        {scope.kind === 'channels' && (
                          <p className="platform-resource-metrics">
                            {item.workspace_name ? `空间：${item.workspace_name} · ` : ''}
                            活跃规则 {item.active_subscriptions} · 连续失败{' '}
                            {item.consecutive_failures ?? '尚未读取'}
                          </p>
                        )}
                        {scope.kind === 'sources' && (
                          <p className="platform-resource-metrics">
                            关联空间 {item.workspace_count} · 活跃规则 {item.active_subscriptions}
                          </p>
                        )}
                        {scope.kind === 'subscriptions' && item.workspace_name && (
                          <p className="platform-resource-metrics">空间：{item.workspace_name}</p>
                        )}

                        <small className="platform-resource-id">ID：{item.id}</small>
                      </div>

                      {hasActions && (
                        <div className="platform-resource-actions">
                          {scope.kind === 'users' && (
                            <button
                              type="button"
                              className="platform-resource-action-drill"
                              aria-label={`查看 ${item.name} 拥有的空间`}
                              disabled={busy}
                              onClick={() =>
                                changeScope({
                                  kind: 'workspaces',
                                  query: '',
                                  owner: { id: item.id, name: item.name },
                                })
                              }
                            >
                              <span>拥有的空间</span>
                              <Icon name="next" size={14} />
                            </button>
                          )}
                          {scope.kind === 'workspaces' && (
                            <>
                              {workspaceDrillKinds.map((kind) => (
                                <button
                                  key={kind}
                                  type="button"
                                  className="platform-resource-action-drill"
                                  aria-label={`查看${kinds[kind]}`}
                                  disabled={busy}
                                  onClick={() =>
                                    changeScope({
                                      kind,
                                      query: '',
                                      workspace: { id: item.id, name: item.name },
                                    })
                                  }
                                >
                                  <span>{kinds[kind]}</span>
                                  <Icon name="next" size={14} />
                                </button>
                              ))}
                              <button
                                type="button"
                                className="btn btn-danger btn-sm platform-resource-action-danger"
                                aria-label={`暂停空间 ${item.name}`}
                                aria-haspopup="dialog"
                                disabled={busy || needsRefresh || !item.active_subscriptions}
                                onClick={() => openPause(item)}
                              >
                                <Icon name="pause" size={14} />
                                <span>暂停空间</span>
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  </li>
                )
              })}
            </GroupedList>
          )}

          <div className="platform-resource-pagination">
            <span className="platform-resource-count">本页 {data.items.length} 条</span>
            <div className="platform-resource-page-actions">
              {scope.cursor && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm platform-resource-page-btn"
                  disabled={busy}
                  onClick={() => changeScope({ ...scope, cursor: undefined })}
                >
                  <Icon name="back" size={14} />
                  <span>回到首页</span>
                </button>
              )}
              <button
                type="button"
                className="btn btn-secondary btn-sm platform-resource-page-btn platform-resource-page-next"
                aria-label="下一页资源"
                disabled={busy || !data.next_cursor}
                onClick={() =>
                  data.next_cursor && changeScope({ ...scope, cursor: data.next_cursor })
                }
              >
                <span>下一页</span>
                <Icon name="next" size={14} />
              </button>
            </div>
          </div>
        </>
      )}

      <ConfirmSheet
        open={Boolean(selected)}
        onOpenChange={(nextOpen) => {
          if (!nextOpen && !busy) {
            setSelected(null)
            setAcknowledged(false)
          }
        }}
        tone="danger"
        title={confirmTarget ? `暂停空间「${confirmTarget.name || '未命名'}」？` : '暂停空间？'}
        description={
          confirmTarget
            ? `将暂停当前启用的 ${confirmTarget.active_subscriptions ?? 0} 条规则（历史记录保留，不自动恢复）；发送中的任务可能继续完成且无法撤回。`
            : undefined
        }
        cancelLabel="取消"
        confirmLabel={busy ? '正在暂停…' : '确认暂停此空间'}
        busy={busy}
        confirmDisabled={!acknowledged || needsRefresh}
        onConfirm={pause}
      >
        {confirmTarget && (
          <>
            <dl className="platform-resource-confirm-meta">
              <div>
                <dt>目标空间</dt>
                <dd>{confirmTarget.name || '未命名'}</dd>
              </div>
              <div>
                <dt>空间 ID</dt>
                <dd>
                  <code>{confirmTarget.id}</code>
                </dd>
              </div>
              {scope.owner && (
                <div>
                  <dt>所属用户</dt>
                  <dd>{scope.owner.name}</dd>
                </div>
              )}
              <div>
                <dt>活跃规则</dt>
                <dd>{confirmTarget.active_subscriptions ?? 0} 条</dd>
              </div>
            </dl>
            <label className="platform-resource-ack">
              <input
                name="resource-pause-ack"
                type="checkbox"
                checked={acknowledged}
                onChange={(event) => setAcknowledged(event.target.checked)}
                disabled={busy}
              />
              <span>我已核对空间和影响范围</span>
            </label>
          </>
        )}
      </ConfirmSheet>
    </section>
  )
}
