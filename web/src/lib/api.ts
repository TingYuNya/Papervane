export type Role = 'owner' | 'admin' | 'operator' | 'viewer'
export type DeliveryStatus = 'queued' | 'processing' | 'sent' | 'failed' | 'skipped' | 'uncertain'
export type Layout = 'auto' | 'text_first'

export interface User {
  id: string
  telegram_id: number
  first_name: string
  last_name: string | null
  username: string | null
}
export interface Workspace {
  id: string
  name: string
  role: Role
  timezone: string
}
export interface Session {
  user: User
  workspaces: Workspace[]
  current_workspace: Workspace | null
}
export interface Channel {
  id: string
  username: string | null
  title: string
  template_layout: Layout | null
  alert_recipient_user_ids: string[] | null
  bot_can_post: boolean
  status: 'pending_verification' | 'active' | 'permission_lost' | 'disabled'
  subscription_count: number
  consecutive_failures: number
  last_sent_at: string | null
  updated_at: string
}
export interface Recipient {
  user_id: string
  first_name: string
  username: string | null
}
export interface ChannelDetails {
  channel: Channel
  can_manage: boolean
  active_subscription_count: number
  recent_deliveries: Delivery[]
  alert_recipient_options: Recipient[]
}
export interface Source {
  id: string
  username: string
  display_name: string
  source_status: 'pending_verification' | 'active' | 'invalid' | 'disabled'
  workspace_status: 'enabled' | 'disabled'
  collection_issue: string | null
  collection_issue_since: string | null
  created_at: string
  updated_at: string
}
export interface Filters {
  include_originals: boolean
  include_quotes: boolean
  include_replies: boolean
  include_reposts: boolean
  include_images: boolean
  require_image: boolean
  require_video: boolean
}
export interface Rule extends Filters {
  id: string
  /** 超出名额，暂不接收新帖。 */
  route_limited: boolean
  channel_id: string
  channel_title: string
  x_source_id: string
  x_source_username: string
  status: 'active' | 'paused'
  created_at: string
  updated_at: string
}
export interface NewRule extends Filters {
  channel_id: string
  x_source_id: string
}
export interface Media {
  type: string
  preview_url: string | null
  alt_text: string | null
  width: number | null
  height: number | null
}
export interface Delivery {
  id: string
  status: DeliveryStatus
  channel_id: string
  channel_title: string
  x_source_id: string
  x_source_username: string
  x_source_display_name: string
  post_text: string
  content_available: boolean
  x_created_at: string
  is_reply: boolean
  is_quote: boolean
  is_repost: boolean
  media: Media[]
  media_count: number
  attempt_count: number
  next_attempt_at: string | null
  error_message: string | null
  x_post_url: string
  telegram_message_url: string | null
  sent_at: string | null
  created_at: string
  updated_at: string
  reviewed_at: string | null
  review_version: string
  can_confirm_sent: boolean
  can_retry: boolean
}
export interface DeliveryPage {
  items: Delivery[]
  next_cursor: string | null
}
export interface Overview {
  sent_today: number
  delivery_counts: Record<DeliveryStatus, number>
  services: { collector: string; worker: string }
}
export interface PreviewMessage {
  kind: 'text' | 'photo' | 'video' | 'animation' | 'album'
  text: string
  media_types: string[]
}
export interface Preview {
  matched: boolean
  reason: 'matched' | 'post_type_filtered' | 'image_required' | 'video_required' | 'keyword_excluded' | 'keyword_required'
  translation_enabled?: boolean
  media: Media[]
  messages: PreviewMessage[]
}
export interface Impact {
  paused_subscriptions: number
  skipped_deliveries: number
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message)
  }
}

const fallback: Record<number, string> = {
  401: '登录已过期，请重新打开',
  403: '没有操作权限',
  404: '内容不存在，可能已被删除',
  409: '内容已变化，请刷新后再试',
  422: '请检查填写的内容',
  429: '操作太快，请稍后再试',
}

async function send<T>(method: string, path: string, body?: unknown): Promise<T> {
  const advice = method === 'GET' ? '请检查网络后重试' : '请先刷新，核对有没有成功'
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 30_000)
  try {
    const response = await fetch(`/api/v1${path}`, {
      method,
      signal: controller.signal,
      credentials: 'same-origin',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (response.status === 204) return undefined as T
    const reply: unknown = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = (reply as { detail?: unknown } | null)?.detail
      throw new ApiError(response.status, typeof detail === 'string' ? detail : (fallback[response.status] ?? `没有成功，${advice}`))
    }
    if (reply === null) throw new ApiError(502, `服务答复异常，${advice}`)
    return reply as T
  } catch (reason) {
    if (reason instanceof ApiError) throw reason
    throw new ApiError(503, `${controller.signal.aborted ? '等待太久' : '连接中断'}，${advice}`)
  } finally {
    window.clearTimeout(timer)
  }
}

const seen = (updated?: string) => (updated ? `?expected_updated_at=${encodeURIComponent(updated)}` : '')

export const auth = {
  status: () => send<{ bot_url: string }>('GET', '/system/status'),
  me: () => send<Session>('GET', '/auth/me'),
  login: (init_data: string) => send<Session>('POST', '/auth/telegram/mini-app', { init_data }),
  logout: () => send<void>('POST', '/auth/logout'),
}

export interface RecordQuery {
  status?: string
  search?: string
  source_id?: string
  channel_id?: string
  cursor?: string
  limit?: number
}

/** 某个空间的全部接口。改动类操作带上页面看到的更新时间，避免覆盖别人的修改。 */
export function workspaceApi(id: string) {
  const at = `/workspaces/${encodeURIComponent(id)}`
  return {
    overview: () => send<Overview>('GET', `${at}/overview`),
    settings: () => send<{ name: string; timezone: string }>('GET', `${at}/settings`),
    saveSettings: (value: { name?: string; timezone?: string }) => send<{ name: string; timezone: string }>('PATCH', `${at}/settings`, value),
    template: () => send<{ layout: Layout }>('GET', `${at}/template`),
    saveTemplate: (layout: Layout) => send<{ layout: Layout }>('PATCH', `${at}/template`, { layout }),

    channels: () => send<Channel[]>('GET', `${at}/channels`),
    channel: (channel: string) => send<ChannelDetails>('GET', `${at}/channels/${channel}/details`),
    editChannel: (channel: Channel, value: Partial<Pick<Channel, 'template_layout' | 'alert_recipient_user_ids'>>) =>
      send<Channel>('PATCH', `${at}/channels/${channel.id}${seen(channel.updated_at)}`, value),
    disconnect: (channel: Channel) => send<Impact>('POST', `${at}/channels/${channel.id}/disconnect${seen(channel.updated_at)}`, { confirmed: true }),

    sources: () => send<Source[]>('GET', `${at}/x-sources`),
    addSource: (username: string) => send<Source>('POST', `${at}/x-sources`, { username }),
    verifySource: (source: string) => send<Source>('POST', `${at}/x-sources/${source}/verify`),
    enableSource: (source: Source, enabled: boolean) => send<Source>('PATCH', `${at}/x-sources/${source.id}${seen(source.updated_at)}`, { enabled }),
    unfollow: (source: Source) => send<Impact>('POST', `${at}/x-sources/${source.id}/unfollow${seen(source.updated_at)}`, { confirmed: true }),

    rules: () => send<Rule[]>('GET', `${at}/subscriptions`),
    addRule: (rule: NewRule) => send<Rule>('POST', `${at}/subscriptions`, rule),
    editRule: (rule: Rule, value: Partial<Filters> & { status?: Rule['status'] }) => send<Rule>('PATCH', `${at}/subscriptions/${rule.id}${seen(rule.updated_at)}`, value),
    deleteRule: (rule: Rule) => send<void>('DELETE', `${at}/subscriptions/${rule.id}${seen(rule.updated_at)}`),
    preview: (rule: NewRule, sample_delivery_id: string) => send<Preview>('POST', `${at}/subscriptions/preview`, { ...rule, sample_delivery_id }),

    records: (query: RecordQuery) => {
      const params = new URLSearchParams()
      for (const [name, value] of Object.entries(query)) if (value) params.set(name, String(value))
      return send<DeliveryPage>('GET', `${at}/deliveries/page?${params}`)
    },
    record: (delivery: string) => send<Delivery>('GET', `${at}/deliveries/${delivery}`),
    review: (delivery: Delivery, action: 'confirm_sent' | 'retry') =>
      send<Delivery>('POST', `${at}/deliveries/${delivery.id}/review`, {
        action,
        confirm_original_not_sent: action === 'retry',
        expected_review_version: delivery.review_version,
      }),
  }
}
export type WorkspaceApi = ReturnType<typeof workspaceApi>
