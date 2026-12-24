import { useState } from 'react'
import { useApp, useScreen } from '../app/context'
import { useRules, useSources } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Filters, Rule } from '../lib/api'
import { momentOf, summaryOf } from '../lib/format'
import { useDraft } from '../lib/unsavedChanges'
import { Avatar } from '../ui/Avatar'
import { Button, LinkButton } from '../ui/Button'
import { Switch } from '../ui/controls'
import { Facts, Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { ConfirmSheet } from '../ui/Sheet'
import { Empty, Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { PreviewButton } from './Preview'
import { FilterForm, hasType } from './shared'

const keys = ['include_originals', 'include_quotes', 'include_replies', 'include_reposts', 'include_images', 'require_image', 'require_video'] as const

export function RuleScreen({ id }: { id: string }) {
  const live = useRules()
  const rule = live.data?.find((item) => item.id === id)
  // 内容设置变了才重新开始编辑，单纯开关状态不丢草稿。
  if (rule) return <Editor key={keys.map((name) => Number(rule[name])).join('')} rule={rule} />
  return (
    <Screen title="转发" small onRefresh={live.refresh}>
      <Load live={live}>{() => <Empty title="这条转发已经删除" />}</Load>
    </Screen>
  )
}

function Editor({ rule }: { rule: Rule }) {
  const { api, workspace, canManage, canOperate } = useApp()
  const { leave } = useScreen()
  const live = useRules()
  const source = useSources().data?.find((item) => item.id === rule.x_source_id)
  const name = source?.display_name ?? `@${rule.x_source_username}`
  const task = useTask()
  const toast = useToast()
  const [filters, setFilters] = useState<Filters>(() => Object.fromEntries(keys.map((key) => [key, rule[key]])) as unknown as Filters)
  const [removing, setRemoving] = useState(false)
  const dirty = keys.some((key) => filters[key] !== rule[key])
  const release = useDraft(dirty)
  const on = rule.status === 'active'
  const replace = (saved: Rule) => live.update((list) => list.map((item) => (item.id === saved.id ? saved : item)))

  const toggle = (next: boolean) =>
    void task.run('switch', () => api.editRule(rule, { status: next ? 'active' : 'paused' }), {
      done: (saved) => {
        replace(saved)
        toast(next ? '已恢复，从新帖开始' : '已暂停')
      },
      fail: () => void live.refresh(),
    })
  const save = () =>
    void task.run('save', () => api.editRule(rule, filters), {
      done: (saved) => {
        release()
        replace(saved)
        toast('已保存')
      },
      fail: () => void live.refresh(),
    })
  return (
    <Screen
      title="转发"
      small
      onRefresh={dirty ? undefined : live.refresh}
      foot={
        dirty && (
          <Button busy={task.busy === 'save'} disabled={!hasType(filters)} onClick={save}>
            保存
          </Button>
        )
      }
    >
      <div className="headline">
        <span className="route-line big">
          <Avatar name={name} size={68} />
          <span className="trail" data-on={(on && !rule.route_limited) || undefined} />
          <Avatar name={rule.channel_title} size={68} />
        </span>
        <h2>
          {name} › {rule.channel_title}
        </h2>
        <p>{summaryOf(rule)}</p>
      </div>
      {rule.route_limited && <Notice tone="egg">超出名额，暂不接收新帖。删除其他转发后会自动恢复。</Notice>}
      <Problem text={removing ? '' : task.error} />
      <Group label="状态">
        <Row icon={on ? 'play' : 'pause'} tone={on ? 'matcha' : 'plain'} title={on ? '进行中' : '已暂停'} end={<Switch label="转发" checked={on} busy={task.busy === 'switch'} disabled={on ? !canOperate : !canManage} onChange={toggle} />} />
      </Group>
      <FilterForm value={filters} onChange={setFilters} disabled={!canManage || task.busy !== ''} />
      {canManage && <PreviewButton rule={{ ...filters, x_source_id: rule.x_source_id, channel_id: rule.channel_id }} />}
      <Group title="相关">
        <Row lead={<Avatar name={name} size={36} />} title={name} to={`/sources/${rule.x_source_id}`} />
        <Row lead={<Avatar name={rule.channel_title} size={36} />} title={rule.channel_title} to={`/channels/${rule.channel_id}`} />
        <Facts items={[['新建', momentOf(rule.created_at, workspace.timezone)]]} />
      </Group>
      <LinkButton kind="soft" icon="record" to={`/deliveries?source=${rule.x_source_id}&channel=${rule.channel_id}`}>
        转发记录
      </LinkButton>
      {canManage && (
        <Button kind="danger" onClick={() => setRemoving(true)}>
          删除转发
        </Button>
      )}
      <ConfirmSheet
        open={removing}
        onClose={() => setRemoving(false)}
        title="删除这条转发？"
        note="账号、频道和已有记录都会保留。"
        confirm="删除"
        cancel="留着"
        tone="danger"
        busy={task.busy !== ''}
        disabled={task.unknown}
        onConfirm={() =>
          void task.run('delete', () => api.deleteRule(rule), {
            done: () => {
              release()
              setRemoving(false)
              toast('已删除')
              leave()
            },
          })
        }
      >
        <Problem text={task.error} />
      </ConfirmSheet>
    </Screen>
  )
}
