import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { ApiError, deleteMyData, fetchCurrentSession, prepareDataDeletion, type DataDeletionPreview } from '../lib/api'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { Icon } from './Icon'
import { AdaptiveSheet } from './ui/AdaptiveSheet'
import './DataDeletionPanel.css'

const CONFIRMATION_PHRASE = '删除我的数据'
const SKELETON_ROWS = [0, 1, 2, 3, 4] as const

export function DataDeletionPanel({ onDeleted }: { onDeleted: () => void }) {
  const [open, setOpen] = useState(false)
  const [preview, setPreview] = useState<DataDeletionPreview | null>(null)
  const [confirmation, setConfirmation] = useState('')
  const [busy, setBusy] = useState(false)
  const [erasing, setErasing] = useState(false)
  const [error, setError] = useState('')
  const [resultUnknown, setResultUnknown] = useState(false)
  const [expired, setExpired] = useState(false)
  const [acknowledged, setAcknowledged] = useState(false)

  useUnsavedChanges(false, erasing)

  const titleId = useId()
  const descId = useId()
  const formId = useId()
  const alive = useRef(true)
  const locked = useRef(false)
  const deleting = useRef(false)
  const requestVersion = useRef(0)
  const trigger = useRef<HTMLButtonElement>(null)

  const close = useCallback(() => {
    if (deleting.current) return
    requestVersion.current += 1
    locked.current = false
    setBusy(false)
    setOpen(false)
  }, [])

  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) {
        close()
      }
    },
    [close],
  )

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    if (!preview) return
    const delay = Math.max(0, Date.parse(preview.expires_at) - Date.now())
    const timer = window.setTimeout(() => setExpired(true), delay)
    return () => window.clearTimeout(timer)
  }, [preview])

  async function prepare() {
    if (locked.current) return
    locked.current = true
    const version = ++requestVersion.current
    setOpen(true)
    setBusy(true)
    setError('')
    setPreview(null)
    setConfirmation('')
    setResultUnknown(false)
    setExpired(false)
    setAcknowledged(false)
    try {
      const result = await prepareDataDeletion()
      if (alive.current && version === requestVersion.current) setPreview(result)
    } catch (reason) {
      if (alive.current && version === requestVersion.current) {
        setError(reason instanceof Error ? reason.message : '无法读取删除范围，请重试')
      }
    } finally {
      if (version === requestVersion.current) {
        locked.current = false
        if (alive.current) setBusy(false)
      }
    }
  }

  async function remove(event: FormEvent) {
    event.preventDefault()
    if (
      locked.current ||
      !preview ||
      preview.blockers.length > 0 ||
      confirmation !== CONFIRMATION_PHRASE ||
      expired ||
      resultUnknown ||
      (preview.warnings.length > 0 && !acknowledged)
    ) {
      return
    }
    locked.current = true
    deleting.current = true
    setErasing(true)
    setBusy(true)
    setError('')
    try {
      await deleteMyData(preview.token, confirmation, acknowledged)
      onDeleted()
    } catch (reason) {
      if (alive.current) {
        const unknown = !(reason instanceof ApiError) || reason.status >= 500
        setResultUnknown(unknown)
        setError(unknown ? '暂时无法确认删除结果。请先检查账户状态，勿重复提交。' : reason.message)
        if (!unknown) {
          setPreview(null)
          setConfirmation('')
        }
      }
    } finally {
      locked.current = false
      deleting.current = false
      if (alive.current) {
        setBusy(false)
        setErasing(false)
      }
    }
  }

  async function checkAccount() {
    if (locked.current) return
    locked.current = true
    const version = ++requestVersion.current
    setBusy(true)
    try {
      await fetchCurrentSession()
      if (alive.current && version === requestVersion.current) {
        setResultUnknown(false)
        setPreview(null)
        setConfirmation('')
        setError('账户仍可访问。请重新核对删除范围后再试。')
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        onDeleted()
      } else if (alive.current && version === requestVersion.current) {
        setError('暂时无法连接服务器，仍无法确认结果。请稍后检查账户状态。')
      }
    } finally {
      if (version === requestVersion.current) {
        locked.current = false
        if (alive.current) setBusy(false)
      }
    }
  }

  const canConfirm = Boolean(preview && preview.blockers.length === 0 && !expired && !resultUnknown)
  const submitDisabled =
    busy ||
    confirmation !== CONFIRMATION_PHRASE ||
    Boolean(preview && preview.warnings.length > 0 && !acknowledged)

  const footer = (
    <div className="privacy-sheet-actions">
      <button
        className="btn btn-secondary privacy-action-btn"
        type="button"
        data-autofocus
        disabled={erasing}
        onClick={close}
      >
        取消
      </button>
      {resultUnknown ? (
        <button
          className="btn btn-secondary privacy-action-btn"
          type="button"
          disabled={busy}
          aria-busy={busy || undefined}
          onClick={() => void checkAccount()}
        >
          {busy ? (
            <>
              <Icon name="loading" size={16} motion="spin" />
              <span>正在检查…</span>
            </>
          ) : (
            '检查账户状态'
          )}
        </button>
      ) : !canConfirm ? (
        <button
          className="btn btn-secondary privacy-action-btn"
          type="button"
          disabled={busy}
          onClick={() => void prepare()}
        >
          重新核对范围
        </button>
      ) : (
        <button
          className="btn btn-danger btn-danger-solid danger privacy-action-btn privacy-confirm-submit"
          type="submit"
          form={formId}
          disabled={submitDisabled}
          aria-busy={erasing || undefined}
        >
          {busy ? (
            <>
              <Icon name="loading" size={16} motion="spin" />
              <span>正在删除…</span>
            </>
          ) : (
            '永久删除我的数据'
          )}
        </button>
      )}
    </div>
  )

  return (
    <section className="privacy-settings" data-has-icon="true" aria-labelledby={titleId}>
      <button
        ref={trigger}
        type="button"
        className="privacy-trigger-row"
        aria-label="删除我的数据…"
        aria-describedby={descId}
        aria-haspopup="dialog"
        onClick={() => void prepare()}
      >
        <span className="privacy-row-icon" aria-hidden="true">
          <Icon name="delete" size={20} />
        </span>
        <span className="privacy-row-main">
          <span id={titleId} className="privacy-row-title">删除我的数据</span>
          <span id={descId} className="privacy-row-subtitle">永久删除账户与独占空间数据</span>
        </span>
        <span className="privacy-row-chevron" aria-hidden="true">
          <Icon name="next" size={14} />
        </span>
      </button>

      <AdaptiveSheet
        open={open}
        onOpenChange={handleOpenChange}
        title="删除我的数据"
        description="操作无法撤销，适用于当前整个账户。"
        size="md"
        busy={erasing}
        finalFocus={trigger}
        className="privacy-sheet"
        bodyClassName="privacy-sheet-body"
        footer={footer}
      >
        <p className="privacy-boundary">
          删除账户不会撤回已发到 Telegram 的消息，也不会立即清除既有备份。之后重新登录或在 Bot 私聊点「开始」会创建新账户。
        </p>

        {busy && !preview && (
          <div className="privacy-loading" role="status">
            <div className="privacy-loading-label">
              <Icon name="loading" size={16} motion="spin" />
              <span>正在核对删除范围…</span>
            </div>
            <div className="privacy-skeleton-card" aria-hidden="true">
              {SKELETON_ROWS.map((row) => (
                <div key={row} className="privacy-skeleton-row">
                  <span className="privacy-skeleton-bar privacy-skeleton-bar--label" />
                  <span className="privacy-skeleton-bar privacy-skeleton-bar--value" />
                </div>
              ))}
            </div>
          </div>
        )}

        {error && (
          <p role="alert" className="inline-error privacy-alert">
            {error}
          </p>
        )}

        {preview && (
          <div className="privacy-preview">
            <dl className="privacy-counts">
              <div>
                <dt>删除独占工作空间</dt>
                <dd>{preview.summary.owned_workspaces} 个</dd>
              </div>
              <div>
                <dt>退出共享工作空间</dt>
                <dd>{preview.summary.shared_workspaces} 个</dd>
              </div>
              <div>
                <dt>删除频道与规则</dt>
                <dd>{preview.summary.channels} 个频道 / {preview.summary.subscriptions} 条规则</dd>
              </div>
              <div>
                <dt>删除投递与测试记录</dt>
                <dd>{preview.summary.deliveries} / {preview.summary.test_deliveries} 条</dd>
              </div>
              <div>
                <dt>结束登录会话</dt>
                <dd>{preview.summary.sessions} 个</dd>
              </div>
            </dl>

            <p className="privacy-scope-note">
              共享空间中的频道、规则与投递历史保留，本人的创建者关联将移除。账户资料、成员身份及个人通知记录会删除。
            </p>

            {preview.blockers.length > 0 && (
              <div className="privacy-callout privacy-callout--danger" role="status">
                <div className="privacy-callout-header">
                  <Icon name="warning" size={18} />
                  <strong>请先处理以下事项</strong>
                </div>
                <ul>
                  {preview.blockers.map((blocker) => (
                    <li key={blocker.code}>{blocker.message}</li>
                  ))}
                </ul>
              </div>
            )}

            {preview.warnings.length > 0 && (
              <div className="privacy-callout privacy-callout--warn">
                <div className="privacy-callout-header">
                  <Icon name="info" size={18} />
                  <strong>存在结果未确定的发送记录</strong>
                </div>
                <ul>
                  {preview.warnings.map((warning) => (
                    <li key={warning.code}>{warning.message}</li>
                  ))}
                </ul>
              </div>
            )}

            {expired && (
              <p role="status" className="privacy-expired-note">
                确认已过期，请重新核对删除范围。
              </p>
            )}
          </div>
        )}

        {canConfirm && preview && (
          <form
            id={formId}
            onSubmit={(event) => void remove(event)}
            className="privacy-confirm-form"
            data-base-ui-swipe-ignore=""
          >
            {preview.warnings.length > 0 && (
              <label className="privacy-consent">
                <input
                  type="checkbox"
                  name="acknowledgeUncertain"
                  checked={acknowledged}
                  disabled={busy}
                  onChange={(event) => setAcknowledged(event.target.checked)}
                />
                <span>我理解删除后将丢弃这些核查记录，不会撤回或重新发送消息。</span>
              </label>
            )}
            <label className="field privacy-confirm-field">
              <span>输入“删除我的数据”以确认</span>
              <input
                name="deletionConfirmation"
                className="privacy-confirm-input"
                value={confirmation}
                onChange={(event) => setConfirmation(event.target.value)}
                placeholder={CONFIRMATION_PHRASE}
                autoComplete="off"
                autoCorrect="off"
                spellCheck={false}
                enterKeyHint="done"
                disabled={busy}
              />
            </label>
          </form>
        )}
      </AdaptiveSheet>
    </section>
  )
}
