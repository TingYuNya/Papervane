import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import {
  ApiError,
  fetchWorkspaceXCredential,
  removeWorkspaceXCredential,
  saveWorkspaceXCredential,
  type WorkspaceRole,
  type WorkspaceXCredentialMode,
} from '../lib/api'
import { useResource } from '../lib/useResource'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { Icon } from './Icon'
import { ResourceError, ResourceLoading } from './ResourceState'
import { StatusBadge } from './StatusBadge'
import { ConfirmSheet } from './ui/AdaptiveSheet'
import { Disclosure } from './ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedSection } from './ui/GroupedList'
import { XDeveloperGuide } from './XDeveloperGuide'
import './WorkspaceXCredentialPanel.css'

const modeSummaryLabels: Record<WorkspaceXCredentialMode, string> = {
  no_api_public: '当前采集模式：免推特 API 公开采集（FxTwitter）',
  no_api_rss: '当前采集模式：免推特 API RSS 采集',
  hybrid: '当前采集模式：混合采集（优先官方 X API，未配置自动使用免 API 采集）',
  official_api: '当前采集模式：官方 X API 采集',
}

type Props = { workspaceId: string; role: WorkspaceRole; notify: (message: string) => void }

export function WorkspaceXCredentialPanel(props: Props) {
  return <CredentialForm key={`${props.workspaceId}:${props.role}`} {...props} />
}

function CredentialForm({ workspaceId, role, notify }: Props) {
  const load = useCallback(() => fetchWorkspaceXCredential(workspaceId), [workspaceId])
  const { data, setData, loading, error: loadError, reload } = useResource(load)
  const [token, setToken] = useState('')
  const [showToken, setShowToken] = useState(false)
  const [busy, setBusy] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [open, setOpen] = useState(false)
  const locked = useRef(false)
  const alive = useRef(true)
  const wasOpen = useRef(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const idPrefix = useId()
  const tokenInputId = `${idPrefix}-token`
  const noteId = `${idPrefix}-note`
  const canManage = role === 'owner' || role === 'admin'

  useUnsavedChanges(Boolean(token), busy || unknown)

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    if (wasOpen.current && !open && trigger.current?.isConnected) {
      trigger.current.focus()
    }
    wasOpen.current = open
  }, [open])

  const handleRemoveSheetChange = useCallback((nextOpen: boolean) => {
    if (!nextOpen && locked.current) return
    setOpen(nextOpen)
  }, [])

  async function mutate(action: 'save' | 'remove') {
    if (locked.current || unknown || !canManage || !data || (action === 'save' && !token.trim())) return
    if (action === 'save' && /[^!-~]/.test(token.trim())) {
      setError('请只粘贴令牌本身，去掉 Bearer 前缀、空格和换行。')
      return
    }
    locked.current = true
    setBusy(true)
    setError('')
    setMessage('')
    try {
      const result =
        action === 'save'
          ? await saveWorkspaceXCredential(workspaceId, token.trim())
          : await removeWorkspaceXCredential(workspaceId)
      if (!alive.current) return
      setData(result)
      setToken('')
      setShowToken(false)
      setOpen(false)
      notify(action === 'save' ? '工作空间 X 凭证已保存。' : '工作空间 X 凭证已移除。')
    } catch (reason) {
      if (!alive.current) return
      const uncertain = !(reason instanceof ApiError) || reason.status >= 500
      if (uncertain) {
        setUnknown(true)
        setToken('')
        setShowToken(false)
        setOpen(false)
        setError('暂时无法确认操作结果。请先检查凭证状态，勿重复提交。')
      } else {
        setError(
          reason.status === 403
            ? '当前没有修改凭证的权限。'
            : reason.status === 409
              ? '凭证与其他工作空间冲突，请核对后再试。'
              : '凭证操作未完成，请核对输入及连接配置后再试。',
        )
      }
    } finally {
      locked.current = false
      if (alive.current) setBusy(false)
    }
  }

  async function checkStatus() {
    if (locked.current) return
    locked.current = true
    setBusy(true)
    setError('')
    try {
      const result = await fetchWorkspaceXCredential(workspaceId)
      if (!alive.current) return
      setData(result)
      setUnknown(false)
      setMessage(
        result.configured
          ? '已核对：当前已配置凭证。状态查询不显示密钥；如需替换，请重新输入并保存。'
          : '已核对：当前未配置凭证。',
      )
    } catch {
      if (alive.current) setError('仍无法核对凭证状态，请稍后再次检查。')
    } finally {
      locked.current = false
      if (alive.current) setBusy(false)
    }
  }

  function save(event: FormEvent) {
    event.preventDefault()
    void mutate('save')
  }

  const isOptional = data?.required === false
  const hybrid = data?.mode === 'hybrid' || data?.provider === 'auto'
  const fixedPublic = data?.mode === 'no_api_public' || data?.mode === 'no_api_rss'
  const collapseOptional = isOptional && Boolean(data && !data.configured && !unknown)
  const modeSummary = (data?.mode && modeSummaryLabels[data.mode]) ?? '采集模式未确认，请联系管理员核对配置。'

  const tokenLabel = isOptional
    ? data?.configured
      ? '替换 Bearer Token（可选）'
      : 'Bearer Token（可选）'
    : data?.configured
      ? '替换 Bearer Token'
      : 'Bearer Token'

  const credentialForm =
    data && !unknown && canManage ? (
      <form onSubmit={save} className="credential-fields">
        <div className="field credential-token-field">
          <label className="credential-field-label" htmlFor={tokenInputId}>
            {tokenLabel}
          </label>
          <div className="credential-token-control">
            <input
              id={tokenInputId}
              className="credential-token-input"
              type={showToken ? 'text' : 'password'}
              name="workspaceBearerToken"
              maxLength={4096}
              value={token}
              onChange={(event) => setToken(event.target.value)}
              placeholder="粘贴完整的 Bearer Token"
              autoComplete="new-password"
              autoCorrect="off"
              spellCheck={false}
              autoCapitalize="none"
              enterKeyHint="done"
              disabled={busy}
              aria-describedby={noteId}
            />
            <button
              type="button"
              className="credential-reveal-btn"
              aria-pressed={showToken}
              aria-label={showToken ? '隐藏令牌' : '显示令牌'}
              disabled={busy}
              onClick={() => setShowToken((prev) => !prev)}
            >
              {showToken ? '隐藏' : '显示'}
            </button>
          </div>
        </div>
        <p id={noteId} className="credential-hint">
          {data.configured ? '留空不会修改现有凭证，密钥加密保存且不回显。' : '密钥加密保存，保存后不会回显。'}
          {!fixedPublic && '使用官方 X API 可能产生费用，请先核对用量和预算。'}
        </p>
        <div className="form-actions credential-form-actions">
          <button className="btn btn-primary credential-submit-btn" type="submit" disabled={busy || !token.trim()}>
            {busy ? (
              <>
                <Icon name="loading" size={16} motion="spin" />
                正在处理…
              </>
            ) : (
              '保存 X 凭证'
            )}
          </button>
          <button
            className="btn btn-ghost ghost"
            type="button"
            disabled={busy || !token}
            onClick={() => {
              setToken('')
              setShowToken(false)
              setError('')
            }}
          >
            清空输入
          </button>
          {data.configured && (
            <button
              className="btn btn-danger danger credential-remove-btn"
              type="button"
              ref={trigger}
              disabled={busy || Boolean(token)}
              onClick={() => {
                setError('')
                setOpen(true)
              }}
            >
              移除凭证…
            </button>
          )}
        </div>
      </form>
    ) : null

  const nextStepBlock =
    canManage && data?.configured && !unknown ? (
      <div className="credential-next-step">
        <p className="credential-hint">下一步添加 X 账号，系统会自动验证；保存凭证不代表已成功连接 X。</p>
        <Link className="btn btn-secondary credential-next-link" to="/sources">
          <span>添加 X 账号</span>
          <Icon name="forward" size={14} />
        </Link>
      </div>
    ) : null

  return (
    <GroupedSection
      id="x-credential"
      title="采集方式"
      titleId="workspace-credential-title"
      titleTabIndex={-1}
      className="settings-section workspace-credential"
    >
      <GroupedList>
        {loading && (
          <GroupedBlock>
            <ResourceLoading className="credential-state" label="正在读取凭证状态…" lines={2} />
          </GroupedBlock>
        )}
        {!loading && loadError && (
          <GroupedBlock>
            <ResourceError className="credential-state" message="无法读取凭证状态，请重试。" retry={reload} />
          </GroupedBlock>
        )}
        {!loading && !loadError && data && (
          <>
            {isOptional ? (
              <>
                <div className="credential-mode-summary" data-has-icon="true">
                  <span className="credential-row-icon" aria-hidden="true">
                    <Icon name="bolt" size={20} />
                  </span>
                  <div className="credential-mode-body">
                    <div className="credential-mode-head">
                      <span className="credential-row-title">{hybrid ? '混合采集' : fixedPublic ? '免推特 API 采集' : '可选凭证'}</span>
                      <StatusBadge tone="success" variant="dot">
                        已启用
                      </StatusBadge>
                    </div>
                    <p className="credential-mode-line">{modeSummary}</p>
                    <p className="credential-row-desc">
                      {hybrid
                        ? '保存有效凭证后会优先使用官方 X API，可能产生费用。未配置时使用公开来源。'
                        : fixedPublic
                          ? '无需填写凭证。当前固定使用公开来源，保存凭证不会切换到官方 X API。'
                          : '启用官方 X API 前请核对收费和采集设置。'}
                    </p>
                  </div>
                </div>

                {unknown ? (
                  <GroupedBlock className="credential-body credential-unknown-block">
                    {error && !open && (
                      <p className="inline-error" role="alert">
                        {error}
                      </p>
                    )}
                    <button
                      className="btn btn-secondary credential-check-btn"
                      type="button"
                      disabled={busy}
                      onClick={() => void checkStatus()}
                    >
                      {busy ? (
                        <>
                          <Icon name="loading" size={16} motion="spin" />
                          正在核对…
                        </>
                      ) : (
                        '检查凭证状态'
                      )}
                    </button>
                  </GroupedBlock>
                ) : collapseOptional ? (
                  <Disclosure
                    className="credential-optional-details"
                    contentClassName="credential-body credential-disclose-body"
                    icon="key"
                    summary="官方 X API 凭证"
                    value="尚未配置凭证"
                  >
                    {!canManage && <p className="permission-note">只有工作空间所有者和管理员可以修改凭证。</p>}
                    {error && !open && (
                      <p className="inline-error" role="alert">
                        {error}
                      </p>
                    )}
                    {message && (
                      <p className="credential-hint" role="status">
                        {message}
                      </p>
                    )}
                    {credentialForm}
                    <XDeveloperGuide audience={canManage ? 'manager' : 'member'} configured={data.configured} optional />
                  </Disclosure>
                ) : (
                  <>
                    <div className="credential-mode-summary credential-configured-row" data-has-icon="true">
                      <span className="credential-row-icon" aria-hidden="true">
                        <Icon name="key" size={20} />
                      </span>
                      <div className="credential-mode-body">
                        <div className="credential-mode-head">
                          <span className="credential-row-title">官方 X API 凭证</span>
                          <StatusBadge tone="success" variant="dot">
                            已配置凭证
                          </StatusBadge>
                        </div>
                        <p className="credential-row-desc">{hybrid ? '移除后将自动回退到免 API 采集。' : '凭证已保存，实际采集方式由服务配置决定。'}</p>
                      </div>
                    </div>
                    <GroupedBlock className="credential-body">
                      {!canManage && <p className="permission-note">只有工作空间所有者和管理员可以修改凭证。</p>}
                      {error && !open && (
                        <p className="inline-error" role="alert">
                          {error}
                        </p>
                      )}
                      {message && (
                        <p className="credential-hint" role="status">
                          {message}
                        </p>
                      )}
                      {credentialForm}
                      {nextStepBlock}
                      <XDeveloperGuide audience={canManage ? 'manager' : 'member'} configured={data.configured} optional />
                    </GroupedBlock>
                  </>
                )}
              </>
            ) : (
              <>
                <div className="credential-mode-summary credential-required-head" data-has-icon="true">
                  <span className="credential-row-icon" aria-hidden="true">
                    <Icon name="key" size={20} />
                  </span>
                  <div className="credential-mode-body">
                    <div className="credential-mode-head">
                      <span className="credential-row-title">官方 X API 凭证</span>
                      <StatusBadge tone={data.configured ? 'success' : 'neutral'} variant="dot">
                        {data.configured ? '已配置凭证' : '尚未配置凭证'}
                      </StatusBadge>
                    </div>
                    <p className="credential-row-desc">
                      {data.configured
                        ? '已配置当前空间自有凭证，可按需替换或移除。'
                        : '未配置时不能采集新内容。'}
                    </p>
                  </div>
                </div>
                <GroupedBlock className="credential-body credential-required-body">
                  {!canManage && <p className="permission-note">只有工作空间所有者和管理员可以修改凭证。</p>}
                  {error && !open && (
                    <p className="inline-error" role="alert">
                      {error}
                    </p>
                  )}
                  {message && (
                    <p className="credential-hint" role="status">
                      {message}
                    </p>
                  )}
                  {unknown ? (
                    <button
                      className="btn btn-secondary credential-check-btn"
                      type="button"
                      disabled={busy}
                      onClick={() => void checkStatus()}
                    >
                      {busy ? (
                        <>
                          <Icon name="loading" size={16} motion="spin" />
                          正在核对…
                        </>
                      ) : (
                        '检查凭证状态'
                      )}
                    </button>
                  ) : (
                    credentialForm
                  )}
                  {nextStepBlock}
                  <XDeveloperGuide audience={canManage ? 'manager' : 'member'} configured={data.configured} />
                </GroupedBlock>
              </>
            )}
          </>
        )}
      </GroupedList>

      <ConfirmSheet
        open={open}
        onOpenChange={handleRemoveSheetChange}
        title="移除工作空间 X 凭证？"
        description={
          hybrid
            ? '移除后将回退到免推特 API 采集模式，已有来源、规则与投递记录保留。'
            : fixedPublic
              ? '移除后仍使用公开来源，已有规则和记录保留。'
            : '移除后，此工作空间将无法使用该凭证采集新内容。已有来源、规则与投递记录会保留。'
        }
        confirmLabel={busy ? '正在移除…' : '确认移除凭证'}
        cancelLabel="取消"
        tone="danger"
        busy={busy}
        onConfirm={() => mutate('remove')}
      >
        {error && (
          <p className="inline-error" role="alert">
            {error}
          </p>
        )}
      </ConfirmSheet>
    </GroupedSection>
  )
}
