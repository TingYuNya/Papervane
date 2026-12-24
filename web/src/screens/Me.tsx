import { useState } from 'react'
import { useApp } from '../app/context'
import { inMiniApp } from '../app/telegram'
import { useTask } from '../app/useTask'
import type { Role } from '../lib/api'
import { Avatar } from '../ui/Avatar'
import { Button, OutLink } from '../ui/Button'
import { Icon } from '../ui/Icon'
import { Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { ConfirmSheet } from '../ui/Sheet'
import { Problem } from '../ui/states'

const roles: Record<Role, string> = { owner: '所有者', admin: '管理员', operator: '操作员', viewer: '只能查看' }

export function MeScreen() {
  const { session, workspace, botUrl, openWorkspace, reloadSession, signOut } = useApp()
  const task = useTask()
  const [leaving, setLeaving] = useState(false)
  const { user } = session
  const name = [user.first_name, user.last_name].filter(Boolean).join(' ')
  return (
    <Screen title="我的" onRefresh={reloadSession}>
      <div className="card profile">
        <Avatar name={name} size={60} />
        <div>
          <h2>{name}</h2>
          <p>{user.username ? `@${user.username}` : roles[workspace.role]}</p>
        </div>
      </div>
      {session.workspaces.length > 1 && (
        <Group title="空间">
          {session.workspaces.map((item) => {
            const here = item.id === workspace.id
            return <Row key={item.id} icon="building" tone={here ? 'peach' : 'plain'} title={item.name} note={roles[item.role]} current={here} onClick={here ? undefined : () => openWorkspace(item.id)} end={here ? <Icon name="check" size={20} /> : undefined} />
          })}
        </Group>
      )}
      <Group label="设置">
        <Row icon="settings" tone="mint" title="空间设置" note={workspace.name} to="/settings/workspace" />
        {botUrl && (
          <OutLink href={botUrl} className="row out" icon={null}>
            <Row icon="telegram" tone="egg" title="机器人" />
          </OutLink>
        )}
      </Group>
      {/* 小程序每次打开都会自动登录，退出没有意义。 */}
      {!inMiniApp() && (
        <Button kind="danger" onClick={() => setLeaving(true)}>
          退出登录
        </Button>
      )}
      <p className="colophon">Papervane</p>
      <ConfirmSheet open={leaving} onClose={() => setLeaving(false)} title="退出登录？" note="转发会照常进行。" confirm="退出" busy={task.busy !== ''} onConfirm={() => void task.run('out', signOut)}>
        <Problem text={task.error} />
      </ConfirmSheet>
    </Screen>
  )
}
