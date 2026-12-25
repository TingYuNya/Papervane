import type { DeliveryStatus, Filters, Media, Source, Channel } from '../lib/api'
import { safeImage } from '../lib/format'
import { Option, Segmented, Switch } from '../ui/controls'
import { Icon, type IconName, type Tone } from '../ui/Icon'
import { Group, Row } from '../ui/List'

export const statusLook: Record<DeliveryStatus, { label: string; icon: IconName; tone: Tone }> = {
  queued: { label: '排队', icon: 'clock', tone: 'plain' },
  processing: { label: '发送中', icon: 'forward', tone: 'mint' },
  sent: { label: '送达', icon: 'check', tone: 'matcha' },
  failed: { label: '没发出', icon: 'warning', tone: 'sakura' },
  skipped: { label: '跳过', icon: 'skip', tone: 'plain' },
  uncertain: { label: '待核对', icon: 'question', tone: 'egg' },
}

/** 账号现在有什么问题。空表示正常。 */
export function sourceTrouble(source: Source): string {
  if (source.workspace_status === 'disabled') return '已停用'
  if (source.source_status === 'pending_verification') return '等待核实'
  if (source.source_status !== 'active') return '账号无法读取'
  switch (source.collection_issue) {
    case null:
      return ''
    case 'history_gap':
      return '有一段旧帖没读到'
    case 'backfill':
      return '正在补读旧帖'
    case 'rate_limited':
      return '读取过于频繁，稍后继续'
    case 'backup_source':
      return '正用备用来源，可能有遗漏'
    case 'account_missing':
      return '查不到这个账号，可能已改名'
    case 'account_denied':
      return '账号受保护或已停用'
    default:
      return '暂时读不到，会自动重试'
  }
}

export function channelTrouble(channel: Channel): string {
  if (channel.status === 'disabled') return '已解除'
  if (channel.status === 'pending_verification') return '等待验证'
  if (channel.status === 'permission_lost' || !channel.bot_can_post) return '没有发帖权限'
  return channel.consecutive_failures > 0 ? `连续 ${channel.consecutive_failures} 条没发出` : ''
}

export const channelReady = (channel: Channel) => channel.status === 'active' && channel.bot_can_post
export const sourceReady = (source: Source) => source.workspace_status === 'enabled' && source.source_status === 'active'

const types = [
  { key: 'include_originals', title: '原帖', icon: 'post' },
  { key: 'include_quotes', title: '引用', icon: 'quote' },
  { key: 'include_replies', title: '回复', icon: 'reply' },
  { key: 'include_reposts', title: '转帖', icon: 'repeat' },
] as const

type Need = 'any' | 'image' | 'video' | 'both'

export const hasType = (value: Filters) => types.some(({ key }) => value[key])

/** 选择转发哪些内容。新建和修改共用。 */
export function FilterForm({ value, onChange, disabled }: { value: Filters; onChange: (next: Filters) => void; disabled?: boolean }) {
  const need: Need = value.require_image ? (value.require_video ? 'both' : 'image') : value.require_video ? 'video' : 'any'
  const options: { value: Need; label: string }[] = [
    { value: 'any', label: '都要' },
    { value: 'image', label: '有图' },
    { value: 'video', label: '有视频' },
  ]
  // 机器人里可以设成「有图且有视频」，这里原样保留。
  if (need === 'both') options.push({ value: 'both', label: '图和视频' })
  return (
    <>
      <fieldset className="types" disabled={disabled}>
        <legend>帖子类型</legend>
        <div className="types-grid">
          {types.map(({ key, title, icon }) => (
            <Option key={key} checked={value[key]} disabled={disabled} onChange={(on) => onChange({ ...value, [key]: on })} lead={<Icon name={icon} size={22} tint={value[key] ? 'var(--peach-2)' : 'var(--dash)'} />} title={title} />
          ))}
        </div>
        {!hasType(value) && (
          <p className="field-note" data-bad role="alert">
            至少选一种
          </p>
        )}
      </fieldset>
      <div className="block">
        <h2 className="block-title">只要带附件的</h2>
        <Segmented
          label="附件要求"
          options={options}
          value={need}
          disabled={disabled}
          onChange={(next) => onChange({ ...value, require_image: next === 'image' || next === 'both', require_video: next === 'video' || next === 'both' })}
        />
      </div>
      <Group label="附件">
        <Row
          icon="photo"
          tone="mint"
          title="附上图片和视频"
          end={<Switch label="附上图片和视频" checked={value.include_images} disabled={disabled} onChange={(on) => onChange({ ...value, include_images: on })} />}
        />
      </Group>
    </>
  )
}

export function Thumbs({ media }: { media: Media[] }) {
  if (!media.length) return null
  return (
    <ul className="thumbs" data-count={Math.min(media.length, 4)}>
      {media.map((item, index) => {
        const url = safeImage(item.preview_url)
        const kind = item.type === 'photo' ? '图片' : '视频'
        return (
          <li key={index}>
            <Icon name={item.type === 'photo' ? 'photo' : 'video'} size={28} tint="var(--mint-2)" />
            {url && <img src={url} alt={item.alt_text ?? kind} loading="lazy" decoding="async" onError={(event) => event.currentTarget.remove()} />}
            {!url && <span className="sr">{kind}</span>}
          </li>
        )
      })}
    </ul>
  )
}

