import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, createWorkspaceCode, fetchWorkspaceCodes, revokeWorkspaceCode, type WorkspaceCode } from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { Icon } from './Icon'
import { ResourceLoading } from './ResourceState'
import './AccessManagement.css'

const labels = { pending: '可使用', exhausted: '名额已用完', expired: '已到期', revoked: '已撤销', invalid: '已失效' }
type Operation =
  | { kind: 'create'; input: { label: string; max_uses: number; expires_in_days: number; client_request_id: string } }
  | { kind: 'revoke'; id: string; requestId: string }

function restore(key: string): Operation | null {
  try {
    const item = JSON.parse(sessionStorage.getItem(key) ?? 'null') as Operation | null
    if (
      item?.kind === 'create' &&
      typeof item.input?.client_request_id === 'string' &&
      typeof item.input.label === 'string' &&
      Number.isInteger(item.input.max_uses) &&
      Number.isInteger(item.input.expires_in_days)
    ) {
      return item
    }
    if (item?.kind === 'revoke' && typeof item.id === 'string' && typeof item.requestId === 'string') return item
  } catch {
    /* A malformed local draft cannot identify a prior request. */
  }
  return null
}

export function WorkspaceCodes({ actorId, timezone }: { actorId: string; timezone: string }) {
  return <WorkspaceCodesContent key={actorId} actorId={actorId} timezone={timezone} />
}

function WorkspaceCodesContent({ actorId, timezone }: { actorId: string; timezone: string }) {
  const storageKey = `relaydesk.workspace-code-request.${actorId}`
  const [items, setItems] = useState<WorkspaceCode[]>([])
  const [label, setLabel] = useState('')
  const [uses, setUses] = useState('5')
  const [days, setDays] = useState('7')
  const [operation, setOperation] = useState<Operation | null>(() => restore(storageKey))
  const operationRef = useRef(operation)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [denied, setDenied] = useState(false)
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const [generated, setGenerated] = useState<{ code: string; code_record: WorkspaceCode } | null>(null)
  const [recovered, setRecovered] = useState<WorkspaceCode | null>(null)
  const [revoking, setRevoking] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const alive = useRef(true)
  const locked = useRef(false)
  const forbidden = useRef(false)
  const generation = useRef(0)
  const codeInput = useRef<HTMLInputElement>(null)
  const panelHeading = useRef<HTMLHeadingElement>(null)
  const copyTimer = useRef<number | null>(null)

  const clearCopyTimer = useCallback(() => {
    if (copyTimer.current !== null) {
      window.clearTimeout(copyTimer.current)
      copyTimer.current = null
    }
  }, [])

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
      clearCopyTimer()
    }
  }, [clearCopyTimer])

  useEffect(() => {
    if (generated) codeInput.current?.focus()
  }, [generated])

  useEffect(() => {
    if (success || denied) panelHeading.current?.focus()
  }, [success, denied])

  const remember = useCallback(
    (value: Operation | null) => {
      operationRef.current = value
      setOperation(value)
      try {
        if (value) sessionStorage.setItem(storageKey, JSON.stringify(value))
        else sessionStorage.removeItem(storageKey)
      } catch {
        /* The in-memory request identity remains available when storage is blocked. */
      }
    },
    [storageKey],
  )

  const failAccess = useCallback(
    (reason: unknown) => {
      if (!(reason instanceof ApiError) || ![401, 403].includes(reason.status)) return false
      forbidden.current = true
      generation.current++
      clearCopyTimer()
      setDenied(true)
      setItems([])
      setGenerated(null)
      setCopied(false)
      setRecovered(null)
      setRevoking(null)
      remember(null)
      setLoading(false)
      setBusy(false)
      setSuccess('')
      setError('平台权限已变化，开通码资料已清空。请重新登录核对权限。')
      return true
    },
    [clearCopyTimer, remember],
  )

  const read = useCallback(async () => {
    if (locked.current || forbidden.current) return
    const ticket = ++generation.current
    setLoading(true)
    setError('')
    try {
      const rows = await fetchWorkspaceCodes()
      const pending = operationRef.current
      const exact = pending ? await fetchWorkspaceCodes(pending.kind === 'create' ? pending.input.client_request_id : pending.requestId) : []
      if (!alive.current || forbidden.current || ticket !== generation.current) return
      setItems(rows)
      setGenerated(current => (current && rows.some(row => row.id === current.code_record.id && row.status === 'pending') ? current : null))
      if (pending) {
        const item = exact.find(row => row.client_request_id === (pending.kind === 'create' ? pending.input.client_request_id : pending.requestId))
        setRecovered(item ?? null)
        if (item && item.status !== 'pending') {
          remember(null)
          setRecovered(null)
          setError(`已核对：原开通码${labels[item.status]}。`)
        } else if (item) {
          setError(
            pending.kind === 'create'
              ? '开通码已生成，但未完整收到。请撤销这条开通码后重新生成。'
              : '原开通码仍可使用，可重试撤销。',
          )
        } else {
          setError(
            pending.kind === 'create'
              ? '尚未找到原请求，可重试生成同一开通码，不会重复创建。'
              : '暂时无法找到原开通码，请重新读取状态。',
          )
        }
      }
    } catch (reason) {
      if (alive.current && ticket === generation.current && !failAccess(reason)) {
        setError('无法读取开通码，请重新读取状态。')
      }
    } finally {
      if (alive.current && ticket === generation.current) setLoading(false)
    }
  }, [failAccess, remember])

  useEffect(() => {
    let active = true
    queueMicrotask(() => {
      if (active) void read()
    })
    return () => {
      active = false
    }
  }, [read])

  async function mutate(next: Operation) {
    if (locked.current || forbidden.current || loading) return
    locked.current = true
    generation.current++
    clearCopyTimer()
    setBusy(true)
    setError('')
    setSuccess('')
    setGenerated(null)
    setCopied(false)
    remember(next)
    let recover = false
    try {
      if (next.kind === 'create') {
        const result = await createWorkspaceCode(next.input)
        if (!alive.current) return
        setItems(rows => [result.code_record, ...rows.filter(row => row.id !== result.code_record.id)])
        if (result.code) {
          setGenerated({ ...result, code: result.code })
          remember(null)
          setRecovered(null)
        } else {
          recover = true
        }
      } else {
        const result = await revokeWorkspaceCode(next.id)
        if (!alive.current) return
        setItems(rows => rows.map(row => (row.id === result.id ? result : row)))
        setRevoking(null)
        setRecovered(null)
        remember(null)
        setSuccess('开通码已撤销，已创建的工作空间不受影响。')
      }
    } catch (reason) {
      if (!alive.current) return
      if (!failAccess(reason)) {
        if (!(reason instanceof ApiError) || reason.status >= 500 || reason.status === 409) {
          recover = true
        } else {
          remember(null)
          setError(reason.message)
        }
      }
    } finally {
      locked.current = false
      if (alive.current) {
        setBusy(false)
        if (recover && !forbidden.current) void read()
      }
    }
  }

  function create(event: FormEvent) {
    event.preventDefault()
    if (
      operationRef.current ||
      !Number.isInteger(Number(uses)) ||
      Number(uses) < 1 ||
      Number(uses) > 1000 ||
      !Number.isInteger(Number(days)) ||
      Number(days) < 1 ||
      Number(days) > 30
    ) {
      return
    }
    void mutate({
      kind: 'create',
      input: { label: label.trim(), max_uses: Number(uses), expires_in_days: Number(days), client_request_id: crypto.randomUUID() },
    })
  }

  function revoke(item: WorkspaceCode) {
    void mutate({ kind: 'revoke', id: item.id, requestId: item.client_request_id })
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
      codeInput.current?.focus()
      codeInput.current?.select()
      setError('无法自动复制，请复制已选中的开通码。')
    }
  }

  const disabled = busy || loading || denied || Boolean(operation)
  const hasRecoveryActions = Boolean(
    !denied && ((operation?.kind === 'create' && !recovered) || (operation && recovered?.status === 'pending')),
  )

  return (
    <section className="workspace-code-panel glass-panel" aria-labelledby="workspace-codes-title">
      <div className="section-heading">
        <h2 id="workspace-codes-title" ref={panelHeading} tabIndex={-1}>
          用开通码邀请新用户
        </h2>
        {!denied && (
          <button
            className="btn btn-ghost workspace-code-refresh"
            type="button"
            disabled={busy || loading}
            onClick={() => void read()}
            aria-label="刷新开通码状态"
          >
            <Icon name="refresh" size={16} motion={loading ? 'spin' : 'none'} />
            <span>刷新</span>
          </button>
        )}
      </div>

      <p className="form-note workspace-code-intro">受邀者凭码即可自行创建独立工作空间，无需逐个审批。</p>

      <form className="workspace-code-create" onSubmit={create}>
        <label className="field">
          <span>备注（选填）</span>
          <input value={label} onChange={event => setLabel(event.target.value)} maxLength={80} placeholder="例如：首批运营者" disabled={disabled} />
        </label>
        <label className="field">
          <span>可使用人数</span>
          <input
            type="number"
            inputMode="numeric"
            min={1}
            max={1000}
            step={1}
            required
            value={uses}
            onChange={event => setUses(event.target.value)}
            disabled={disabled}
          />
        </label>
        <label className="field">
          <span>有效天数</span>
          <input
            type="number"
            inputMode="numeric"
            min={1}
            max={30}
            step={1}
            required
            value={days}
            onChange={event => setDays(event.target.value)}
            disabled={disabled}
          />
        </label>
        <button className="btn btn-primary" type="submit" disabled={disabled}>
          <Icon name={busy ? 'loading' : 'add'} size={16} motion={busy ? 'spin' : 'none'} />
          <span>{busy ? '正在处理…' : '生成空间开通码'}</span>
        </button>
      </form>

      {generated && (
        <div className="invitation-result" role="status">
          <div className="invitation-result-head">
            <Icon name="check" size={16} color="success" motion="confirm" />
            <strong>空间开通码 · 可供 {generated.code_record.max_uses} 人使用</strong>
          </div>
          <p className="form-note">仅显示一次，{formatWorkspaceDate(generated.code_record.expires_at, timezone)} 到期。</p>
          <div className="invitation-code">
            <label className="sr-only" htmlFor="workspace-generated-code">
              生成的空间开通码
            </label>
            <input
              id="workspace-generated-code"
              ref={codeInput}
              readOnly
              value={generated.code}
              autoComplete="off"
              spellCheck={false}
              onClick={event => event.currentTarget.select()}
            />
            <button
              className="btn btn-primary invitation-copy-btn"
              type="button"
              aria-label={copied ? '已复制开通码' : '复制开通码'}
              onClick={() => void copy()}
            >
              <Icon name={copied ? 'check' : 'copy'} size={16} motion={copied ? 'confirm' : 'none'} />
              <span>{copied ? '已复制' : '复制'}</span>
            </button>
          </div>
        </div>
      )}

      {loading && <ResourceLoading label="正在读取空间开通码…" />}
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}
      {success && (
        <p className="access-success" role="status">
          <Icon name="check" size={16} color="success" motion="confirm" />
          <span>{success}</span>
        </p>
      )}

      {hasRecoveryActions && (
        <div className="form-actions access-recovery-actions">
          {operation?.kind === 'create' && !recovered && (
            <button className="btn btn-secondary" type="button" disabled={busy || loading} onClick={() => void mutate(operation)}>
              <Icon name="retry" size={16} />
              <span>重试生成同一开通码</span>
            </button>
          )}
          {operation && recovered?.status === 'pending' && (
            <button className="btn btn-secondary" type="button" disabled={busy || loading} onClick={() => revoke(recovered)}>
              <span>{operation.kind === 'create' ? '撤销未收到的开通码' : '重试撤销原开通码'}</span>
            </button>
          )}
        </div>
      )}

      {!loading && !denied && !items.length && !error && <p className="form-note workspace-code-empty">暂无开通码，设定名额即可生成。</p>}

      {!denied && items.length > 0 && (
        <ul className="workspace-code-list">
          {items.map(item => (
            <li key={item.id}>
              <div className="workspace-code-summary">
                <div className="workspace-code-title-row">
                  <strong>{item.label || '空间开通码'}</strong>
                  <span className="workspace-code-status" data-status={item.status}>
                    {labels[item.status]}
                  </span>
                </div>
                <span className="workspace-code-meta">
                  已用 {item.used_count}/{item.max_uses} · 剩余 {item.remaining_uses}
                </span>
                <small>{formatWorkspaceDate(item.expires_at, timezone)} 到期</small>
              </div>
              {item.status === 'pending' && (
                <div className="form-actions">
                  {revoking === item.id ? (
                    <div className="access-revoke-confirm">
                      <span className="form-note">仅阻止后续使用，已创建空间保留。</span>
                      <div className="access-revoke-confirm-actions">
                        <button className="btn btn-danger danger" type="button" autoFocus disabled={disabled} onClick={() => revoke(item)}>
                          确认撤销开通码
                        </button>
                        <button className="btn btn-secondary" type="button" disabled={busy} onClick={() => setRevoking(null)}>
                          取消
                        </button>
                      </div>
                    </div>
                  ) : (
                    <button className="btn access-revoke-trigger" type="button" disabled={disabled} onClick={() => setRevoking(item.id)}>
                      撤销开通码
                    </button>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
