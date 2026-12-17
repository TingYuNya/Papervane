import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { acceptInvitation, ApiError, type AuthSession } from '../lib/api'
import { Icon } from './Icon'
import styles from './AccessEntry.module.css'

export type InvitationEntryProps = {
  onJoined: (session: AuthSession) => void
  onSessionExpired?: () => void
  compact?: boolean
}

export function InvitationEntry({
  onJoined,
  onSessionExpired,
  compact = false,
}: InvitationEntryProps) {
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [unknown, setUnknown] = useState(false)
  const locked = useRef(false)
  const alive = useRef(true)
  const codeId = useId()
  const noteId = useId()

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  async function join(event?: FormEvent) {
    event?.preventDefault()
    if (locked.current || !code.trim()) return
    locked.current = true
    setBusy(true)
    setError('')
    try {
      const session = await acceptInvitation(code.trim())
      if (!alive.current) return
      setCode('')
      setUnknown(false)
      onJoined(session)
    } catch (reason) {
      if (!alive.current) return
      if (reason instanceof ApiError && reason.status === 401) {
        setCode('')
        onSessionExpired?.()
      } else if (!(reason instanceof ApiError) || reason.status >= 500) {
        setUnknown(true)
        setError('暂时无法确认加入结果。可重试同一邀请码，不会重复加入。')
      } else {
        setUnknown(false)
        setError(reason.message)
      }
    } finally {
      locked.current = false
      if (alive.current) setBusy(false)
    }
  }

  const fieldDisabled = busy || unknown
  const submitDisabled = busy || !code.trim()
  const hasValidationError = Boolean(error) && !unknown
  const iconOnStart = busy || unknown

  return (
    <form
      className={styles.card}
      data-compact={compact ? 'true' : undefined}
      aria-busy={busy || undefined}
      onSubmit={(event) => void join(event)}
    >
      <div className={styles.fields}>
        <div className={styles.field}>
          <label className={styles.label} htmlFor={codeId}>
            邀请码
          </label>
          <div
            className={styles.inputShell}
            data-disabled={fieldDisabled ? 'true' : undefined}
            data-invalid={hasValidationError ? 'true' : undefined}
          >
            <span className={styles.inputLeading} aria-hidden="true">
              <Icon name="key" size={16} />
            </span>
            <input
              id={codeId}
              className={styles.codeInput}
              name="invitationCode"
              value={code}
              onChange={(event) => {
                setCode(event.target.value)
                if (error && !unknown) setError('')
              }}
              placeholder="粘贴管理员给你的邀请码"
              maxLength={256}
              autoComplete="off"
              autoCapitalize="characters"
              autoCorrect="off"
              spellCheck={false}
              enterKeyHint="go"
              disabled={fieldDisabled}
              required
              aria-describedby={noteId}
              aria-invalid={hasValidationError ? true : undefined}
            />
          </div>
        </div>
      </div>

      <p id={noteId} className={styles.caption}>
        一次性成员邀请码，仅加入已有空间，不会创建新空间。
      </p>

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
          <span>{busy ? '正在加入…' : unknown ? '重试加入工作空间' : '加入工作空间'}</span>
          {!busy && !unknown && <Icon name="forward" size={16} className={styles.ctaArrow} />}
        </button>
      </div>
    </form>
  )
}
