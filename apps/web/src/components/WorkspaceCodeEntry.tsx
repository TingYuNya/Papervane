import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { ApiError, redeemWorkspaceCode, type AuthSession } from '../lib/api'
import { Icon } from './Icon'
import styles from './AccessEntry.module.css'

export type WorkspaceCodeEntryProps = {
  onCreated: (session: AuthSession) => void
  onSessionExpired: () => void
  compact?: boolean
}

export function WorkspaceCodeEntry({
  onCreated,
  onSessionExpired,
  compact = false,
}: WorkspaceCodeEntryProps) {
  const [code, setCode] = useState('')
  const [name, setName] = useState('我的转发空间')
  const [busy, setBusy] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [error, setError] = useState('')
  const locked = useRef(false)
  const alive = useRef(true)
  const codeId = useId()
  const nameId = useId()
  const noteId = useId()

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  async function create(event: FormEvent) {
    event.preventDefault()
    if (locked.current || !code.trim() || !name.trim()) return
    locked.current = true
    setBusy(true)
    setError('')
    try {
      const session = await redeemWorkspaceCode(code.trim(), name.trim())
      if (!alive.current) return
      setCode('')
      setUnknown(false)
      onCreated(session)
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && reason.status === 401) {
        setCode('')
        onSessionExpired()
      } else if (!(reason instanceof ApiError) || reason.status >= 500) {
        setUnknown(true)
        setError('暂时无法确认创建结果。重试同一开通码会核对原空间，不会重复创建或扣除名额。')
      } else {
        setUnknown(false)
        setError(reason.message)
      }
    } finally {
      locked.current = false
      if (alive.current) setBusy(false)
    }
  }

  const fieldsDisabled = busy || unknown
  const submitDisabled = busy || !code.trim() || !name.trim()
  const hasValidationError = Boolean(error) && !unknown
  const iconOnStart = busy || unknown

  return (
    <form
      className={styles.card}
      data-compact={compact ? 'true' : undefined}
      aria-busy={busy || undefined}
      onSubmit={(event) => void create(event)}
    >
      {!compact && (
        <div className={styles.header}>
          <h2 className={styles.title}>创建我的工作空间</h2>
        </div>
      )}

      <p id={noteId} className={styles.caption}>
        凭开通码立即建立独立空间，频道与规则由你自行管理。
      </p>

      <div className={styles.fields}>
        <div className={styles.field}>
          <label className={styles.label} htmlFor={codeId}>
            空间开通码
          </label>
          <div
            className={styles.inputShell}
            data-disabled={fieldsDisabled ? 'true' : undefined}
            data-invalid={hasValidationError ? 'true' : undefined}
          >
            <span className={styles.inputLeading} aria-hidden="true">
              <Icon name="key" size={16} />
            </span>
            <input
              id={codeId}
              className={styles.codeInput}
              value={code}
              onChange={(event) => {
                setCode(event.target.value)
                if (error && !unknown) setError('')
              }}
              maxLength={128}
              placeholder="粘贴空间开通码"
              autoComplete="off"
              autoCapitalize="characters"
              autoCorrect="off"
              spellCheck={false}
              enterKeyHint="go"
              required
              disabled={fieldsDisabled}
              aria-describedby={noteId}
              aria-invalid={hasValidationError ? true : undefined}
            />
          </div>
        </div>

        <div className={styles.field}>
          <label className={styles.label} htmlFor={nameId}>
            新工作空间名称
          </label>
          <input
            id={nameId}
            className={styles.textInput}
            value={name}
            onChange={(event) => {
              setName(event.target.value)
              if (error && !unknown) setError('')
            }}
            maxLength={120}
            autoComplete="organization"
            enterKeyHint="go"
            required
            disabled={fieldsDisabled}
          />
        </div>
      </div>

      {error && (
        <p className={styles.alert} data-tone={unknown ? 'warning' : 'error'} role="alert">
          <Icon name={unknown ? 'warning' : 'review'} size={16} className={styles.alertIcon} />
          <span>{error}</span>
        </p>
      )}

      <div className={styles.actions}>
        <button
          className={styles.submitButton}
          data-icon-side={iconOnStart ? 'start' : 'end'}
          type="submit"
          disabled={submitDisabled}
        >
          {busy && <Icon name="loading" size={16} motion="spin" />}
          {!busy && unknown && <Icon name="retry" size={16} />}
          <span>{busy ? '正在创建…' : unknown ? '核对并进入我的空间' : '创建我的工作空间'}</span>
          {!busy && !unknown && <Icon name="forward" size={16} className={styles.ctaArrow} />}
        </button>
      </div>
    </form>
  )
}
