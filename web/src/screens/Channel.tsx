import { useState } from 'react'
import { useApp } from '../app/context'
import { useChannel, useRules } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Channel, ChannelDetails, Layout } from '../lib/api'
import { momentOf } from '../lib/format'
import { Avatar } from '../ui/Avatar'
import { Button, LinkButton, OutLink } from '../ui/Button'
import { Option, Tag } from '../ui/controls'
import { Facts, Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { ConfirmSheet, Sheet } from '../ui/Sheet'
import { Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { AddChannelSheet } from './AddSheets'
import { RecordRow } from './Records'
import { channelReady, channelTrouble } from './shared'

export function ChannelScreen({ id }: { id: string }) {
  const live = useChannel(id)
  return (
    <Screen title="频道" small onRefresh={live.refresh}>
      <Load live={live}>{(details) => <Details details={details} />}</Load>
    </Screen>
  )
}

const layouts = { follow: '跟随空间', auto: '图文一起', text_first: '先文后图' }

function Details({ details }: { details: ChannelDetails }) {
  const { channel, can_manage: canEdit, alert_recipient_options: people } = details
  const { api, workspace, canManage } = useApp()
  const live = useChannel(channel.id)
  const rules = (useRules().data ?? []).filter((rule) => rule.channel_id === channel.id)
  const task = useTask()
  const toast = useToast()
  const [picking, setPicking] = useState<'layout' | 'people' | 'remove' | 'rebind' | null>(null)
  const trouble = channelTrouble(channel)
  const off = channel.status === 'disabled'
  const save = (value: Parameters<typeof api.editChannel>[1]) =>
    void task.run('save', () => api.editChannel(channel, value), {
      done: (saved: Channel) => {
        live.update((current) => ({ ...current, channel: saved }))
        setPicking(null)
        toast('已保存')
      },
      fail: () => void live.refresh(),
    })
  const open = (what: typeof picking) => () => {
    task.reset()
    setPicking(what)
  }
  return (
    <>
      <div className="headline">
        <Avatar name={channel.title} size={76} />
        <h2>{channel.title}</h2>
        <p>{channel.username ? `@${channel.username}` : '私密频道'}</p>
      </div>
      {trouble && (
        <Notice
          tone={channelReady(channel) ? 'egg' : 'sakura'}
          icon="warning"
          action={
            canManage && !channelReady(channel) ? (
              <Button small kind="soft" onClick={open('rebind')}>
                重新连接
              </Button>
            ) : undefined
          }
        >
          {trouble}
        </Notice>
      )}
      <Group title="转发自">
        {rules.map((rule) => (
          <Row key={rule.id} to={`/rules/${rule.id}`} lead={<Avatar name={rule.x_source_username} size={36} />} title={`@${rule.x_source_username}`} value={rule.status === 'active' ? '进行中' : '已暂停'} />
        ))}
        {!rules.length && <p className="nothing">还没有转发</p>}
      </Group>
      {!off && (
        <Group title="发帖方式" note={canEdit ? undefined : '只有在机器人里验证过的频道管理员可以修改。'}>
          <Row icon="layout" tone="peach" title="排版" value={layouts[channel.template_layout ?? 'follow']} onClick={canEdit ? open('layout') : undefined} />
          {canEdit && people.length > 1 && <Row icon="bell" tone="egg" title="出问题时通知" value={channel.alert_recipient_user_ids ? `${channel.alert_recipient_user_ids.length} 人` : '全部管理员'} onClick={open('people')} />}
        </Group>
      )}
      {details.recent_deliveries.length > 0 && (
        <section className="group">
          <div className="group-head">
            <h2>最近</h2>
            <LinkButton small kind="plain" to={`/deliveries?channel=${channel.id}`}>
              全部
            </LinkButton>
          </div>
          <ul className="card">
            {details.recent_deliveries.slice(0, 3).map((item) => (
              <li key={item.id}>
                <RecordRow item={item} />
              </li>
            ))}
          </ul>
        </section>
      )}
      <Group label="资料">
        <Facts items={[['最近送达', momentOf(channel.last_sent_at, workspace.timezone)]]} />
      </Group>
      {channel.username && <OutLink href={`https://t.me/${channel.username}`} icon="telegram">打开频道</OutLink>}
      {canManage && channelReady(channel) && (
        <LinkButton icon="add" to={`/rules/new?channel=${channel.id}`}>
          给它新建转发
        </LinkButton>
      )}
      {canEdit && !off && (
        <Button kind="danger" onClick={open('remove')}>
          解除连接
        </Button>
      )}

      <Pick open={picking === 'layout'} title="排版" task={task} onClose={() => setPicking(null)} value={channel.template_layout ?? 'follow'} options={(['follow', 'auto', 'text_first'] as const).map((value) => ({ value, title: layouts[value] }))} onPick={(value) => save({ template_layout: value === 'follow' ? null : (value as Layout) })} />
      <People key={channel.updated_at} open={picking === 'people'} details={details} task={task} onClose={() => setPicking(null)} onSave={(ids) => save({ alert_recipient_user_ids: ids })} />
      <AddChannelSheet open={picking === 'rebind'} onClose={() => setPicking(null)} onAdded={() => void live.refresh()} />
      <ConfirmSheet
        open={picking === 'remove'}
        onClose={() => setPicking(null)}
        title="解除连接？"
        note="会暂停它的全部转发，还在排队的不再发送。已发出的消息不受影响。"
        confirm="解除连接"
        cancel="留着"
        tone="danger"
        busy={task.busy !== ''}
        disabled={task.unknown}
        onConfirm={() =>
          void task.run('remove', () => api.disconnect(channel), {
            done: () => {
              setPicking(null)
              toast('已解除连接')
            },
          })
        }
      >
        <Problem text={task.error} />
      </ConfirmSheet>
    </>
  )
}

type Task = ReturnType<typeof useTask>

/** 单选面板，点一下就保存。 */
export function Pick({ open, title, value, options, onPick, onClose, task }: { open: boolean; title: string; value: string; options: { value: string; title: string }[]; onPick: (value: string) => void; onClose: () => void; task: Task }) {
  return (
    <Sheet open={open} onClose={onClose} title={title} locked={task.busy !== ''}>
      <div className="options" role="radiogroup" aria-label={title}>
        {options.map((option) => (
          <Option key={option.value} type="radio" name={title} title={option.title} checked={option.value === value} disabled={task.busy !== ''} onChange={() => onPick(option.value)} />
        ))}
      </div>
      <Problem text={task.error} />
    </Sheet>
  )
}

function People({ open, details, onSave, onClose, task }: { open: boolean; details: ChannelDetails; onSave: (ids: string[] | null) => void; onClose: () => void; task: Task }) {
  const everyone = details.alert_recipient_options
  const [picked, setPicked] = useState(() => new Set(details.channel.alert_recipient_user_ids ?? everyone.map((person) => person.user_id)))
  const toggle = (id: string, on: boolean) => {
    const next = new Set(picked)
    if (on) next.add(id)
    else next.delete(id)
    setPicked(next)
  }
  return (
    <Sheet
      open={open}
      onClose={onClose}
      title="出问题时通知"
      locked={task.busy !== ''}
      footer={
        <Button busy={task.busy !== ''} onClick={() => onSave(everyone.every((person) => picked.has(person.user_id)) ? null : [...picked])}>
          保存
        </Button>
      }
    >
      <div className="options">
        {everyone.map((person) => (
          <Option key={person.user_id} title={person.first_name} note={person.username && `@${person.username}`} lead={<Avatar name={person.first_name} size={36} />} checked={picked.has(person.user_id)} onChange={(on) => toggle(person.user_id, on)} />
        ))}
      </div>
      {!picked.size && <Tag tone="egg">不会通知任何人</Tag>}
      <Problem text={task.error} />
    </Sheet>
  )
}
