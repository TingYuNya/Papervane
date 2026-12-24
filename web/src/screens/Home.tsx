import { Link } from 'react-router-dom'
import { useApp } from '../app/context'
import { refreshAll } from '../app/data'
import { useChannels, useOverview, useRules, useSources } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Rule } from '../lib/api'
import { summaryOf } from '../lib/format'
import { Avatar } from '../ui/Avatar'
import { LinkButton, Orb } from '../ui/Button'
import { Switch } from '../ui/controls'
import { Icon } from '../ui/Icon'
import { Mascot } from '../ui/Mascot'
import { Screen } from '../ui/Screen'
import { Empty, Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { channelReady, sourceReady } from './shared'

export function HomeScreen() {
  const { canManage } = useApp()
  const overview = useOverview()
  const rules = useRules()
  const counts = overview.data?.delivery_counts
  const stopped = overview.data?.services.collector === 'stale' || overview.data?.services.worker === 'stale'
  const waiting = (counts?.queued ?? 0) + (counts?.processing ?? 0)
  return (
    <Screen title="转发" onRefresh={refreshAll} action={canManage && <Orb icon="add" label="新建转发" to="/rules/new" />}>
      {stopped && <Notice tone="sakura" icon="warning">转发服务暂时没有动静，新帖会晚一些送达。</Notice>}
      <section className="hero" aria-label="今天">
        <div>
          <p>今天送达</p>
          <p className="hero-count num">
            {overview.data?.sent_today ?? '–'}
            <small>条</small>
          </p>
          <div className="hero-chips">
            {waiting > 0 && <Link to="/deliveries?status=queued">排队 {waiting}</Link>}
            {Boolean(counts?.uncertain) && <Link to="/deliveries?status=uncertain">待核对 {counts?.uncertain}</Link>}
          </div>
        </div>
        <Mascot size={128} mood={counts?.uncertain ? 'worry' : 'smile'} />
      </section>
      <Load live={rules}>
        {(list) =>
          list.length ? (
            <section className="routes">
              <div className="section-head">
                <h2>我的转发</h2>
                <span>{list.length} 条</span>
              </div>
              {list.map((rule) => (
                <RouteCard key={rule.id} rule={rule} />
              ))}
            </section>
          ) : canManage ? (
            <Steps />
          ) : (
            <Empty title="还没有转发" />
          )
        }
      </Load>
    </Screen>
  )
}

/** 第一次使用：按先后顺序一步步来，只突出当前这一步。 */
function Steps() {
  const channels = useChannels()
  const sources = useSources()
  if (!channels.data || !sources.data) return null
  const steps = [
    { title: '连接频道', done: channels.data.some(channelReady), to: '/channels?add=1' },
    { title: '添加 X 账号', done: sources.data.some(sourceReady), to: '/sources?add=1' },
    { title: '开始转发', done: false, to: '/rules/new' },
  ]
  const now = steps.findIndex((step) => !step.done)
  return (
    <section className="steps-card">
      <h2>三步开始</h2>
      <ol>
        {steps.map((step, index) => (
          <li key={step.title} data-state={step.done ? 'done' : index === now ? 'now' : 'later'} aria-current={index === now ? 'step' : undefined}>
            <span className="step-mark num">{step.done ? <Icon name="check" size={20} /> : index + 1}</span>
            {step.title}
            {step.done && <span className="sr">，已完成</span>}
          </li>
        ))}
      </ol>
      <LinkButton to={steps[now]!.to}>{steps[now]!.title}</LinkButton>
    </section>
  )
}

function RouteCard({ rule }: { rule: Rule }) {
  const { api, canManage, canOperate } = useApp()
  const sources = useSources()
  const live = useRules()
  const task = useTask()
  const toast = useToast()
  const source = sources.data?.find((item) => item.id === rule.x_source_id)
  const name = source?.display_name || `@${rule.x_source_username}`
  const on = rule.status === 'active'
  const toggle = (next: boolean) =>
    void task.run('switch', () => api.editRule(rule, { status: next ? 'active' : 'paused' }), {
      done: (saved) => {
        live.update((list) => list.map((item) => (item.id === saved.id ? saved : item)))
        toast(next ? '已恢复，从新帖开始' : '已暂停')
      },
      fail: () => void live.refresh(),
    })
  return (
    <article className="route" data-off={!on || undefined}>
      <Link to={`/rules/${rule.id}`} className="route-link">
        <span className="route-line" aria-hidden="true">
          <Avatar name={name} size={46} />
          <span className="trail" data-on={(on && !rule.route_limited) || undefined} />
          <Avatar name={rule.channel_title} size={46} />
        </span>
        <span className="route-name">
          {name}
          <Icon name="next" size={15} />
          {rule.channel_title}
        </span>
        <span className="route-note">{rule.route_limited ? '超出名额，暂不接收新帖' : summaryOf(rule)}</span>
      </Link>
      <Switch label={`${name} 到 ${rule.channel_title}`} checked={on} busy={task.busy !== ''} disabled={on ? !canOperate : !canManage} onChange={toggle} />
      <Problem text={task.error} />
    </article>
  )
}
