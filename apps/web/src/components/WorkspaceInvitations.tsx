import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, createInvitation, fetchInvitations, revokeInvitation, type WorkspaceInvitation } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { Icon } from './Icon'
import { ResourceLoading } from './ResourceState'
import { Disclosure } from './ui/Disclosure'
import './AccessManagement.css'

const labels = { pending: '等待使用', accepted: '已加入', revoked: '已撤销', expired: '已过期', invalid: '已失效' }
type Operation =
  | { kind: 'create'; requestId: string; role: 'viewer' | 'operator'; days: number; inFlight: boolean }
  | { kind: 'revoke'; requestId: string; invitationId: string; inFlight: boolean }
const operations = new Map<string, Operation>()
const storageKey = (workspaceId: string) => `relaydesk.invitation-request.${workspaceId}`

function remember(workspaceId: string, operation: Operation | null) {
  if (operation) operations.set(workspaceId, operation)
  else operations.delete(workspaceId)
  try {
    // Persist the request identity and non-secret parameters, never the invitation code.
    if (operation) window.sessionStorage.setItem(storageKey(workspaceId), JSON.stringify({ ...operation, inFlight: false }))
    else window.sessionStorage.removeItem(storageKey(workspaceId))
  } catch {
    // The in-memory request identity is still available in this tab.
  }
}

function remembered(workspaceId: string): Operation | undefined {
  const active = operations.get(workspaceId)
  if (active) return active
  try {
    const saved = window.sessionStorage.getItem(storageKey(workspaceId))
    if (!saved) return undefined
    const value = JSON.parse(saved) as Operation
    if (typeof value.requestId !== 'string' || !['create', 'revoke'].includes(value.kind)) return undefined
    if (value.kind === 'create' && (!['viewer', 'operator'].includes(value.role) || !Number.isInteger(value.days) || value.days < 1 || value.days > 7)) return undefined
    if (value.kind === 'revoke' && typeof value.invitationId !== 'string') return undefined
    operations.set(workspaceId, { ...value, inFlight: false })
    return operations.get(workspaceId)
  } catch {
    return undefined
  }
}

export function WorkspaceInvitations({
  workspaceId,
  timezone,
  onAccessLost,
  workspaceName = '当前工作空间',
  userId,
}: {
  workspaceId: string
  timezone: string
  onAccessLost: () => void
  workspaceName?: string
  userId: string
}) {
  const scopeKey = `${userId}:${workspaceId}`
  const [data, setData] = useState<WorkspaceInvitation[]>([])
  const [role, setRole] = useState<'viewer' | 'operator'>('viewer')
  const [days, setDays] = useState(7)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [denied, setDenied] = useState(false)
  const [error, setError] = useState('')
  const [unknown, setUnknown] = useState(Boolean(remembered(scopeKey)))
  const [recoverable, setRecoverable] = useState<WorkspaceInvitation | null>(null)
  const [generated, setGenerated] = useState<{ code: string; invitation: WorkspaceInvitation } | null>(null)
  const [copied, setCopied] = useState(false)
  const [revoking, setRevoking] = useState<string | null>(null)
  const locked = useRef(false)
  const alive = useRef(true)
  const forbidden = useRef(false)
  const generation = useRef(0)
  const lost = useRef(onAccessLost)
  const codeField = useRef<HTMLInputElement>(null)
  const copyTimer = useRef<number | null>(null)

  const clearCopyTimer = useCallback(() => {
    if (copyTimer.current !== null) {
      window.clearTimeout(copyTimer.current)
      copyTimer.current = null
    }
  }, [])

  useEffect(() => {
    lost.current = onAccessLost
  }, [onAccessLost])

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
      clearCopyTimer()
    }
  }, [clearCopyTimer])

  useEffect(() => {
    if (generated) codeField.current?.focus()
  }, [generated])

  const failAccess = useCallback(
    (reason: unknown) => {
      if (!(reason instanceof ApiError) || ![401, 403, 404].includes(reason.status)) return false
      forbidden.current = true
      generation.current++
      clearCopyTimer()
      setDenied(true)
      setData([])
      setGenerated(null)
      setCopied(false)
      setRecoverable(null)
      setRevoking(null)
      setLoading(false)
      setError('当前空间权限已变化，邀请资料已清空。')
      lost.current()
      return true
    },
    [clearCopyTimer],
  )

  const read = useCallback(async () => {
    if (locked.current || forbidden.current) return
    const ticket = ++generation.current
    setLoading(true)
    setError('')
    try {
      const items = await fetchInvitations(workspaceId)
      const operation = remembered(scopeKey)
      const exact = operation && !operation.inFlight ? await fetchInvitations(workspaceId, operation.requestId) : null
      if (!alive.current || forbidden.current || ticket !== generation.current) return
      setData(items)
      if (operation) {
        setUnknown(true)
        if (operation.inFlight) {
          setError('原操作仍在处理中，请稍后检查状态。')
          return
        }
        const match = exact?.find(item => item.client_request_id === operation.requestId)
        if (match) {
          if (!items.some(item => item.id === match.id)) setData([match, ...items])
          setRecoverable(match)
          if (match.status !== 'pending') {
            remember(scopeKey, null)
            setUnknown(false)
            setRecoverable(null)
            setError(`已核对：原邀请${labels[match.status]}，可以生成新邀请。`)
          } else {
            setError(
              operation.kind === 'create'
                ? '邀请已生成，但邀请码未完整收到。请撤销这条邀请后重新生成。'
                : '原邀请仍有效，可以重试撤销；不会创建新邀请。',
            )
          }
        } else {
          setRecoverable(null)
          setError('尚未找到原请求的邀请。可使用同一请求重试，不会重复创建。')
        }
      }
    } catch (reason) {
      if (alive.current && ticket === generation.current && !failAccess(reason)) {
        setError('无法读取邀请状态，请重新检查。')
      }
    } finally {
      if (alive.current && ticket === generation.current) setLoading(false)
    }
  }, [workspaceId, scopeKey, failAccess])

  useEffect(() => {
    let active = true
    queueMicrotask(() => {
      if (active) void read()
    })
    return () => {
      active = false
    }
  }, [read])

  async function create(event?: FormEvent, retry = false) {
    event?.preventDefault()
    const prior = remembered(scopeKey)
    if (locked.current || forbidden.current || prior?.inFlight || (prior && !retry) || (retry && prior?.kind !== 'create') || loading) return
    const operation: Operation =
      prior?.kind === 'create' ? prior : { kind: 'create', requestId: crypto.randomUUID(), role, days, inFlight: false }
    operation.inFlight = true
    remember(scopeKey, operation)
    locked.current = true
    generation.current++
    clearCopyTimer()
    setBusy(true)
    setError('')
    setCopied(false)
    let recover = false
    try {
      const result = await createInvitation(workspaceId, operation.role, operation.days, operation.requestId)
      if (!alive.current || forbidden.current) return
      setData(current => [result.invitation, ...current.filter(item => item.id !== result.invitation.id)].slice(0, 50))
      if (result.code) {
        setGenerated({ ...result, code: result.code })
        remember(scopeKey, null)
        setUnknown(false)
        setRecoverable(null)
      } else {
        setGenerated(null)
        setUnknown(true)
        setRecoverable(result.invitation)
        recover = true
      }
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) remember(scopeKey, null)
      if (!failAccess(reason)) {
        if (!(reason instanceof ApiError) || reason.status >= 500 || reason.status === 409) {
          setUnknown(true)
          setGenerated(null)
          recover = true
        } else {
          remember(scopeKey, null)
          setUnknown(false)
          setError(reason.message)
        }
      }
    } finally {
      operation.inFlight = false
      locked.current = false
      if (alive.current) {
        setBusy(false)
        if (recover && !forbidden.current) void read()
      }
    }
  }

  async function revoke(item: WorkspaceInvitation) {
    if (locked.current || forbidden.current || remembered(scopeKey)?.inFlight || loading) return
    const operation: Operation = { kind: 'revoke', requestId: item.client_request_id, invitationId: item.id, inFlight: true }
    remember(scopeKey, operation)
    locked.current = true
    generation.current++
    setBusy(true)
    setError('')
    let recover = false
    try {
      await revokeInvitation(workspaceId, item.id)
      if (!alive.current || forbidden.current) return
      setData(current => current.map(row => (row.id === item.id ? { ...row, status: 'revoked', revoked_at: new Date().toISOString() } : row)))
      if (generated?.invitation.id === item.id) {
        clearCopyTimer()
        setCopied(false)
        setGenerated(null)
      }
      remember(scopeKey, null)
      setUnknown(false)
      setRecoverable(null)
      setRevoking(null)
    } catch (reason) {
      if (!alive.current) return
      if (!failAccess(reason)) {
        setUnknown(true)
        setGenerated(null)
        setRevoking(null)
        recover = true
      }
    } finally {
      operation.inFlight = false
      locked.current = false
      if (alive.current) {
        setBusy(false)
        if (recover && !forbidden.current) void read()
      }
    }
  }

  async function copy() {
    if (!generated || forbidden.current) return
    try {
      await navigator.clipboard.writeText(generated.code)
      if (!alive.current || forbidden.current) return
      clearCopyTimer()
      setCopied(true)
      copyTimer.current = window.setTimeout(() => {
        copyTimer.current = null
        if (alive.current) setCopied(false)
      }, 2000)
    } catch {
      codeField.current?.focus()
      codeField.current?.select()
      setError('无法自动复制，请复制已选中的邀请码。')
    }
  }

  const pendingOperation = remembered(scopeKey)

  return (
    <section className="workspace-invitations glass-panel" aria-label="工作空间邀请">
      <form className="invitation-create" onSubmit={event => void create(event)}>
        <label className="field">
          <span>成员权限</span>
          <select value={role} onChange={event => setRole(event.target.value as 'viewer' | 'operator')} disabled={busy || unknown || denied}>
            <option value="viewer">只读成员</option>
            <option value="operator">操作员</option>
          </select>
        </label>
        <label className="field">
          <span>有效期</span>
          <select value={days} onChange={event => setDays(Number(event.target.value))} disabled={busy || unknown || denied}>
            <option value={1}>1 天</option>
            <option value={3}>3 天</option>
            <option value={7}>7 天</option>
          </select>
        </label>
        <button className="btn btn-primary" type="submit" disabled={busy || unknown || loading || denied || Boolean(pendingOperation)}>
          <Icon name={busy ? 'loading' : 'add'} size={16} motion={busy ? 'spin' : 'none'} />
          <span>{busy ? '正在处理…' : '生成邀请码'}</span>
        </button>
      </form>

      {generated && !denied && (
        <div className="invitation-result" role="status">
          <div className="invitation-result-head">
            <Icon name="check" size={16} color="success" motion="confirm" />
            <strong>
              「{workspaceName}」邀请码 · {generated.invitation.role === 'viewer' ? '只读成员' : '操作员'}
            </strong>
          </div>
          <p className="form-note">仅显示一次，{formatWorkspaceDate(generated.invitation.expires_at, timezone)} 到期。</p>
          <div className="invitation-code">
            <label className="sr-only" htmlFor="generated-code">
              生成的邀请码
            </label>
            <input
              ref={codeField}
              id="generated-code"
              readOnly
              value={generated.code}
              autoComplete="off"
              spellCheck={false}
              onClick={event => event.currentTarget.select()}
            />
            <button
              className="btn btn-primary invitation-copy-btn"
              type="button"
              aria-label={copied ? '已复制邀请码' : '复制邀请码'}
              onClick={() => void copy()}
            >
              <Icon name={copied ? 'check' : 'copy'} size={16} motion={copied ? 'confirm' : 'none'} />
              <span>{copied ? '已复制' : '复制'}</span>
            </button>
          </div>
        </div>
      )}

      {loading && <ResourceLoading label="正在读取邀请…" />}
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}

      {!denied && (unknown || error) && (
        <div className="form-actions access-recovery-actions">
          <button className="btn btn-secondary" type="button" disabled={busy || loading} onClick={() => void read()}>
            <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
            <span>重新读取邀请状态</span>
          </button>
          {unknown && !recoverable && pendingOperation?.kind === 'create' && (
            <button
              className="btn btn-secondary"
              type="button"
              disabled={busy || loading || pendingOperation.inFlight}
              onClick={() => void create(undefined, true)}
            >
              <Icon name="retry" size={16} />
              <span>重试生成同一邀请</span>
            </button>
          )}
          {unknown && recoverable?.status === 'pending' && (
            <button
              className="btn btn-secondary"
              type="button"
              disabled={busy || loading || pendingOperation?.inFlight}
              onClick={() => void revoke(recoverable)}
            >
              <span>{pendingOperation?.kind === 'revoke' ? '重试撤销原邀请' : '撤销未收到的邀请码'}</span>
            </button>
          )}
        </div>
      )}

      {!denied && data.length > 0 && (
        <Disclosure
          className="access-disclosure"
          summaryClassName="access-disclosure-summary"
          contentClassName="access-disclosure-body"
          summary={`近期邀请 · ${data.length}`}
        >
          <ul className="invitation-history">
            {data.map(item => (
              <li key={item.id}>
                <div>
                  <strong>{item.role === 'viewer' ? '只读成员' : '操作员'}</strong>
                  <small>
                    {labels[item.status]} · {formatWorkspaceDate(item.expires_at, timezone)} 到期
                  </small>
                </div>
                {item.status === 'pending' && (
                  <div>
                    {revoking === item.id ? (
                      <div className="access-revoke-confirm">
                        <span className="form-note">撤销后无法使用</span>
                        <div className="access-revoke-confirm-actions">
                          <button
                            className="btn btn-danger danger"
                            type="button"
                            autoFocus
                            disabled={busy || unknown || loading}
                            onClick={() => void revoke(item)}
                          >
                            确认撤销
                          </button>
                          <button className="btn btn-secondary" type="button" disabled={busy} onClick={() => setRevoking(null)}>
                            取消
                          </button>
                        </div>
                      </div>
                    ) : (
                      <button
                        className="btn access-revoke-trigger"
                        type="button"
                        disabled={busy || unknown || loading}
                        onClick={() => setRevoking(item.id)}
                      >
                        撤销邀请
                      </button>
                    )}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </Disclosure>
      )}
    </section>
  )
}
