import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import {
  ApiError,
  fetchPlatformAccess,
  provisionUserWorkspace,
  revokeWorkspaceAccess,
  updateWorkspaceAccess,
  type AccountRole,
  type PlatformAccessPage,
  type PlatformAccessUser,
  type PlatformAccessWorkspace,
  type WorkspaceRole,
} from '../lib/api'
import { Icon } from './Icon'
import { ConfirmSheet } from './ui/AdaptiveSheet'
import { InfoPopover } from './ui/Disclosure'
import { GroupedList } from './ui/GroupedList'
import styles from './PlatformOps.module.css'

const accountLabels: Record<AccountRole, string> = {
  owner: '平台所有者',
  admin: '空间管理员',
  member: '空间成员',
  pending: '等待邀请',
}

const roleLabels: Record<WorkspaceRole, string> = {
  owner: '空间所有者',
  admin: '管理员',
  operator: '操作员',
  viewer: '只读成员',
}

type WorkspaceChange =
  | { kind: 'role'; user: PlatformAccessUser; workspace: PlatformAccessWorkspace; role: WorkspaceRole }
  | { kind: 'revoke'; user: PlatformAccessUser; workspace: PlatformAccessWorkspace }

type PendingWrite = (WorkspaceChange | { kind: 'provision'; user: PlatformAccessUser }) & {
  inFlight: boolean
  reason?: string
}

type Props = { actorId: string; onWorkspaceCreated?: () => Promise<void> }

// Recovery belongs to the initiating platform actor, including across tab unmounts.
const pendingWrites = new Map<string, PendingWrite>()

export function PlatformAccessPanel(props: Props) {
  return <AccessPanel key={props.actorId} {...props} />
}

function AccessPanel({ actorId, onWorkspaceCreated }: Props) {
  const searchInputId = useId()
  const [data, setData] = useState<PlatformAccessPage | null>(null)
  const [query, setQuery] = useState('')
  const [appliedQuery, setAppliedQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [blocked, setBlocked] = useState(pendingWrites.has(actorId))
  const [denied, setDenied] = useState(false)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [selected, setSelected] = useState<PlatformAccessUser | null>(null)
  const [name, setName] = useState('')
  const [editing, setEditing] = useState<{
    user: PlatformAccessUser
    workspace: PlatformAccessWorkspace
    role: WorkspaceRole
  } | null>(null)
  const [confirmation, setConfirmation] = useState<WorkspaceChange | null>(null)

  const generation = useRef(0)
  const mounted = useRef(false)
  const forbidden = useRef(false)
  const writeLock = useRef(false)
  const nameInput = useRef<HTMLInputElement>(null)
  const roleInput = useRef<HTMLSelectElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const managementTrigger = useRef<HTMLButtonElement>(null)
  const dialogTrigger = useRef<HTMLButtonElement>(null)
  const saveTrigger = useRef<HTMLButtonElement>(null)
  const refresh = useRef(onWorkspaceCreated)

  useEffect(() => {
    refresh.current = onWorkspaceCreated
  }, [onWorkspaceCreated])

  useEffect(() => {
    if (selected) nameInput.current?.focus()
  }, [selected])

  const editingMemberId = editing?.workspace.member_id
  useEffect(() => {
    if (editingMemberId) roleInput.current?.focus()
  }, [editingMemberId])

  const close = useCallback(() => {
    if (writeLock.current) return
    setConfirmation(null)
    const trigger = dialogTrigger.current
    if (trigger?.isConnected) {
      trigger.focus()
    }
  }, [])

  const deny = useCallback(() => {
    forbidden.current = true
    generation.current++
    setDenied(true)
    setData(null)
    setSelected(null)
    setEditing(null)
    setConfirmation(null)
    setMessage('')
    setQuery('')
    setAppliedQuery('')
    setBusy(false)
    setError('登录或平台权限已变化，请重新登录。')
  }, [])

  const load = useCallback(
    async (search: string, cursor = '', recover = false) => {
      if (writeLock.current || forbidden.current) return
      if (pendingWrites.get(actorId)?.inFlight) {
        setMessage('原操作仍在处理中，请稍后检查状态。')
        return
      }
      const ticket = ++generation.current
      setBusy(true)
      setError('')
      setSelected(null)
      setEditing(null)
      setConfirmation(null)
      try {
        const uncertain = recover ? pendingWrites.get(actorId) : null
        const actualQuery = uncertain ? uncertain.user.telegram_id : search
        let page = await fetchPlatformAccess(actualQuery, cursor)
        const seen = new Set<string>()
        while (
          uncertain &&
          !page.items.some(
            (user) => user.id === uncertain.user.id && user.telegram_id === uncertain.user.telegram_id,
          ) &&
          page.next_cursor
        ) {
          if (!mounted.current || ticket !== generation.current) return
          if (page.current_user_id !== actorId) {
            deny()
            return
          }
          if (seen.has(page.next_cursor)) throw new Error('用户分页重复，暂时无法核对，请重试。')
          seen.add(page.next_cursor)
          page = await fetchPlatformAccess(actualQuery, page.next_cursor)
        }
        if (!mounted.current || forbidden.current || ticket !== generation.current) return
        if (page.current_user_id !== actorId) {
          deny()
          return
        }
        setData(page)
        setAppliedQuery(actualQuery)
        if (uncertain) {
          const target = page.items.find(
            (user) => user.id === uncertain.user.id && user.telegram_id === uncertain.user.telegram_id,
          )
          if (!target) {
            setBlocked(true)
            setError('尚未找到刚才操作的账号，授权修改已暂时停用，请重新检查状态。')
            return
          }
          let detail: string
          if (uncertain.kind === 'provision') {
            detail = target.workspaces.some((space) => space.role === 'owner')
              ? `${target.name} 的工作空间已开通。`
              : `${target.name} 尚无自有工作空间，可以重新开通。`
          } else {
            const current = target.workspaces.find((space) => space.id === uncertain.workspace.id)
            if (!current) {
              detail = `${target.name} 当前已无「${uncertain.workspace.name}」的授权，原成员身份不再使用。`
            } else if (current.member_id !== uncertain.workspace.member_id) {
              detail = `「${current.name}」的成员身份已变化，当前为${roleLabels[current.role]}。旧操作已停止，请按最新身份操作。`
            } else {
              detail = `${target.name} 在「${current.name}」当前为${roleLabels[current.role]}。请以当前状态为准。`
            }
          }
          pendingWrites.delete(actorId)
          setBlocked(false)
          setMessage(`已核对：${detail}`)
          if (uncertain.reason) setError(uncertain.reason)
          try {
            await refresh.current?.()
          } catch {
            if (mounted.current && ticket === generation.current) {
              setError('授权状态已核对，工作空间列表刷新失败，请刷新页面。')
            }
          }
        }
      } catch (reason) {
        if (!mounted.current || forbidden.current || ticket !== generation.current) return
        setData(null)
        if (reason instanceof ApiError && [401, 403].includes(reason.status)) deny()
        else setError(reason instanceof Error ? reason.message : '读取失败，请重试。')
      } finally {
        if (mounted.current && ticket === generation.current) setBusy(false)
      }
    },
    [actorId, deny],
  )

  useEffect(() => {
    mounted.current = true
    let active = true
    queueMicrotask(() => {
      if (active) void load('', '', pendingWrites.has(actorId))
    })
    return () => {
      active = false
      mounted.current = false
    }
  }, [actorId, load])

  async function mutate(
    change: WorkspaceChange | { kind: 'provision'; user: PlatformAccessUser; name: string },
  ) {
    if (
      writeLock.current ||
      busy ||
      blocked ||
      pendingWrites.has(actorId) ||
      forbidden.current ||
      data?.current_user_id !== actorId
    ) {
      return
    }
    if (change.kind !== 'provision' && change.user.account_role === 'owner') return
    const pending: PendingWrite = { ...change, inFlight: true }
    pendingWrites.set(actorId, pending)
    writeLock.current = true
    generation.current++
    setSaving(true)
    setError('')
    setMessage('')
    let recover = false
    try {
      let user: PlatformAccessUser
      let success: string
      if (change.kind === 'provision') {
        const result = await provisionUserWorkspace(change.user, change.name)
        user = result.user
        success = `已为 ${user.name} 开通「${result.workspace.name}」。`
      } else if (change.kind === 'role') {
        user = await updateWorkspaceAccess(change.user, change.workspace, change.role)
        success = `已将 ${user.name} 在「${change.workspace.name}」的角色改为${roleLabels[change.role]}。`
      } else {
        user = await revokeWorkspaceAccess(change.user, change.workspace)
        success = `已撤回 ${user.name} 对「${change.workspace.name}」的访问授权，空间数据与运行任务保留。`
      }
      if (!mounted.current || forbidden.current) return
      pendingWrites.delete(actorId)
      setBlocked(false)
      setData(
        (current) =>
          current && {
            ...current,
            items: current.items.map((item) => (item.id === user.id ? user : item)),
          },
      )
      setSelected(null)
      setName('')
      setEditing(null)
      setConfirmation(null)
      setMessage(success)
      window.requestAnimationFrame(() => {
        if (mounted.current) {
          ;(change.kind === 'role' && managementTrigger.current?.isConnected
            ? managementTrigger.current
            : heading.current
          )?.focus()
        }
      })
      try {
        await refresh.current?.()
      } catch {
        if (mounted.current) setError('授权已更新，工作空间列表刷新失败，请刷新页面。')
      }
    } catch (reason) {
      if (!mounted.current || forbidden.current) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) {
        pendingWrites.delete(actorId)
        setBlocked(false)
        deny()
      } else if (
        reason instanceof ApiError &&
        reason.status < 500 &&
        ![404, 409].includes(reason.status)
      ) {
        pendingWrites.delete(actorId)
        setError(reason.message)
      } else {
        if (reason instanceof ApiError && reason.status === 409) pending.reason = reason.message
        setBlocked(true)
        setSelected(null)
        setEditing(null)
        setConfirmation(null)
        setError('正在自动核对授权结果…')
        recover = true
      }
    } finally {
      pending.inFlight = false
      writeLock.current = false
      if (mounted.current) {
        setSaving(false)
        if (recover && !forbidden.current) void load('', '', true)
      }
    }
  }

  function provision(event: FormEvent) {
    event.preventDefault()
    if (selected && name.trim()) void mutate({ kind: 'provision', user: selected, name: name.trim() })
  }

  function saveRole(event: FormEvent) {
    event.preventDefault()
    if (!editing || editing.role === editing.workspace.role) return
    const change: WorkspaceChange = { kind: 'role', ...editing }
    if (editing.role === 'owner' || editing.workspace.role === 'owner') {
      dialogTrigger.current = saveTrigger.current ?? managementTrigger.current
      setConfirmation(change)
    } else {
      void mutate(change)
    }
  }

  function handleClearSearch() {
    generation.current++
    setBusy(false)
    setQuery('')
    setEditing(null)
    setSelected(null)
    if (appliedQuery !== '') {
      void load('')
    }
  }

  const disabled = saving || busy || blocked || denied
  const inputDisabled = saving || denied || blocked

  return (
    <section
      className={styles.panel}
      aria-labelledby="platform-access-title"
      id="platform-access"
    >
      <div className={styles.panelHeader}>
        <h2 id="platform-access-title" ref={heading} tabIndex={-1} className={styles.panelTitle}>
          账号授权
        </h2>
        <div className={styles.headerMeta}>
          <span className={styles.mutedCaption}>
            {data ? `${data.owner_count} 位平台所有者` : '平台所有者专用'}
          </span>
          <InfoPopover label="权限范围" title="权限范围">
            <ul className={styles.scopeList}>
              <li className={styles.scopeItem}>
                <strong>平台所有者</strong>
                <Icon name="forward" size={14} className={styles.scopeArrow} />
                <span>管理全部空间</span>
              </li>
              <li className={styles.scopeItem}>
                <strong>空间管理员</strong>
                <Icon name="forward" size={14} className={styles.scopeArrow} />
                <span>管理自己的空间与凭证</span>
              </li>
              <li className={styles.scopeItem}>
                <strong>成员</strong>
                <Icon name="forward" size={14} className={styles.scopeArrow} />
                <span>凭邀请进入指定空间</span>
              </li>
            </ul>
          </InfoPopover>
        </div>
      </div>

      {denied && (
        <p className={styles.deniedBanner} role="alert">
          当前没有平台所有者权限，用户资料已清空。
        </p>
      )}

      <form
        className={styles.searchForm}
        onSubmit={(event) => {
          event.preventDefault()
          void load(query)
        }}
      >
        <label htmlFor={searchInputId} className={styles.searchLabel}>
          查找用户
        </label>
        <div className={styles.searchBar}>
          <div className={styles.searchInputWrap}>
            <Icon name="search" size={16} className={styles.searchIcon} />
            <input
              id={searchInputId}
              className={styles.searchInput}
              type="search"
              enterKeyHint="search"
              autoComplete="off"
              spellCheck={false}
              value={query}
              maxLength={120}
              placeholder="姓名、@用户名或 Telegram ID"
              disabled={inputDisabled}
              onChange={(event) => {
                generation.current++
                setBusy(false)
                setQuery(event.target.value)
                setEditing(null)
                setSelected(null)
              }}
            />
            {query.length > 0 && !inputDisabled && (
              <button
                type="button"
                className={styles.clearButton}
                aria-label="清空搜索"
                onClick={handleClearSearch}
              >
                <Icon name="close" size={14} />
              </button>
            )}
          </div>
          <button
            className={`btn btn-secondary ${styles.actionButton} ${styles.leadingIconButton}`}
            type="submit"
            disabled={disabled}
          >
            <Icon name="search" size={16} />
            搜索
          </button>
        </div>
      </form>

      {busy && (
        <p className={styles.statusRow} role="status">
          <Icon name="loading" size={16} motion="spin" />
          <span>{blocked ? '正在核对授权结果…' : '正在读取用户…'}</span>
        </p>
      )}

      {error && !confirmation && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}

      {(blocked || (!data && !busy && !denied)) && (
        <div className={styles.recoveryRow}>
          <button
            className={`btn btn-secondary ${styles.actionButton} ${styles.leadingIconButton}`}
            type="button"
            disabled={saving || busy || denied}
            onClick={() => void load(query, '', true)}
          >
            <Icon name="refresh" size={16} />
            重新检查状态
          </button>
        </div>
      )}

      {message && (
        <p role="status" className={styles.successBanner}>
          <Icon name="success" size={16} color="success" />
          <span>{message}</span>
        </p>
      )}

      {data && !busy && !denied && (
        <>
          {data.items.length === 0 ? (
            <GroupedList>
              <div className={styles.emptyRowBlock}>
                <p>
                  {appliedQuery
                    ? `没有找到与「${appliedQuery}」匹配的用户。`
                    : '没有匹配用户。请让对方先用 Telegram 登录。'}
                </p>
                {appliedQuery && (
                  <button
                    type="button"
                    className={`btn btn-secondary ${styles.actionButton} ${styles.leadingIconButton}`}
                    disabled={disabled}
                    onClick={handleClearSearch}
                  >
                    <Icon name="close" size={14} />
                    清除搜索
                  </button>
                )}
              </div>
            </GroupedList>
          ) : (
            <GroupedList>
              {data.items.map((user) => (
                <article className={styles.userItem} key={user.id}>
                  <div className={styles.userHeader}>
                    <div className={styles.userIdentity}>
                      <strong className={styles.userName}>
                        {user.name || '未设置姓名'}
                        {user.id === data.current_user_id ? '（你）' : ''}
                      </strong>
                      <small className={styles.userMeta}>
                        {user.username ? `@${user.username} · ` : ''}Telegram ID {user.telegram_id}
                      </small>
                    </div>
                    <span className={styles.roleTag}>{accountLabels[user.account_role]}</span>
                  </div>

                  {user.account_role === 'owner' ? (
                    <p className={styles.userNote}>可管理全部工作空间，无需逐空间授权。</p>
                  ) : user.workspaces.length > 0 ? (
                    <div className={styles.workspaceList}>
                      {user.workspaces.map((space) => {
                        const expanded =
                          editing?.user.id === user.id && editing.workspace.id === space.id
                        return (
                          <div className={styles.workspaceRow} key={space.member_id}>
                            <div className={styles.workspaceHead}>
                              <div className={styles.workspaceInfo}>
                                <strong>{space.name}</strong>
                                <small>当前角色 · {roleLabels[space.role]}</small>
                              </div>
                              <button
                                className={`btn btn-soft ${styles.manageToggle}`}
                                type="button"
                                aria-expanded={expanded}
                                aria-controls={`access-editor-${space.member_id}`}
                                disabled={disabled}
                                aria-label={`管理 ${user.name} 在 ${space.name} 的权限`}
                                onClick={(event) => {
                                  managementTrigger.current = event.currentTarget
                                  setSelected(null)
                                  setEditing(
                                    expanded ? null : { user, workspace: space, role: space.role },
                                  )
                                  setError('')
                                }}
                              >
                                <span>{expanded ? '收起' : '管理权限'}</span>
                                <Icon
                                  name="next"
                                  size={14}
                                  className={expanded ? styles.chevronOpen : styles.chevron}
                                />
                              </button>
                            </div>

                            {expanded && (
                              <form
                                className={styles.inlineEditor}
                                id={`access-editor-${space.member_id}`}
                                onSubmit={saveRole}
                              >
                                <label className="field">
                                  <span>{space.name}的角色</span>
                                  <select
                                    ref={roleInput}
                                    value={editing.role}
                                    disabled={disabled}
                                    onChange={(event) =>
                                      setEditing({
                                        ...editing,
                                        role: event.target.value as WorkspaceRole,
                                      })
                                    }
                                  >
                                    {Object.entries(roleLabels).map(([role, label]) => (
                                      <option value={role} key={role}>
                                        {label}
                                      </option>
                                    ))}
                                  </select>
                                </label>
                                <div className={styles.inlineActions}>
                                  <button
                                    ref={saveTrigger}
                                    className={`btn btn-primary ${styles.actionButton}`}
                                    type="submit"
                                    disabled={disabled || editing.role === space.role}
                                  >
                                    保存权限
                                  </button>
                                  <button
                                    className={`btn btn-danger ${styles.actionButton}`}
                                    type="button"
                                    disabled={disabled}
                                    onClick={(event) => {
                                      dialogTrigger.current = event.currentTarget
                                      setError('')
                                      setConfirmation({ kind: 'revoke', user, workspace: space })
                                    }}
                                  >
                                    撤回授权
                                  </button>
                                </div>
                                <p className={styles.inlineHint}>
                                  仅影响此空间；若已有所有者，请通过成员页交接。
                                </p>
                              </form>
                            )}
                          </div>
                        )
                      })}
                    </div>
                  ) : (
                    <p className={styles.userNote}>尚未加入工作空间</p>
                  )}

                  {!user.workspaces.some((space) => space.role === 'owner') &&
                    selected?.id !== user.id && (
                      <button
                        className={`btn btn-soft ${styles.actionButton} ${styles.leadingIconButton} ${styles.provisionTrigger}`}
                        type="button"
                        disabled={disabled}
                        onClick={() => {
                          setEditing(null)
                          setSelected(user)
                          setName(`${(user.name || user.username || '管理员').slice(0, 114)}的工作空间`)
                          setError('')
                        }}
                        aria-label={`为 ${user.name} 开通工作空间`}
                      >
                        <Icon name="add" size={14} />
                        开通工作空间
                      </button>
                    )}

                  {selected?.id === user.id && (
                    <form className={styles.inlineEditor} onSubmit={provision}>
                      <label className="field">
                        <span>工作空间名称</span>
                        <input
                          ref={nameInput}
                          value={name}
                          maxLength={120}
                          required
                          enterKeyHint="done"
                          disabled={saving}
                          onChange={(event) => setName(event.target.value)}
                        />
                      </label>
                      <p className={styles.inlineHint}>
                        {user.name} 将成为此空间所有者，不影响其他空间权限。
                      </p>
                      <div className={styles.inlineActions}>
                        <button
                          className={`btn btn-primary ${styles.actionButton}`}
                          type="submit"
                          disabled={!name.trim() || disabled}
                        >
                          {saving ? '正在开通…' : '开通并设为空间管理员'}
                        </button>
                        <button
                          className={`btn btn-secondary ${styles.actionButton}`}
                          type="button"
                          disabled={saving}
                          onClick={() => setSelected(null)}
                        >
                          取消
                        </button>
                      </div>
                    </form>
                  )}
                </article>
              ))}
            </GroupedList>
          )}

          {data.next_cursor && (
            <div className={styles.paginationRow}>
              <button
                className={`btn btn-secondary ${styles.actionButton} ${styles.trailingIconButton}`}
                type="button"
                disabled={disabled}
                onClick={() => void load(appliedQuery, data.next_cursor!)}
              >
                下一页
                <Icon name="next" size={14} />
              </button>
            </div>
          )}
        </>
      )}

      <ConfirmSheet
        open={Boolean(confirmation)}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) close()
        }}
        title={confirmation?.kind === 'revoke' ? '撤回工作空间授权？' : '更改空间所有者权限？'}
        confirmLabel={
          saving
            ? '正在提交…'
            : confirmation?.kind === 'revoke'
              ? '确认撤回授权'
              : '确认更改权限'
        }
        cancelLabel="取消"
        tone="danger"
        busy={saving}
        confirmDisabled={saving || blocked || denied}
        onConfirm={() => {
          if (confirmation) void mutate(confirmation)
        }}
      >
        {confirmation && (
          <>
            <div className={styles.confirmTarget}>
              <div className={styles.confirmTargetRow}>
                <span className={styles.confirmTargetLabel}>目标账号</span>
                <span className={styles.confirmTargetValue}>
                  <strong>{confirmation.user.name}</strong>
                  <small>Telegram ID {confirmation.user.telegram_id}</small>
                </span>
              </div>
              <div className={styles.confirmTargetRow}>
                <span className={styles.confirmTargetLabel}>工作空间</span>
                <span className={styles.confirmTargetValue}>
                  <strong>{confirmation.workspace.name}</strong>
                </span>
              </div>
              {confirmation.kind === 'role' && (
                <div className={styles.confirmTargetRow}>
                  <span className={styles.confirmTargetLabel}>角色变更</span>
                  <span className={styles.roleDiff}>
                    <span>{roleLabels[confirmation.workspace.role]}</span>
                    {/* Visual arrow uses <Icon name="forward" />; sr-only separator keeps screen-reader & WorkspaceAccess.test.tsx text parity. */}
                    <span className={styles.srOnly}> → </span>
                    <Icon name="forward" size={14} className={styles.roleDiffIcon} />
                    <strong>{roleLabels[confirmation.role]}</strong>
                  </span>
                </div>
              )}
            </div>

            {confirmation.kind === 'revoke' ? (
              <p className={styles.confirmNote}>
                仅撤回此空间访问权限；空间数据、其他成员和正在运行的任务保留。若撤回所有者，不会自动将其他成员提升为所有者。
              </p>
            ) : (
              <p className={styles.confirmNote}>
                {confirmation.role === 'owner'
                  ? '该用户将获得成员、设置与后续交接权限；若空间已有其他所有者，系统会阻止此次更改。'
                  : '此用户将失去空间所有者权限，空间数据与运行任务保留，不会自动提权其他成员。'}
              </p>
            )}

            {(confirmation.workspace.role === 'owner' ||
              confirmation.workspace.role === 'admin') && (
              <p className={styles.confirmSubnote}>
                失去管理权限后，其未使用的成员邀请与旧频道绑定请求将失效。
              </p>
            )}

            {error && (
              <p className="inline-error" role="alert">
                {error}
              </p>
            )}
          </>
        )}
      </ConfirmSheet>
    </section>
  )
}
