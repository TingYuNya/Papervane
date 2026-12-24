import { useState } from 'react'
import { useApp, useScreen } from '../app/context'
import { useRules, useSources } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Source } from '../lib/api'
import { momentOf } from '../lib/format'
import { Avatar } from '../ui/Avatar'
import { Button, LinkButton, OutLink } from '../ui/Button'
import { Switch } from '../ui/controls'
import { Facts, Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { ConfirmSheet } from '../ui/Sheet'
import { Empty, Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { sourceReady, sourceTrouble } from './shared'

export function SourceScreen({ id }: { id: string }) {
  const live = useSources()
  return (
    <Screen title="X 账号" small onRefresh={live.refresh}>
      <Load live={live}>
        {(list) => {
          const source = list.find((item) => item.id === id)
          return source ? <Details source={source} /> : <Empty title="这个账号已经移除" />
        }}
      </Load>
    </Screen>
  )
}

function Details({ source }: { source: Source }) {
  const { api, workspace, canManage } = useApp()
  const { leave } = useScreen()
  const live = useSources()
  const rules = (useRules().data ?? []).filter((rule) => rule.x_source_id === source.id)
  const task = useTask()
  const toast = useToast()
  const [asking, setAsking] = useState<'off' | 'remove' | null>(null)
  const enabled = source.workspace_status === 'enabled'
  const running = rules.filter((rule) => rule.status === 'active').length
  const trouble = sourceTrouble(source)
  const replace = (saved: Source) => live.update((list) => list.map((item) => (item.id === saved.id ? saved : item)))
  const enable = (on: boolean) =>
    void task.run('enable', () => api.enableSource(source, on), {
      done: (saved) => {
        replace(saved)
        setAsking(null)
        toast(on ? (rules.length ? '已启用，转发需要逐条恢复' : '已启用') : '已停用')
      },
    })
  return (
    <>
      <div className="headline">
        <Avatar name={source.display_name} size={76} />
        <h2>{source.display_name}</h2>
        <p>@{source.username}</p>
      </div>
      {trouble && enabled && (
        <Notice
          tone={sourceReady(source) ? 'egg' : 'sakura'}
          icon="info"
          action={
            canManage && !sourceReady(source) ? (
              <Button small kind="soft" busy={task.busy === 'verify'} onClick={() => void task.run('verify', () => api.verifySource(source.id), { done: (saved) => (replace(saved), toast('已核实')) })}>
                重新核实
              </Button>
            ) : undefined
          }
        >
          {trouble}
        </Notice>
      )}
      <Problem text={asking ? '' : task.error} />
      <Group label="状态">
        <Row icon="switch" tone="matcha" title="读取新帖" end={<Switch label="读取新帖" checked={enabled} disabled={!canManage} busy={task.busy === 'enable'} onChange={(on) => (on || !running ? enable(on) : setAsking('off'))} />} />
        <Facts items={[['添加', momentOf(source.created_at, workspace.timezone)]]} />
      </Group>
      <Group title="转发到">
        {rules.map((rule) => (
          <Row key={rule.id} to={`/rules/${rule.id}`} lead={<Avatar name={rule.channel_title} size={36} />} title={rule.channel_title} value={rule.status === 'active' ? '进行中' : '已暂停'} />
        ))}
        {!rules.length && <p className="nothing">还没有转发</p>}
      </Group>
      <div className="pair">
        <OutLink href={`https://x.com/${source.username}`} icon="x">
          主页
        </OutLink>
        <LinkButton kind="soft" icon="record" to={`/deliveries?source=${source.id}`}>
          记录
        </LinkButton>
      </div>
      {canManage && sourceReady(source) && (
        <LinkButton icon="add" to={`/rules/new?source=${source.id}`}>
          用它新建转发
        </LinkButton>
      )}
      {canManage && (
        <Button kind="danger" onClick={() => setAsking('remove')}>
          取消关注
        </Button>
      )}
      <ConfirmSheet
        open={asking === 'off'}
        onClose={() => setAsking(null)}
        title="停止读取？"
        note={`会同时暂停 ${running} 条转发。`}
        confirm="停止"
        busy={task.busy !== ''}
        disabled={task.unknown}
        onConfirm={() => enable(false)}
      >
        <Problem text={task.error} />
      </ConfirmSheet>
      <ConfirmSheet
        open={asking === 'remove'}
        onClose={() => setAsking(null)}
        title="取消关注？"
        note={running ? `会暂停 ${running} 条转发，还在排队的不再发送。` : '还在排队的不再发送。'}
        confirm="取消关注"
        cancel="留着"
        tone="danger"
        busy={task.busy !== ''}
        disabled={task.unknown}
        onConfirm={() =>
          void task.run('remove', () => api.unfollow(source), {
            done: () => {
              setAsking(null)
              toast('已取消关注')
              leave()
            },
          })
        }
      >
        <Problem text={task.error} />
      </ConfirmSheet>
    </>
  )
}
