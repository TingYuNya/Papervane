import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useApp, useScreen } from '../app/context'
import { useChannels, useRules, useSources } from '../app/queries'
import { Avatar } from '../ui/Avatar'
import { Button, Orb } from '../ui/Button'
import { Segmented, Tag } from '../ui/controls'
import { Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { Empty, Load } from '../ui/states'
import { AddChannelSheet, AddSourceSheet } from './AddSheets'
import { channelReady, channelTrouble, sourceReady, sourceTrouble } from './shared'

type Kind = 'sources' | 'channels'

export function ConnectScreen({ show }: { show: Kind }) {
  const { canManage } = useApp()
  const { entry } = useScreen()
  const navigate = useNavigate()
  const sources = useSources()
  const channels = useChannels()
  const [adding, setAdding] = useState(() => canManage && new URLSearchParams(entry.search).has('add'))
  const live = show === 'sources' ? sources : channels
  const label = show === 'sources' ? '添加 X 账号' : '连接频道'
  const add = canManage && (
    <Button icon="add" onClick={() => setAdding(true)}>
      {label}
    </Button>
  )
  return (
    <Screen
      title="连接"
      onRefresh={live.refresh}
      action={canManage && <Orb icon="add" label={label} onClick={() => setAdding(true)} />}
      head={
        <Segmented
          label="连接类型"
          value={show}
          options={[
            { value: 'sources', label: 'X 账号' },
            { value: 'channels', label: '频道' },
          ]}
          onChange={(next: Kind) => void navigate(`/${next}`, { replace: true })}
        />
      }
    >
      {show === 'sources' ? (
        <Load live={sources}>{(list) => (list.length ? <Sources /> : <Empty title="还没有 X 账号" action={add} tone="mint" />)}</Load>
      ) : (
        <Load live={channels}>{(list) => (list.length ? <Channels /> : <Empty title="还没有频道" action={add} tone="egg" />)}</Load>
      )}
      <AddSourceSheet open={adding && show === 'sources'} onClose={() => setAdding(false)} />
      <AddChannelSheet open={adding && show === 'channels'} onClose={() => setAdding(false)} />
    </Screen>
  )
}

function Sources() {
  const list = useSources().data ?? []
  const rules = useRules().data
  return (
    <Group label="X 账号">
      {list.map((source) => {
        const trouble = sourceTrouble(source)
        const used = rules?.filter((rule) => rule.x_source_id === source.id).length
        return (
          <Row
            key={source.id}
            to={`/sources/${source.id}`}
            lead={<Avatar name={source.display_name} />}
            title={source.display_name}
            note={`@${source.username}${used ? ` · ${used} 条转发` : ''}`}
            value={trouble && <Tag tone={sourceReady(source) ? 'egg' : source.workspace_status === 'disabled' ? 'plain' : 'sakura'}>{trouble}</Tag>}
          />
        )
      })}
    </Group>
  )
}

function Channels() {
  const list = useChannels().data ?? []
  return (
    <Group label="频道">
      {list.map((channel) => {
        const trouble = channelTrouble(channel)
        return (
          <Row
            key={channel.id}
            to={`/channels/${channel.id}`}
            lead={<Avatar name={channel.title} />}
            title={channel.title}
            note={[channel.username && `@${channel.username}`, channel.subscription_count > 0 && `${channel.subscription_count} 条转发`].filter(Boolean).join(' · ') || '还没有转发'}
            value={trouble && <Tag tone={channelReady(channel) ? 'egg' : channel.status === 'disabled' ? 'plain' : 'sakura'}>{trouble}</Tag>}
          />
        )
      })}
    </Group>
  )
}
