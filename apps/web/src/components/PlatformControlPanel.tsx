import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import {
  ApiError,
  fetchPlatformControlTargets,
  fetchPlatformPolicy,
  pausePlatformSubscriptions,
  updatePlatformPolicy,
  type PlatformControlTargets,
  type PlatformPolicy,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { Icon } from './Icon'
import { ConfirmSheet } from './ui/AdaptiveSheet'
import { InfoPopover } from './ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedRow } from './ui/GroupedList'
import './PlatformControlPanel.css'

type Target = { type: 'channel' | 'workspace'; id: string; name: string; count: number }

export function PlatformControlPanel({ timezone }: { timezone: string }) {
  const [policy, setPolicy] = useState<PlatformPolicy | null>(null)
  const [draft, setDraft] = useState({ active: '', requests: '' })
  const [policyBusy, setPolicyBusy] = useState(true)
  const [policyError, setPolicyError] = useState('')
  const [policyNeedsRefresh, setPolicyNeedsRefresh] = useState(false)
  const [denied, setDenied] = useState(false)
  const [message, setMessage] = useState('')
  const [query, setQuery] = useState('')
  const [targets, setTargets] = useState<PlatformControlTargets | null>(null)
  const [searchBusy, setSearchBusy] = useState(false)
  const [targetError, setTargetError] = useState('')
  const [targetNeedsRefresh, setTargetNeedsRefresh] = useState(false)
  const [selected, setSelected] = useState<Target | null>(null)
  const [pausing, setPausing] = useState(false)
  const [acknowledged, setAcknowledged] = useState(false)
  const alive = useRef(true)
  const draftEdited = useRef(false)
  const policyLock = useRef(false)
  const targetLock = useRef(false)
  const searchButton = useRef<HTMLButtonElement>(null)
  const focusSearchAfterPause = useRef(false)

  const handleSheetOpenChange = useCallback((nextOpen: boolean) => {
    if (!nextOpen && !targetLock.current) {
      setSelected(null)
      setAcknowledged(false)
    }
  }, [])

  useEffect(() => {
    if (!selected && !pausing && focusSearchAfterPause.current) {
      focusSearchAfterPause.current = false
      searchButton.current?.focus()
    }
  }, [selected, pausing])

  const refreshPolicy = useCallback(async () => {
    if (policyLock.current) return
    policyLock.current = true
    setPolicyBusy(true)
    setPolicyError('')
    try {
      const current = await fetchPlatformPolicy()
      if (!alive.current) return
      setPolicy(current)
      setPolicyNeedsRefresh(false)
      setDenied(false)
      if (!draftEdited.current) {
        setDraft({
          active: String(current.active_subscription_limit),
          requests: String(current.x_daily_request_limit),
        })
      } else {
        setMessage('已读取当前策略，未保存的输入已保留。请核对当前值后保存。')
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
      setPolicyNeedsRefresh(true)
      setPolicyError(reason instanceof Error ? reason.message : '无法读取平台策略，请重试')
    } finally {
      policyLock.current = false
      if (alive.current) setPolicyBusy(false)
    }
  }, [])

  useEffect(() => {
    alive.current = true
    let active = true
    policyLock.current = true
    fetchPlatformPolicy()
      .then((current) => {
        if (!active) return
        setPolicy(current)
        setDraft({
          active: String(current.active_subscription_limit),
          requests: String(current.x_daily_request_limit),
        })
      })
      .catch((reason) => {
        if (!active) return
        if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
        setPolicyNeedsRefresh(true)
        setPolicyError(reason instanceof Error ? reason.message : '无法读取平台策略，请重试')
      })
      .finally(() => {
        if (active) {
          policyLock.current = false
          setPolicyBusy(false)
        }
      })
    return () => {
      active = false
      alive.current = false
    }
  }, [])

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!policy || policyLock.current || policyNeedsRefresh || denied) return
    policyLock.current = true
    setPolicyBusy(true)
    setPolicyError('')
    setMessage('')
    try {
      const current = await updatePlatformPolicy({
        expected_version: policy.version,
        active_subscription_limit: Number(draft.active),
        x_daily_request_limit: Number(draft.requests),
      })
      if (!alive.current) return
      setPolicy(current)
      draftEdited.current = false
      setMessage('平台策略已保存。')
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
      const refresh = !(reason instanceof ApiError) || reason.status >= 500 || reason.status === 409
      setPolicyNeedsRefresh(refresh)
      setPolicyError(
        refresh
          ? '策略可能已变化或保存结果未确定。请先刷新当前策略，再核对输入。'
          : reason instanceof Error
            ? reason.message
            : '保存失败，请重试',
      )
    } finally {
      policyLock.current = false
      if (alive.current) setPolicyBusy(false)
    }
  }

  async function search(event?: FormEvent) {
    event?.preventDefault()
    if (targetLock.current) return
    targetLock.current = true
    setSearchBusy(true)
    setTargetError('')
    setSelected(null)
    try {
      const current = await fetchPlatformControlTargets(query)
      if (alive.current) {
        setTargets(current)
        setTargetNeedsRefresh(false)
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
      setTargetNeedsRefresh(true)
      setTargetError(reason instanceof Error ? reason.message : '无法读取目标，请重试')
    } finally {
      targetLock.current = false
      if (alive.current) setSearchBusy(false)
    }
  }

  async function pause() {
    if (!selected || !acknowledged || targetLock.current || denied || targetNeedsRefresh) return
    targetLock.current = true
    setPausing(true)
    setTargetError('')
    setMessage('')
    try {
      const result = await pausePlatformSubscriptions(selected.type, selected.id)
      if (!alive.current) return
      setMessage(`已暂停 ${result.paused_count} 条规则。请重新查询目标以核对当前状态。`)
      setSelected(null)
      setAcknowledged(false)
      setTargetNeedsRefresh(true)
      focusSearchAfterPause.current = true
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) setDenied(true)
      setTargetNeedsRefresh(true)
      setTargetError(
        !(reason instanceof ApiError) || reason.status >= 500
          ? '暂停结果未确定，请关闭确认窗口并重新核对目标，勿重复提交。'
          : reason.message,
      )
    } finally {
      targetLock.current = false
      if (alive.current) setPausing(false)
    }
  }

  const hasUnsavedDraft = Boolean(
    policy &&
      (draft.active !== String(policy.active_subscription_limit) ||
        draft.requests !== String(policy.x_daily_request_limit)),
  )
  useUnsavedChanges(hasUnsavedDraft, Boolean(policy && policyBusy) || pausing)

  const valid = [draft.active, draft.requests].every(
    (value) =>
      /^[0-9]+$/.test(value) &&
      Number.isSafeInteger(Number(value)) &&
      Number(value) <= 2147483647,
  )

  const rows: Target[] = targets
    ? [
        ...targets.workspaces.map((item) => ({
          type: 'workspace' as const,
          id: item.id,
          name: item.name,
          count: item.active_subscriptions,
        })),
        ...targets.channels.map((item) => ({
          type: 'channel' as const,
          id: item.id,
          name: `${item.title} · ${item.workspace_name}`,
          count: item.active_subscriptions,
        })),
      ]
    : []

  return (
    <section className="platform-control" aria-labelledby="platform-control-title">
      <div className="section-heading platform-control-head">
        <div className="platform-control-title-row">
          <h2 id="platform-control-title">平台控制</h2>
          <InfoPopover label="策略说明" title="策略说明" align="start" className="platform-info-trigger">
            <p>限制启用规则数量与每日本地 X 请求次数（非官方费用或帖子额度）。</p>
            <p>0 表示不限制；降低上限不会自动停用已有规则。</p>
          </InfoPopover>
        </div>
        <button
          className="btn btn-secondary btn-sm platform-icon-btn"
          type="button"
          disabled={policyBusy || pausing}
          onClick={() => void refreshPolicy()}
          aria-label="刷新当前策略"
        >
          <Icon name="refresh" size={16} motion={policyBusy ? 'spin' : 'none'} />
          <span>刷新</span>
        </button>
      </div>

      {denied && (
        <p className="permission-note platform-alert-banner" role="alert">
          当前平台权限不可用，所有修改已停用。恢复权限后请刷新当前策略。
        </p>
      )}
      {policyError && (
        <p className="inline-error" role="alert">
          {policyError}
        </p>
      )}
      {policyBusy && !policy && (
        <p className="form-note" role="status">
          正在读取平台策略…
        </p>
      )}

      {policy && (
        <div className="platform-policy-group">
          <GroupedList className="platform-policy-card" inset="default">
            <GroupedBlock className="platform-policy-metrics-block">
              <dl className="platform-policy-summary">
                <div className="platform-policy-metric">
                  <dt>启用规则</dt>
                  <dd>
                    {policy.active_subscriptions} / {policy.active_subscription_limit || '不限'}
                  </dd>
                </div>
                <div className="platform-policy-metric">
                  <dt>X 请求 · {policy.x_requests.date} UTC</dt>
                  <dd>
                    {policy.x_requests.status === 'unavailable'
                      ? '计数暂不可用'
                      : `${policy.x_requests.attempts} / ${policy.x_daily_request_limit || '不限'}`}
                  </dd>
                </div>
              </dl>
            </GroupedBlock>

            <GroupedBlock className="platform-policy-form-block">
              <form className="platform-policy-form" onSubmit={(event) => void save(event)}>
                <label className="field">
                  <span>启用规则上限</span>
                  <input
                    name="activeLimit"
                    inputMode="numeric"
                    pattern="[0-9]+"
                    placeholder="0 表示不限"
                    value={draft.active}
                    disabled={policyBusy || denied}
                    onChange={(event) => {
                      draftEdited.current = true
                      setDraft((current) => ({ ...current, active: event.target.value }))
                    }}
                  />
                </label>
                <label className="field">
                  <span>每日 X 请求上限</span>
                  <input
                    name="requestLimit"
                    inputMode="numeric"
                    pattern="[0-9]+"
                    placeholder="0 表示不限"
                    value={draft.requests}
                    disabled={policyBusy || denied}
                    onChange={(event) => {
                      draftEdited.current = true
                      setDraft((current) => ({ ...current, requests: event.target.value }))
                    }}
                  />
                </label>
                <button
                  className="btn btn-primary btn-sm platform-policy-submit"
                  type="submit"
                  disabled={!valid || policyBusy || policyNeedsRefresh || denied}
                >
                  {policyBusy ? '正在处理…' : '保存平台策略'}
                </button>
              </form>
              {!valid && (
                <p className="inline-error platform-validation-error" role="alert">
                  请填写 0 至 2147483647 之间的整数。
                </p>
              )}
            </GroupedBlock>
          </GroupedList>

          {hasUnsavedDraft ? (
            <p className="platform-policy-footnote">
              当前保存值：规则上限 {policy.active_subscription_limit}，每日请求上限{' '}
              {policy.x_daily_request_limit}
              {policy.updated_at ? ` · 更新于 ${formatWorkspaceDate(policy.updated_at, timezone)}` : ''}
            </p>
          ) : (
            <p className="platform-policy-footnote">
              0 表示不限
              {policy.updated_at ? ` · 更新于 ${formatWorkspaceDate(policy.updated_at, timezone)}` : ''}
            </p>
          )}
        </div>
      )}

      {message && (
        <p className="platform-status-note" role="status">
          {message}
        </p>
      )}

      <div className="platform-pause">
        <div className="platform-pause-head">
          <h3>暂停目标规则</h3>
          <InfoPopover label="暂停规则说明" title="暂停规则说明" align="start" className="platform-info-trigger">
            <p>仅暂停目标当前启用的规则，不封禁工作空间。提交前可在确认弹窗内核对影响。</p>
          </InfoPopover>
        </div>

        <form className="platform-target-search" onSubmit={(event) => void search(event)}>
          <label className="field platform-search-field">
            <span>搜索频道或工作空间</span>
            <span className="platform-search-box">
              <Icon name="search" size={16} className="platform-search-icon" />
              <input
                name="controlQuery"
                type="search"
                enterKeyHint="search"
                placeholder="频道名、空间名或 ID"
                value={query}
                maxLength={120}
                onChange={(event) => setQuery(event.target.value)}
                disabled={searchBusy || pausing}
              />
            </span>
          </label>
          <button
            ref={searchButton}
            className="btn btn-secondary btn-sm platform-search-submit"
            type="submit"
            disabled={searchBusy || pausing}
            aria-label="查询并核对目标"
          >
            {searchBusy ? '查询中…' : '查询'}
          </button>
        </form>

        {targetError && !selected && (
          <p className="inline-error" role="alert">
            {targetError}
          </p>
        )}
        {targets?.truncated && <p className="permission-note">结果已截断，请缩小搜索范围。</p>}
        {targets && rows.length === 0 && (
          <p className="form-note">没有匹配的频道或工作空间。</p>
        )}

        {rows.length > 0 && (
          <GroupedList as="ul" className="platform-target-list" aria-label="可暂停目标">
            {rows.map((target) => (
              <GroupedRow
                key={`${target.type}:${target.id}`}
                className="platform-control-target"
                icon={target.type === 'channel' ? 'channel' : 'overview'}
                title={target.name}
                subtitle={
                  <>
                    <span className="platform-target-meta">
                      {target.type === 'channel' ? '频道' : '工作空间'} · {target.count} 条启用规则
                    </span>
                    <small className="platform-target-id">{target.id}</small>
                  </>
                }
                trailing={
                  <button
                    className="btn btn-soft btn-sm platform-icon-btn platform-target-pause"
                    type="button"
                    disabled={!target.count || denied || targetNeedsRefresh || searchBusy || pausing}
                    onClick={() => {
                      setAcknowledged(false)
                      setTargetError('')
                      setSelected(target)
                    }}
                    aria-label={`暂停${target.type === 'channel' ? '频道' : '工作空间'} ${target.name}`}
                  >
                    <Icon name="pause" size={14} />
                    <span>暂停</span>
                  </button>
                }
              />
            ))}
          </GroupedList>
        )}
      </div>

      <ConfirmSheet
        open={selected !== null}
        onOpenChange={handleSheetOpenChange}
        tone="danger"
        title={
          selected
            ? `暂停${selected.type === 'channel' ? '频道' : '工作空间'}规则？`
            : '暂停规则？'
        }
        description={
          selected
            ? `最近查询到 ${selected.count} 条启用规则，实际以提交时为准。仅暂停当前规则，不会封禁工作空间，也不会撤回消息或停止已开始的发送。`
            : undefined
        }
        cancelLabel="取消"
        confirmLabel={pausing ? '正在暂停…' : '确认暂停规则'}
        busy={pausing}
        confirmDisabled={!acknowledged || targetNeedsRefresh || denied}
        onConfirm={pause}
      >
        {selected && (
          <>
            <div className="platform-sheet-target">
              <strong>{selected.name}</strong>
              <span className="platform-sheet-target-meta">
                {selected.type === 'channel' ? '频道' : '工作空间'} · {selected.count} 条启用规则
              </span>
            </div>

            <label className="platform-pause-consent">
              <input
                name="pauseConfirmed"
                type="checkbox"
                checked={acknowledged}
                disabled={pausing || targetNeedsRefresh}
                onChange={(event) => setAcknowledged(event.target.checked)}
              />
              <span>我理解暂停可能使排队任务永久跳过，恢复规则不会自动补发。</span>
            </label>

            {targetError && (
              <p className="inline-error" role="alert">
                {targetError}
              </p>
            )}
          </>
        )}
      </ConfirmSheet>
    </section>
  )
}
