import { useCallback, useRef, useState } from 'react'
import { Link, useInRouterContext } from 'react-router-dom'
import { Avatar } from '../components/Avatar'
import { Icon } from '../components/Icon'
import { InvitationEntry } from '../components/InvitationEntry'
import { PageHeader } from '../components/PageHeader'
import { ResourceEmpty, ResourceError, ResourceLoading } from '../components/ResourceState'
import { AdaptiveSheet, ConfirmSheet } from '../components/ui/AdaptiveSheet'
import { Disclosure } from '../components/ui/Disclosure'
import { GroupedBlock, GroupedList, GroupedRow, GroupedSection } from '../components/ui/GroupedList'
import { WorkspaceInvitations } from '../components/WorkspaceInvitations'
import {
  ApiError,
  fetchCurrentSession,
  fetchMembers,
  removeMember,
  setMemberRole,
  transferWorkspaceOwnership,
  type AuthSession,
  type WorkspaceMember,
  type WorkspaceRole,
} from '../lib/api'
import { formatWorkspaceDate } from '../lib/formatDate'
import { useUnsavedChanges } from '../lib/unsavedChanges'
import { useResource } from '../lib/useResource'
import './MembersPage.css'

const roles: Record<WorkspaceRole, string> = {
  owner: '所有者',
  admin: '管理员',
  operator: '操作员',
  viewer: '只读成员',
}

const memberRowRoles: Record<WorkspaceRole, string> = {
  owner: '所有者',
  admin: '管理员',
  operator: '操作员',
  viewer: '只读',
}

const roleCapabilities: ReadonlyArray<{ role: WorkspaceRole; label: string; summary: string }> = [
  { role: 'owner', label: '所有者', summary: '管理空间设置、成员角色与所有权交接' },
  { role: 'admin', label: '管理员', summary: '配置来源、规则与 X 凭证，并邀请成员' },
  { role: 'operator', label: '操作员', summary: '可暂停规则、重试明确失败的投递，恢复规则需管理员处理' },
  { role: 'viewer', label: '只读', summary: '仅查看工作空间配置与投递记录' },
]

type EditableRole = Exclude<WorkspaceRole, 'owner'>

function memberDisplayName(member: WorkspaceMember): string {
  const fullName = `${member.first_name ?? ''} ${member.last_name ?? ''}`.trim()
  return fullName || member.username || `ID ${member.telegram_id}`
}

export function MembersPage({
  workspaceId,
  demo = false,
  role,
  timezone,
  notify,
  onOwnershipTransferred,
  onJoined,
  isPlatformOwner = false,
  workspaceName = '当前工作空间',
  userId,
}: {
  workspaceId: string
  demo?: boolean
  role: WorkspaceRole
  timezone: string
  notify: (message: string) => void
  onOwnershipTransferred?: () => Promise<void>
  onJoined?: (session: AuthSession) => void
  isPlatformOwner?: boolean
  workspaceName?: string
  userId: string
}) {
  const [accessLost, setAccessLost] = useState(false)
  const load = useCallback(async () => {
    try {
      return await fetchMembers(workspaceId)
    } catch (reason) {
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) setAccessLost(true)
      throw reason
    }
  }, [workspaceId])
  const { data, setData, error, loading, reload } = useResource(load)
  const [query, setQuery] = useState('')
  const [inviting, setInviting] = useState(false)
  const [managing, setManaging] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [actionError, setActionError] = useState('')
  const [removing, setRemoving] = useState<WorkspaceMember | null>(null)
  const [transferring, setTransferring] = useState<WorkspaceMember | null>(null)
  const [ownershipMoved, setOwnershipMoved] = useState(false)
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const [roleDrafts, setRoleDrafts] = useState<Record<string, EditableRole>>({})
  const pendingRef = useRef(false)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const manageTriggerRef = useRef<HTMLButtonElement | null>(null)

  const closeTransfer = useCallback(() => {
    if (!pendingRef.current) setTransferring(null)
  }, [])
  const closeRemoval = useCallback(() => {
    if (!pendingRef.current) setRemoving(null)
  }, [])

  const canManage = !demo && role === 'owner' && !ownershipMoved && !accessLost
  const canInvite = !demo && (role === 'owner' || role === 'admin') && !accessLost
  const writeDisabled = busy !== null || needsRefresh || !canManage

  function canEdit(member: WorkspaceMember): member is WorkspaceMember & { role: EditableRole } {
    return canManage && member.user_id !== userId && !member.is_platform_admin
      && (member.role === 'admin' || member.role === 'operator' || member.role === 'viewer')
  }

  const managedMember = data?.find((member) => member.id === managing && canEdit(member)) ?? null
  const memberSheetOpen = managedMember !== null && removing === null && transferring === null

  useUnsavedChanges(
    canManage && Boolean(data?.some((member) => roleDrafts[member.id] && roleDrafts[member.id] !== member.role)),
    busy !== null,
  )

  const trimmedQuery = query.trim()
  const normalizedQuery = trimmedQuery.toLowerCase()
  const filtered =
    data?.filter((member) =>
      `${member.first_name} ${member.last_name ?? ''} ${member.username ?? ''} ${member.telegram_id}`
        .toLowerCase()
        .includes(normalizedQuery),
    ) ?? []

  function failed(reason: unknown) {
    if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
      setAccessLost(true)
      setData(null)
      setManaging(null)
      setRemoving(null)
      setTransferring(null)
    }
    if (!(reason instanceof ApiError) || reason.status >= 500 || [404, 409].includes(reason.status)) {
      setNeedsRefresh(true)
      setActionError('操作结果需要核对，请先刷新成员和当前权限，再决定下一步。')
    } else {
      setActionError(reason instanceof Error ? reason.message : '操作失败')
    }
  }

  async function reconcile() {
    if (pendingRef.current) return
    pendingRef.current = true
    setBusy('refresh')
    try {
      const current = await fetchCurrentSession()
      const space = current.workspaces.find((item) => item.id === workspaceId)
      if (!space) {
        setAccessLost(true)
        setData(null)
        throw new ApiError(404, '你已没有此工作空间的访问权限')
      }
      const members = await fetchMembers(workspaceId)
      await onOwnershipTransferred?.()
      const moved = space.role !== 'owner'
      setData(members)
      setOwnershipMoved(moved)
      setAccessLost(false)
      setRoleDrafts({})
      setRemoving(null)
      setTransferring(null)
      if (moved) setManaging(null)
      setNeedsRefresh(false)
      setActionError('')
      notify('已重新读取成员与当前权限，请按最新状态操作。')
    } catch (reason) {
      failed(reason)
    } finally {
      pendingRef.current = false
      setBusy(null)
    }
  }

  async function changeRole(member: WorkspaceMember) {
    const nextRole = roleDrafts[member.id]
    if (!nextRole || !canEdit(member) || pendingRef.current || writeDisabled) return
    pendingRef.current = true
    setBusy(member.id)
    setActionError('')
    try {
      const updated = await setMemberRole(workspaceId, member.id, nextRole, member.role)
      setData((current) => current?.map((item) => (item.id === updated.id ? updated : item)) ?? [])
      setRoleDrafts((current) => {
        const next = { ...current }
        delete next[member.id]
        return next
      })
      notify('成员角色已更新，新的权限立即生效。')
    } catch (reason) {
      failed(reason)
    } finally {
      pendingRef.current = false
      setBusy(null)
    }
  }

  async function confirmRemoval() {
    if (!removing || !canEdit(removing) || pendingRef.current || writeDisabled) return
    pendingRef.current = true
    setBusy(removing.id)
    setActionError('')
    try {
      await removeMember(workspaceId, removing.id, removing.role)
      setData((current) => current?.filter((item) => item.id !== removing.id) ?? [])
      setRemoving(null)
      setManaging(null)
      notify('成员已移除，其工作空间访问权限已撤销。')
      window.requestAnimationFrame(() => headingRef.current?.focus())
    } catch (reason) {
      failed(reason)
    } finally {
      pendingRef.current = false
      setBusy(null)
    }
  }

  async function confirmTransfer() {
    if (!transferring || !canEdit(transferring) || pendingRef.current || writeDisabled) return
    pendingRef.current = true
    setBusy(transferring.id)
    setActionError('')
    try {
      const updated = await transferWorkspaceOwnership(workspaceId, transferring.id, '转移所有权', transferring.role)
      setData(
        (current) =>
          current?.map((item) =>
            item.id === updated.id ? updated : item.role === 'owner' ? { ...item, role: 'admin' } : item,
          ) ?? [],
      )
      setOwnershipMoved(!isPlatformOwner)
      setTransferring(null)
      setManaging(null)
      notify(
        isPlatformOwner
          ? '空间所有权已交接，你仍可作为平台所有者管理此空间。'
          : '所有权已交接，你现在是管理员。',
      )
      try {
        await onOwnershipTransferred?.()
      } catch {
        setActionError('所有权已交接，权限显示刷新失败，请刷新页面。')
      }
      window.requestAnimationFrame(() => headingRef.current?.focus())
    } catch (reason) {
      failed(reason)
    } finally {
      pendingRef.current = false
      setBusy(null)
    }
  }

  const inRouter = useInRouterContext()
  const showPageAlert = Boolean(actionError) && !memberSheetOpen && !removing && !transferring
  const showPageReconcile = (needsRefresh || accessLost) && !memberSheetOpen && !removing && !transferring

  return (
    <div className="page-wrap members-page">
      {inRouter && (
        <Link className="members-back-link" to="/settings">
          <Icon name="back" size={14} />
          <span>返回设置</span>
        </Link>
      )}
      <PageHeader
        className="members-page-header"
        title="成员与邀请"
        description={`${workspaceName} · ${isPlatformOwner ? '平台所有者' : roles[role]}`}
        actions={
          canInvite ? (
            <button
              className="btn btn-primary members-invite-trigger"
              type="button"
              aria-haspopup="dialog"
              aria-expanded={inviting}
              onClick={() => setInviting(true)}
            >
              <Icon name="add" size={16} />
              <span>邀请成员</span>
            </button>
          ) : undefined
        }
      />

      {showPageAlert && (
        <p role="alert" className="inline-error members-banner-error">
          {actionError}
        </p>
      )}
      {showPageReconcile && (
        <div className="members-reconcile-bar">
          <button
            className="btn btn-secondary"
            type="button"
            onClick={() => void reconcile()}
            disabled={busy !== null}
          >
            <Icon name="refresh" size={16} motion={busy === 'refresh' ? 'spin' : 'none'} />
            <span>{busy === 'refresh' ? '正在核对…' : '刷新成员与权限'}</span>
          </button>
        </div>
      )}

      <div className="members-layout">
        <div className="members-primary-col">
          {loading && <ResourceLoading label="正在读取成员…" />}
          {!loading && error && <ResourceError message={error} retry={reload} />}
          {!loading && !error && !accessLost && data && (
            <section className="member-directory" aria-labelledby="member-list-title">
              <div className="members-directory-head">
                <h2 id="member-list-title" className="members-section-title" ref={headingRef} tabIndex={-1}>
                  成员名录 · {data.length}
                </h2>
                <label
                  className="search-field members-search"
                  data-has-value={query.length > 0 ? 'true' : undefined}
                >
                  <Icon name="search" size={16} />
                  <span className="sr-only">搜索成员</span>
                  <input
                    type="search"
                    value={query}
                    onChange={(event) => setQuery(event.target.value)}
                    placeholder="姓名、用户名或 ID"
                    autoComplete="off"
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                    enterKeyHint="search"
                  />
                  {query.length > 0 && (
                    <button
                      className="members-search-clear"
                      type="button"
                      aria-label="清空搜索"
                      onClick={() => setQuery('')}
                    >
                      <Icon name="close" size={14} />
                    </button>
                  )}
                </label>
              </div>
              {filtered.length === 0 ? (
                <ResourceEmpty
                  title={data.length === 0 ? '暂无成员' : '没有匹配的成员'}
                  description={
                    data.length === 0
                      ? '邀请协作者加入后，将在这里统一查看与管理权限。'
                      : `未找到与「${trimmedQuery}」匹配的成员。`
                  }
                  action={
                    trimmedQuery ? (
                      <button className="btn btn-secondary" type="button" onClick={() => setQuery('')}>
                        清空搜索
                      </button>
                    ) : undefined
                  }
                />
              ) : (
                <GroupedList as="ul" inset="none" className="members-list">
                  {filtered.map((member) => {
                    const displayName = memberDisplayName(member)
                    const manageable = canEdit(member)
                    const platformOwner = member.is_platform_admin || (isPlatformOwner && member.user_id === userId)
                    const identity = (
                      <>
                        <Avatar name={displayName} size="md" className="member-avatar" />
                        <span className="member-identity">
                          <strong className="member-name">{displayName}</strong>
                          <span className="member-meta">
                            {member.username ? `@${member.username} · ` : ''}ID {member.telegram_id}
                          </span>
                          <small className="member-joined">加入于 {formatWorkspaceDate(member.created_at, timezone)}</small>
                        </span>
                        <span className="member-trailing">
                          <span className="member-role" data-owner={platformOwner || member.role === 'owner' ? 'true' : undefined}>
                            {platformOwner ? '平台所有者' : memberRowRoles[member.role]}
                          </span>
                          {manageable && (
                            <span className="member-chevron" aria-hidden="true">
                              <Icon name="next" size={14} />
                            </span>
                          )}
                        </span>
                      </>
                    )

                    return (
                      <li className="member-list-item" key={member.id}>
                        {manageable ? (
                          <button
                            className="member-row member-row--interactive"
                            type="button"
                            aria-label={`管理 ${member.first_name}`}
                            aria-haspopup="dialog"
                            aria-expanded={managing === member.id}
                            onClick={(event) => {
                              manageTriggerRef.current = event.currentTarget
                              setActionError('')
                              setManaging(member.id)
                            }}
                          >
                            {identity}
                          </button>
                        ) : (
                          <div className="member-row">{identity}</div>
                        )}
                      </li>
                    )
                  })}
                </GroupedList>
              )}
            </section>
          )}
        </div>

        <GroupedSection title="更多选项" className="members-extra-section">
          <GroupedList inset="icon">
            <Disclosure summary="角色能做什么" icon="permissions">
              <dl className="members-role-matrix">
                {roleCapabilities.map((item) => (
                  <div className="members-role-matrix-row" key={item.role}>
                    <dt>{item.label}</dt>
                    <dd>{item.summary}</dd>
                  </div>
                ))}
              </dl>
              <p className="members-role-note">平台所有者可管理全部空间。</p>
            </Disclosure>
            {onJoined && !demo && !isPlatformOwner && (
              <Disclosure summary="通过邀请码加入其他空间" icon="key">
                <InvitationEntry onJoined={onJoined} />
              </Disclosure>
            )}
          </GroupedList>
        </GroupedSection>
      </div>

      <AdaptiveSheet
        open={inviting && canInvite}
        onOpenChange={setInviting}
        title="邀请成员"
        description={`${workspaceName} · 生成一次性成员邀请码`}
        size="md"
        bodyClassName="members-invite-sheet-body"
      >
        {inviting && canInvite && (
          <WorkspaceInvitations
            key={`${userId}:${workspaceId}`}
            userId={userId}
            workspaceId={workspaceId}
            workspaceName={workspaceName}
            timezone={timezone}
            onAccessLost={() => {
              setAccessLost(true)
              setData(null)
              setInviting(false)
              setManaging(null)
              setRemoving(null)
              setTransferring(null)
              setActionError('当前权限已变化，请刷新成员与权限。')
            }}
          />
        )}
      </AdaptiveSheet>

      <AdaptiveSheet
        open={memberSheetOpen}
        onOpenChange={(nextOpen) => {
          if (!nextOpen && !pendingRef.current) setManaging(null)
        }}
        title={managedMember ? memberDisplayName(managedMember) : '管理成员'}
        description={
          managedMember
            ? `${managedMember.username ? `@${managedMember.username} · ` : ''}ID ${managedMember.telegram_id} · 当前为${roles[managedMember.role]}`
            : undefined
        }
        size="sm"
        busy={busy !== null}
        finalFocus={manageTriggerRef}
        bodyClassName="members-manage-sheet-body"
      >
        {managedMember && (
          <div className="members-manage-sheet">
            {actionError && (
              <p role="alert" className="inline-error members-sheet-error">
                {actionError}
              </p>
            )}
            {(needsRefresh || accessLost) && (
              <div className="members-sheet-reconcile">
                <button
                  className="btn btn-secondary members-sheet-full-btn"
                  type="button"
                  onClick={() => void reconcile()}
                  disabled={busy !== null}
                >
                  <Icon name="refresh" size={16} motion={busy === 'refresh' ? 'spin' : 'none'} />
                  <span>{busy === 'refresh' ? '正在核对…' : '刷新成员与权限'}</span>
                </button>
              </div>
            )}

            <GroupedSection title="成员角色" className="members-sheet-section">
              <GroupedList inset="none" className="members-sheet-group">
                <GroupedBlock className="member-controls">
                  <label className="sr-only" htmlFor={`role-${managedMember.id}`}>
                    {managedMember.first_name}的角色
                  </label>
                  <div className="members-select-wrap">
                    <select
                      id={`role-${managedMember.id}`}
                      className="members-role-select"
                      value={roleDrafts[managedMember.id] ?? managedMember.role}
                      onChange={(event) =>
                        setRoleDrafts((current) => ({
                          ...current,
                          [managedMember.id]: event.target.value as EditableRole,
                        }))
                      }
                      disabled={writeDisabled}
                    >
                      <option value="viewer">只读成员</option>
                      <option value="operator">操作员</option>
                      <option value="admin">管理员</option>
                    </select>
                    <span className="members-select-chevron" aria-hidden="true">
                      <Icon name="next" size={14} />
                    </span>
                  </div>
                  <button
                    className="btn btn-primary members-save-role-btn"
                    type="button"
                    onClick={() => void changeRole(managedMember)}
                    disabled={
                      writeDisabled ||
                      !roleDrafts[managedMember.id] ||
                      roleDrafts[managedMember.id] === managedMember.role
                    }
                    aria-label={`保存 ${managedMember.first_name} 的角色`}
                  >
                    {busy === managedMember.id ? '正在保存…' : '保存角色'}
                  </button>
                </GroupedBlock>
              </GroupedList>
            </GroupedSection>

            <GroupedSection title="成员操作" className="members-sheet-section">
              <GroupedList inset="icon" className="members-sheet-group">
                <GroupedRow
                  as="button"
                  icon="permissions"
                  title="交接空间所有权"
                  subtitle={isPlatformOwner ? '由对方接任空间所有者，你仍保留平台管理权限' : '由对方接任所有者，你将变为管理员'}
                  disclosure
                  disabled={writeDisabled}
                  aria-label={`转移所有权给 ${managedMember.first_name}`}
                  onClick={() => {
                    setActionError('')
                    setTransferring(managedMember)
                  }}
                />
                <GroupedRow
                  as="button"
                  icon="delete"
                  destructive
                  title="移除成员"
                  subtitle="撤销其对此工作空间的访问权限"
                  disabled={writeDisabled}
                  aria-label={`移除 ${managedMember.first_name}`}
                  onClick={() => {
                    setActionError('')
                    setRemoving(managedMember)
                  }}
                />
              </GroupedList>
            </GroupedSection>
          </div>
        )}
      </AdaptiveSheet>

      <ConfirmSheet
        open={transferring !== null}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeTransfer()
        }}
        title={transferring ? `交接所有权给 ${transferring.first_name}？` : ''}
        description={
          transferring
            ? `Telegram ID ${transferring.telegram_id}（当前为${roles[transferring.role]}）将成为空间所有者。${isPlatformOwner ? '你仍保留平台管理权限' : '你将变为管理员'}，成员与历史数据保留不变。`
            : undefined
        }
        tone="danger"
        confirmLabel={busy === transferring?.id ? '正在交接…' : '确认交接所有权'}
        cancelLabel="取消"
        busy={busy !== null}
        confirmDisabled={writeDisabled}
        className="members-confirm-sheet"
        onConfirm={confirmTransfer}
      >
        {actionError && (
          <p role="alert" className="inline-error members-sheet-error">
            {actionError}
          </p>
        )}
        {needsRefresh && (
          <button
            className="btn btn-secondary members-sheet-full-btn"
            type="button"
            onClick={() => void reconcile()}
            disabled={busy !== null}
          >
            <Icon name="refresh" size={16} motion={busy === 'refresh' ? 'spin' : 'none'} />
            <span>{busy === 'refresh' ? '正在核对…' : '刷新成员与权限'}</span>
          </button>
        )}
      </ConfirmSheet>

      <ConfirmSheet
        open={removing !== null}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) closeRemoval()
        }}
        title={removing ? `移除 ${removing.first_name}？` : ''}
        description={
          removing
            ? `Telegram ID ${removing.telegram_id}（当前为${roles[removing.role]}）将失去此工作空间的访问权限，已有频道、规则和投递记录保留。`
            : undefined
        }
        tone="danger"
        confirmLabel={busy === removing?.id ? '正在移除…' : '确认移除成员'}
        cancelLabel="取消"
        busy={busy !== null}
        confirmDisabled={writeDisabled}
        className="members-confirm-sheet"
        onConfirm={confirmRemoval}
      >
        {actionError && (
          <p role="alert" className="inline-error members-sheet-error">
            {actionError}
          </p>
        )}
        {needsRefresh && (
          <button
            className="btn btn-secondary members-sheet-full-btn"
            type="button"
            onClick={() => void reconcile()}
            disabled={busy !== null}
          >
            <Icon name="refresh" size={16} motion={busy === 'refresh' ? 'spin' : 'none'} />
            <span>{busy === 'refresh' ? '正在核对…' : '刷新成员与权限'}</span>
          </button>
        )}
      </ConfirmSheet>
    </div>
  )
}
