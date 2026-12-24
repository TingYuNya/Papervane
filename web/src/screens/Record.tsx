import { useState } from 'react'
import { useApp } from '../app/context'
import { useRecord } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Delivery } from '../lib/api'
import { momentOf } from '../lib/format'
import { Button, OutLink } from '../ui/Button'
import { Consent } from '../ui/controls'
import { Tile } from '../ui/Icon'
import { Facts, Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { ConfirmSheet } from '../ui/Sheet'
import { Load, Notice, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { statusLook, Thumbs } from './shared'

export function RecordScreen({ id }: { id: string }) {
  const live = useRecord(id)
  return (
    <Screen title="记录详情" small onRefresh={live.refresh}>
      <Load live={live}>{(item) => <Details item={item} />}</Load>
    </Screen>
  )
}

function Details({ item }: { item: Delivery }) {
  const { workspace } = useApp()
  const look = statusLook[item.status]
  const kinds = [item.is_reply && '回复', item.is_quote && '引用', item.is_repost && '转帖'].filter(Boolean).join('、')
  return (
    <>
      <div className="headline">
        <Tile icon={look.icon} tone={look.tone} round size={64} />
        <h2>{look.label}</h2>
        <p>
          {item.x_source_display_name} › {item.channel_title}
        </p>
      </div>
      {item.error_message && <Notice tone={item.status === 'uncertain' ? 'egg' : 'sakura'} icon={look.icon === 'check' ? 'info' : look.icon}>{item.error_message}</Notice>}
      {(item.can_confirm_sent || item.can_retry) && <Review item={item} />}
      <article className="card post">
        <p className="post-text">{item.post_text || '没有正文'}</p>
        <Thumbs media={item.media} />
      </article>
      <Group label="时间">
        <Facts
          items={[
            ['发帖', momentOf(item.x_created_at, workspace.timezone)],
            item.sent_at !== null && ['送达', momentOf(item.sent_at, workspace.timezone)],
            item.next_attempt_at !== null && ['下次发送', momentOf(item.next_attempt_at, workspace.timezone)],
            item.reviewed_at !== null && ['核对', momentOf(item.reviewed_at, workspace.timezone)],
            kinds !== '' && ['类型', kinds],
            item.attempt_count > 1 && ['尝试', `${item.attempt_count} 次`],
          ]}
        />
      </Group>
      <Group label="前往">
        <Row icon="route" tone="peach" title="这个频道的记录" to={`/deliveries?channel=${item.channel_id}`} />
      </Group>
      <div className="pair">
        <OutLink href={item.x_post_url} icon="x">
          原帖
        </OutLink>
        {item.telegram_message_url && (
          <OutLink href={item.telegram_message_url} icon="telegram">
            频道消息
          </OutLink>
        )}
      </div>
    </>
  )
}

/** 结果不明的消息只能由人看过频道后决定，程序不会自己重发。 */
function Review({ item }: { item: Delivery }) {
  const { api, canManage, canOperate } = useApp()
  const live = useRecord(item.id)
  const task = useTask()
  const toast = useToast()
  const [asking, setAsking] = useState<'confirm_sent' | 'retry' | null>(null)
  const [looked, setLooked] = useState(false)
  const unsure = item.status === 'uncertain'
  if (!(unsure ? canManage : canOperate)) return null

  const ask = (action: 'confirm_sent' | 'retry') => {
    setLooked(false)
    task.reset()
    setAsking(action)
  }
  const submit = () =>
    void task.run('review', () => api.review(item, asking!), {
      done: (saved) => {
        live.update(() => saved)
        setAsking(null)
        toast(asking === 'retry' ? '已重新排队' : '已标记为送达')
      },
      // 没成功时先看清最新状态，再决定要不要继续。
      fail: () => void live.refresh(),
    })
  return (
    <section className="card review">
      <h2>{unsure ? '频道里收到了吗？' : '要再发一次吗？'}</h2>
      <div className="pair">
        {item.can_confirm_sent && (
          <Button icon="check" onClick={() => ask('confirm_sent')}>
            收到了
          </Button>
        )}
        {item.can_retry && (
          <Button kind={unsure ? 'soft' : 'primary'} icon="refresh" onClick={() => ask('retry')}>
            {unsure ? '没收到' : '重新发送'}
          </Button>
        )}
      </div>
      <ConfirmSheet
        open={asking !== null}
        onClose={() => setAsking(null)}
        title={asking === 'retry' ? '重新发送' : '标记为送达'}
        confirm={asking === 'retry' ? '重新发送' : '确认收到'}
        busy={task.busy !== ''}
        disabled={!looked || task.unknown}
        onConfirm={submit}
      >
        <Consent checked={looked} onChange={setLooked}>
          {asking === 'retry' ? '我看过频道，这条消息一条都没有出现。' : '我看过频道，这条消息已经完整出现。'}
        </Consent>
        <Problem text={task.error} />
      </ConfirmSheet>
    </section>
  )
}
