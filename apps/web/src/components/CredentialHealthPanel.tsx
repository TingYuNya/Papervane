import { useCallback, useState } from 'react'
import { fetchCredentialHealth, type CredentialHealthItem } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useResource } from '../lib/useResource'
import { Icon, type IconName } from './Icon'
import { ResourceError, ResourceLoading } from './ResourceState'
import { StatusBadge, type StatusTone } from './StatusBadge'
import { InfoPopover } from './ui/Disclosure'
import {
  GroupedList,
  GroupedRow,
  GroupedSection,
  type GroupedRowIconTone,
} from './ui/GroupedList'
import './CredentialHealthPanel.css'

const RESULT_LABELS: Record<NonNullable<CredentialHealthItem['last_result']>, string> = {
  success: '最近请求通过',
  authentication_rejected: '认证被拒绝',
  access_denied: '访问被拒绝',
  rate_limited: '请求受到限流',
  unavailable: '未取得可用响应',
}

const STATUS_LABELS: Record<CredentialHealthItem['status'], string> = {
  not_configured: '未配置访问凭证',
  authentication_rejected: '认证拒绝尚未解除',
  unknown: '访问状态未知',
  healthy: '存在成功请求记录',
}

const OBSERVATION_LABELS: Record<CredentialHealthItem['observation_status'], string> = {
  never: '尚未观测',
  stale: '旧观测',
  fresh: '近期观测',
}

const PROVIDER_META: Record<CredentialHealthItem['provider'], { label: string; icon: IconName }> = {
  x: { label: 'X API', icon: 'health' },
  telegram: { label: 'Telegram Bot', icon: 'bot' },
}

type DiagnosticNote = {
  key: string
  tone: 'neutral' | 'warning' | 'danger'
  text: string
}

function resolveStatusTone(item: CredentialHealthItem): StatusTone {
  if (item.status === 'authentication_rejected') return 'danger'
  if (item.observation_status === 'stale') return 'warning'
  return 'neutral'
}

function resolveIconTone(item: CredentialHealthItem): GroupedRowIconTone {
  if (item.status === 'authentication_rejected') return 'danger'
  if (item.observation_status === 'stale') return 'warning'
  return 'neutral'
}

function hasTelegramAnomaly(item: CredentialHealthItem): boolean {
  return (
    item.provider === 'telegram' &&
    (item.status === 'authentication_rejected' ||
      (item.last_result !== null && item.last_result !== 'success'))
  )
}

function getActiveNotes(item: CredentialHealthItem): DiagnosticNote[] {
  const notes: DiagnosticNote[] = []
  if (item.scope === 'workspace_credentials') {
    notes.push({
      key: 'workspace_credentials',
      tone: 'neutral',
      text: '工作空间凭证已配置；此面板不汇总各工作空间访问结果，不能据此判断凭证健康。',
    })
  }
  if (item.status === 'authentication_rejected') {
    notes.push({
      key: 'authentication_rejected',
      tone: 'danger',
      text: '曾收到 HTTP 401 认证拒绝，尚无更新的成功请求解除记录。请维护人员检查凭证及应用配置；这不单独证明凭证已过期。',
    })
  }
  if (item.last_result === 'access_denied') {
    notes.push({
      key: 'access_denied',
      tone: 'warning',
      text: 'HTTP 403 表示该次访问被拒绝，也可能与接口权限或资源限制有关，不能据此判定凭证失效。',
    })
  }
  if (item.observation_status === 'stale') {
    notes.push({
      key: 'stale',
      tone: 'warning',
      text: '以下为旧记录，不能作为当前可用性证明。',
    })
  }
  if (hasTelegramAnomaly(item)) {
    notes.push({
      key: 'telegram_alert',
      tone: 'danger',
      text: 'Bot 访问异常时，本页面仍可显示记录，但该 Bot 的告警私信可能无法送达；请另行核对通知记录与实际收件情况。',
    })
  }
  return notes
}

function getDetailNotes(item: CredentialHealthItem): string[] {
  const notes: string[] = []
  if (item.status === 'not_configured') {
    notes.push('请由部署维护人员配置凭证；未配置不能视为服务正常。')
  }
  if (item.status === 'unknown' && item.scope !== 'workspace_credentials') {
    notes.push('尚无足够记录确认当前凭证可用。配置更新后，需要后续正常业务请求产生新观测。')
  }
  if (item.provider === 'telegram' && !hasTelegramAnomaly(item)) {
    notes.push(
      'Bot 访问异常时，本页面仍可显示记录，但该 Bot 的告警私信可能无法送达；请另行核对通知记录与实际收件情况。',
    )
  }
  return notes
}

export function CredentialHealthPanel({ timezone }: { timezone: string }) {
  const load = useCallback(() => fetchCredentialHealth(), [])
  const { data, loading, error, reload } = useResource(load)
  const [expanded, setExpanded] = useState<Record<CredentialHealthItem['provider'], boolean>>({
    x: false,
    telegram: false,
  })

  const staleMinutes = data ? data.stale_after_seconds / 60 : null

  function toggleProvider(provider: CredentialHealthItem['provider']) {
    setExpanded((current) => ({ ...current, [provider]: !current[provider] }))
  }

  const headerAction = (
    <div className="credential-health-actions">
      <InfoPopover label="观测说明" title="观测说明">
        <p>仅读取正常业务请求留下的记录，不主动验证凭证，也不是实时认证检查。</p>
        <p>最近请求通过不代表所有接口、频道权限或投递均正常。</p>
        {staleMinutes !== null && (
          <p>超过 {staleMinutes} 分钟的观测标为旧记录；没有新请求时，无法判断当前访问是否可用。</p>
        )}
        <p>Telegram Bot 访问异常时，本页仍可显示记录，但告警私信可能无法送达，请另行核对通知记录。</p>
      </InfoPopover>
      <button
        className="credential-health-refresh"
        type="button"
        disabled={loading}
        onClick={reload}
      >
        <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
        <span>刷新访问记录</span>
      </button>
    </div>
  )

  const footer =
    !loading && !error && data && staleMinutes !== null ? (
      <p>仅读取正常业务请求记录，不主动验证凭证；超过 {staleMinutes} 分钟标为旧观测。</p>
    ) : undefined

  return (
    <GroupedSection
      className="credential-health-panel"
      title="服务访问状态"
      titleId="credential-health-title"
      action={headerAction}
      footer={footer}
    >
      {loading && <ResourceLoading label="正在读取服务访问记录…" lines={2} />}
      {!loading && error && <ResourceError message={error} retry={reload} />}
      {!loading && !error && data && (
        <GroupedList inset="icon" className="credential-health-list">
          {data.items.map((item) => {
            const meta = PROVIDER_META[item.provider]
            const statusTone = resolveStatusTone(item)
            const iconTone = resolveIconTone(item)
            const activeNotes = getActiveNotes(item)
            const detailNotes = getDetailNotes(item)
            const isOpen = expanded[item.provider]
            const titleId = `credential-${item.provider}-title`
            const detailId = `credential-${item.provider}-detail`
            const hasTrailingBody = activeNotes.length > 0 || isOpen

            return (
              <section
                key={item.provider}
                className="credential-health-item"
                aria-labelledby={titleId}
                data-has-icon="true"
                data-tail-open={hasTrailingBody ? 'true' : 'false'}
              >
                <GroupedRow
                  as="button"
                  type="button"
                  icon={meta.icon}
                  iconTone={iconTone}
                  className="credential-health-row"
                  aria-expanded={isOpen}
                  aria-controls={detailId}
                  onClick={() => toggleProvider(item.provider)}
                  trailing={
                    <span
                      className="credential-health-chevron"
                      data-open={isOpen ? 'true' : undefined}
                      aria-hidden="true"
                    >
                      <Icon name="next" size={14} />
                    </span>
                  }
                >
                  <span className="credential-health-headline">
                    <span id={titleId} className="credential-health-name">
                      {meta.label}
                    </span>
                    <StatusBadge variant="dot" tone={statusTone}>
                      {STATUS_LABELS[item.status]}
                    </StatusBadge>
                  </span>
                  <span className="credential-health-meta">
                    <span
                      className={
                        item.observation_status === 'stale'
                          ? 'credential-obs-label is-stale'
                          : 'credential-obs-label'
                      }
                    >
                      {OBSERVATION_LABELS[item.observation_status]}
                    </span>
                    {item.observed_at && (
                      <>
                        <span className="credential-meta-sep" aria-hidden="true">
                          ·
                        </span>
                        <time className="credential-obs-time" dateTime={item.observed_at}>
                          {formatWorkspaceDate(item.observed_at, timezone)}
                        </time>
                      </>
                    )}
                  </span>
                  {item.last_result && (
                    <span className="credential-last-result">
                      最近结果：{RESULT_LABELS[item.last_result]}
                      {item.http_status !== null && ` · HTTP ${item.http_status}`}
                    </span>
                  )}
                </GroupedRow>

                {activeNotes.length > 0 && (
                  <div className="credential-health-notes">
                    {activeNotes.map((note) => (
                      <p
                        key={note.key}
                        className="credential-health-note"
                        data-tone={note.tone}
                      >
                        {note.text}
                      </p>
                    ))}
                  </div>
                )}

                <div
                  id={detailId}
                  className="credential-health-detail-wrap"
                  data-open={isOpen ? 'true' : 'false'}
                  aria-hidden={!isOpen}
                >
                  <div className="credential-health-detail-inner">
                    <div className="credential-health-detail">
                      <dl className="credential-health-times">
                        <div>
                          <dt>最近观测</dt>
                          <dd>{formatWorkspaceDate(item.observed_at, timezone)}</dd>
                        </div>
                        <div>
                          <dt>最近成功请求</dt>
                          <dd>{formatWorkspaceDate(item.last_success_at, timezone)}</dd>
                        </div>
                        <div>
                          <dt>认证拒绝时间</dt>
                          <dd>{formatWorkspaceDate(item.rejected_at, timezone)}</dd>
                        </div>
                      </dl>
                      {detailNotes.map((note, index) => (
                        <p key={index} className="credential-detail-note">
                          {note}
                        </p>
                      ))}
                    </div>
                  </div>
                </div>
              </section>
            )
          })}
        </GroupedList>
      )}
    </GroupedSection>
  )
}
