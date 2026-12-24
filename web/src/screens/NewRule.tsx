import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useApp, useScreen } from '../app/context'
import { useBackHandler } from '../app/navigation'
import { useChannels, useRules, useSources } from '../app/queries'
import { haptic } from '../app/telegram'
import { useTask } from '../app/useTask'
import type { Filters } from '../lib/api'
import { useDraft } from '../lib/unsavedChanges'
import { Avatar } from '../ui/Avatar'
import { Button } from '../ui/Button'
import { Option } from '../ui/controls'
import { Icon } from '../ui/Icon'
import { Screen } from '../ui/Screen'
import { Empty, Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { AddChannelSheet, AddSourceSheet } from './AddSheets'
import { PreviewButton } from './Preview'
import { channelReady, channelTrouble, FilterForm, hasType, sourceReady, sourceTrouble } from './shared'

const steps = [
  { label: 'X 账号', title: '转发谁的帖子' },
  { label: '频道', title: '发到哪个频道' },
  { label: '内容', title: '转发哪些内容' },
]
const defaults: Filters = { include_originals: true, include_quotes: true, include_replies: false, include_reposts: false, include_images: true, require_image: false, require_video: false }

export function NewRuleScreen() {
  const { api, canManage } = useApp()
  const { entry, active, back } = useScreen()
  const navigate = useNavigate()
  const toast = useToast()
  const task = useTask()
  const sources = useSources()
  const channels = useChannels()
  const rules = useRules()
  const [preset] = useState(() => new URLSearchParams(entry.search))
  const [source, setSource] = useState(preset.get('source') ?? '')
  const [channel, setChannel] = useState(preset.get('channel') ?? '')
  const [step, setStep] = useState(source ? 1 : 0)
  const [forward, setForward] = useState(true)
  const [filters, setFilters] = useState(defaults)
  const [adding, setAdding] = useState(false)
  const release = useDraft(step > 0 || (source !== '' && !preset.has('source')))

  const go = (next: number) => {
    setForward(next > step)
    setStep(next)
    task.reset()
  }
  // 返回键先退回上一步，第一步再离开。
  useBackHandler(active && step > 0 && task.busy === '', () => go(step - 1))
  if (!canManage) return <Screen title="新建转发" small>{<Empty title="没有新建权限" note="请联系空间管理员。" />}</Screen>

  const taken = (sourceId: string, channelId: string) => rules.data?.some((rule) => rule.x_source_id === sourceId && rule.channel_id === channelId)
  const ready = [
    sources.data?.some((item) => item.id === source && sourceReady(item)),
    channels.data?.some((item) => item.id === channel && channelReady(item)) && !taken(source, channel),
    hasType(filters),
  ][step]
  const submit = () =>
    void task.run('create', () => api.addRule({ ...filters, x_source_id: source, channel_id: channel }), {
      done: () => {
        release()
        toast('已开始，从新帖起转发')
        void navigate('/', { replace: true })
      },
      fail: () => void rules.refresh(),
    })

  return (
    <Screen
      title="新建转发"
      small
      onBack={back}
      foot={
        <Button disabled={!ready || task.unknown} busy={task.busy !== ''} onClick={() => (step < 2 ? (haptic.tap(), go(step + 1)) : submit())}>
          {step < 2 ? '下一步' : '开始转发'}
        </Button>
      }
    >
      <ol className="progress" aria-label="步骤">
        {steps.map((item, index) => (
          <li key={item.label} data-state={index < step ? 'done' : index === step ? 'now' : 'later'} aria-current={index === step ? 'step' : undefined}>
            <button type="button" disabled={index >= step || task.busy !== ''} onClick={() => go(index)}>
              <span className="step-mark num">{index < step ? <Icon name="check" size={20} /> : index + 1}</span>
              {item.label}
            </button>
          </li>
        ))}
      </ol>
      <div key={step} className="step" data-from={forward ? 'right' : 'left'}>
        <h2 className="step-title">{steps[step]!.title}</h2>
        {step === 0 && (
          <Load live={sources}>
            {(list) => (
              <div className="options" role="radiogroup" aria-label="X 账号">
                {list.map((item) => (
                  <Option key={item.id} type="radio" name="source" checked={item.id === source} disabled={!sourceReady(item)} onChange={() => setSource(item.id)} lead={<Avatar name={item.display_name} size={48} />} title={item.display_name} note={sourceReady(item) ? `@${item.username}` : sourceTrouble(item)} />
                ))}
                <AddRow label="添加 X 账号" onClick={() => setAdding(true)} />
              </div>
            )}
          </Load>
        )}
        {step === 1 && (
          <Load live={channels}>
            {(list) => (
              <div className="options" role="radiogroup" aria-label="频道">
                {list
                  .filter((item) => item.status !== 'disabled')
                  .map((item) => {
                    const used = taken(source, item.id)
                    return <Option key={item.id} type="radio" name="channel" checked={item.id === channel && !used} disabled={used || !channelReady(item)} onChange={() => setChannel(item.id)} lead={<Avatar name={item.title} size={48} />} title={item.title} note={used ? '已经在转发了' : channelReady(item) ? (item.username ? `@${item.username}` : '私密频道') : channelTrouble(item)} />
                  })}
                <AddRow label="连接新频道" onClick={() => setAdding(true)} />
              </div>
            )}
          </Load>
        )}
        {step === 2 && (
          <>
            <FilterForm value={filters} onChange={setFilters} disabled={task.busy !== ''} />
            <PreviewButton rule={{ ...filters, x_source_id: source, channel_id: channel }} />
            {task.unknown && <Notice tone="egg" icon="question">结果还不确定。请回到首页，看看这条转发有没有出现。</Notice>}
          </>
        )}
        <Problem text={task.error} />
      </div>
      <AddSourceSheet open={adding && step === 0} onClose={() => setAdding(false)} onAdded={(item) => setSource(item.id)} />
      <AddChannelSheet open={adding && step === 1} onClose={() => setAdding(false)} onAdded={(item) => setChannel(item.id)} />
    </Screen>
  )
}

function AddRow({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button type="button" className="add-row" onClick={onClick}>
      <span>
        <Icon name="add" size={24} />
      </span>
      {label}
    </button>
  )
}
