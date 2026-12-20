export type XCollectorProvider = 'fxtwitter' | 'rss' | 'x_api' | 'auto'
export type WorkspaceXCredentialMode = 'official_api' | 'no_api_public' | 'no_api_rss' | 'hybrid'
export type OverviewServiceStatus = 'polling' | 'connected' | 'disconnected' | 'fresh' | 'stale' | 'never_observed' | 'unavailable'

export interface SystemStatus {
  service: string
  status: 'available'
  mode: 'authenticated_dashboard'
  external_delivery: 'available' | 'configuration_pending'
  x_collector_provider?: XCollectorProvider
  x_credentials_required?: boolean
}

export type WorkspaceRole = 'owner' | 'admin' | 'operator' | 'viewer'
export type ChannelStatus = 'pending_verification' | 'active' | 'permission_lost' | 'disabled'
export type XSourceStatus = 'pending_verification' | 'active' | 'invalid' | 'disabled'
export type WorkspaceSourceStatus = 'enabled' | 'disabled'
export type SubscriptionStatus = 'paused' | 'active'
export type DeliveryStatus = 'queued' | 'processing' | 'sent' | 'failed' | 'skipped' | 'uncertain'

export interface MediaPreview {
  type: string
  url?: string | null
  preview_url?: string | null
  alt_text?: string | null
  width?: number | null
  height?: number | null
}

export interface DeliveryRecord {
  id: string
  status: DeliveryStatus
  channel_id: string
  channel_title: string
  channel_username: string | null
  x_source_id: string
  x_source_username: string
  x_source_display_name: string
  x_post_id: string
  post_text: string
  x_created_at: string
  received_at: string
  is_reply: boolean
  is_quote: boolean
  is_repost: boolean
  media_count: number
  media?: MediaPreview[]
  include_images: boolean
  attempt_count: number
  next_attempt_at: string | null
  last_error_code: string | null
  error_message: string | null
  telegram_message_id: number | null
  previous_telegram_message_id: number | null
  x_post_url: string
  telegram_message_url: string | null
  enqueued_at: string | null
  sent_at?: string | null
  created_at: string
  updated_at: string
  review_action: string | null
  reviewed_by_user_id: string | null
  reviewed_at: string | null
  review_version?: string
  can_confirm_sent: boolean
  can_retry: boolean
}


export interface AuthUser {
  id: string
  telegram_id: number
  first_name: string
  last_name: string | null
  username: string | null
  photo_url: string | null
  is_platform_admin: boolean
  is_platform_owner?: boolean
  account_role?: 'owner' | 'admin' | 'member' | 'pending'
}

export interface AuthWorkspace {
  id: string
  name: string
  role: WorkspaceRole
  timezone?: string
}

export interface AuthSession {
  user: AuthUser
  workspaces: AuthWorkspace[]
  current_workspace: AuthWorkspace | null
}

export interface TelegramChannel {
  avatar_url?: string | null
  consecutive_failures?: number | null
  subscription_count?: number | null
  last_sent_at?: string | null
  id: string
  telegram_chat_id: number
  username: string | null
  title: string
  timezone: string
  bot_can_post: boolean
  status: ChannelStatus
  last_permission_checked_at: string | null
  permission_lost_at: string | null
  created_at: string
  updated_at: string
}

export interface XSource {
  avatar_url?: string | null
  id: string
  x_user_id: string | null
  username: string
  display_name: string
  source_status: XSourceStatus
  workspace_status: WorkspaceSourceStatus
  collection_issue?: 'history_gap' | 'backfill' | 'source_unavailable' | 'rate_limited' | 'storage_error' | null
  collection_issue_since?: string | null
  created_at: string
  updated_at: string
}

export interface Subscription {
  id: string
  channel_id: string
  channel_title: string
  x_source_id: string
  x_source_username: string
  include_originals: boolean
  include_quotes: boolean
  include_replies: boolean
  include_reposts: boolean
  include_images: boolean
  require_image?: boolean
  require_video?: boolean
  status: SubscriptionStatus
  created_at: string
  updated_at: string
}

export interface SubscriptionCreate {
  require_image?: boolean
  require_video?: boolean
  channel_id: string
  x_source_id: string
  include_originals: boolean
  include_quotes: boolean
  include_replies: boolean
  include_reposts: boolean
  include_images: boolean
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

const httpErrors: Record<number, string> = {
  401: '登录已过期，请重新登录',
  403: '没有操作权限，请联系工作空间管理员',
  404: '记录不存在或已无访问权限，请刷新核对',
  409: '记录已变化，请刷新后重新核对',
  422: '请检查填写的内容和格式',
  429: '请求过于频繁，请稍后再试',
}

function errorDetail(detail: unknown, fallback: string) {
  if (typeof detail !== 'string') return fallback
  const message = detail.trim()
  if (!message || message.length > 180 || !/[\u3400-\u9fff]/.test(message)
    || /https?:\/\/|[\r\n<>]|(?:token|secret|password|api[_-]?key|authorization|init_data|密钥|密码)\s*[:=：]|bearer\s+\S{8,}|[\w-]{24,}/i.test(message)) return fallback
  return message
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const writing = !!init?.method && init.method !== 'GET'
  const guidance = writing ? '请先刷新核对操作结果，避免重复提交' : '请检查网络后重试'
  const controller = new AbortController()
  const abort = () => controller.abort()
  const timeout = window.setTimeout(abort, path.endsWith('/send') ? 90_000 : 30_000)
  if (init?.signal?.aborted) abort()
  init?.signal?.addEventListener('abort', abort, { once: true })
  try {
    const response = await fetch(path, {
      ...init,
      signal: controller.signal,
      credentials: 'include',
      headers: {
        Accept: 'application/json',
        ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
        ...init?.headers,
      },
    })
    if (!response.ok) {
      const body = await response.json().catch(() => null) as { detail?: unknown } | null
      const fallback = httpErrors[response.status] ?? `请求失败，${guidance}`
      throw new ApiError(response.status, errorDetail(body?.detail, fallback))
    }
    if (response.status === 204) return undefined as T
    return await response.json() as T
  } catch (reason) {
    if (reason instanceof ApiError) throw reason
    if (controller.signal.aborted) throw new ApiError(504, `请求超时，${guidance}`)
    if (reason instanceof SyntaxError) throw new ApiError(502, `服务响应格式异常，${guidance}`)
    throw new ApiError(503, `连接中断，${guidance}`)
  } finally {
    window.clearTimeout(timeout)
    init?.signal?.removeEventListener('abort', abort)
  }
}

function workspacePath(workspaceId: string, resource: string) {
  return `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/${resource}`
}

export function fetchSystemStatus(): Promise<SystemStatus> {
  return request<SystemStatus>('/api/v1/system/status')
}

export function fetchCurrentSession(): Promise<AuthSession> {
  return request<AuthSession>('/api/v1/auth/me')
}

export function loginWithTelegramMiniApp(initData: string): Promise<AuthSession> {
  return request<AuthSession>('/api/v1/auth/telegram/mini-app', {
    method: 'POST',
    body: JSON.stringify({ init_data: initData }),
  })
}

export function loginWithDemo(): Promise<AuthSession> {
  return request<AuthSession>('/api/v1/auth/demo', { method: 'POST' })
}

export function logout(): Promise<void> {
  return request<void>('/api/v1/auth/logout', { method: 'POST' })
}

export function fetchChannels(workspaceId: string): Promise<TelegramChannel[]> {
  return request<TelegramChannel[]>(workspacePath(workspaceId, 'channels'))
}

export function fetchXSources(workspaceId: string): Promise<XSource[]> {
  return request<XSource[]>(workspacePath(workspaceId, 'x-sources'))
}

export function sourceUsername(input: string): string | null {
  const value = input.trim()
  if (value.length > 2048 || /[\\\s]/.test(value)) return null
  const handle = value.match(/^@?([A-Za-z0-9_]{1,15})$/)?.[1]
    ?? value.match(/^(?:https:\/\/)?(?:www\.)?(?:x|twitter)\.com(?::443)?\/+@?([A-Za-z0-9_]{1,15})\/*(?:[?#].*)?$/i)?.[1]
  return handle?.toLowerCase() ?? null
}

export async function createXSource(workspaceId: string, username: string): Promise<XSource> {
  const handle = sourceUsername(username)
  if (!handle) throw new ApiError(422, '请填写 1 至 15 位字母、数字或下划线组成的 X 用户名，或 HTTPS 主页链接，不支持帖子链接。')
  return request<XSource>(workspacePath(workspaceId, 'x-sources'), {
    method: 'POST',
    body: JSON.stringify({ username: username.includes('/') ? handle : username.trim() }),
  })
}

export function setXSourceEnabled(workspaceId: string, sourceId: string, enabled: boolean): Promise<XSource> {
  return request<XSource>(workspacePath(workspaceId, `x-sources/${encodeURIComponent(sourceId)}`), {
    method: 'PATCH',
    body: JSON.stringify({ enabled }),
  })
}

export function fetchSubscriptions(workspaceId: string): Promise<Subscription[]> {
  return request<Subscription[]>(workspacePath(workspaceId, 'subscriptions'))
}

export function createSubscription(workspaceId: string, payload: SubscriptionCreate): Promise<Subscription> {
  return request<Subscription>(workspacePath(workspaceId, 'subscriptions'), {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function updateSubscription(workspaceId: string, subscriptionId: string, payload: Pick<Subscription, 'include_originals' | 'include_quotes' | 'include_replies' | 'include_reposts' | 'include_images' | 'require_image' | 'require_video'>): Promise<Subscription> {
  return request<Subscription>(workspacePath(workspaceId, `subscriptions/${encodeURIComponent(subscriptionId)}`), {
    method: 'PATCH', body: JSON.stringify(payload),
  })
}

export function deleteSubscription(workspaceId: string, subscriptionId: string): Promise<void> {
  return request<void>(workspacePath(workspaceId, `subscriptions/${encodeURIComponent(subscriptionId)}`), { method: 'DELETE' })
}

export function setSubscriptionStatus(workspaceId: string, subscriptionId: string, status: SubscriptionStatus): Promise<Subscription> {
  return request<Subscription>(workspacePath(workspaceId, `subscriptions/${encodeURIComponent(subscriptionId)}`), {
    method: 'PATCH',
    body: JSON.stringify({ status }),
  })
}
export function fetchDeliveries(workspaceId: string, status?: DeliveryStatus): Promise<DeliveryRecord[]> {
  const suffix = status ? `deliveries?status=${encodeURIComponent(status)}` : 'deliveries'
  return request<DeliveryRecord[]>(workspacePath(workspaceId, suffix))
}

export interface DeliveryPage {
  items: DeliveryRecord[]
  next_cursor: string | null
}

export function fetchDeliveryPage(workspaceId: string, options: { status?: DeliveryStatus; search?: string; cursor?: string; channelId?: string; sourceId?: string; deliveryId?: string; sentDay?: string }): Promise<DeliveryPage> {
  const params = new URLSearchParams()
  if (options.status) params.set('status', options.status)
  if (options.search) params.set('search', options.search)
  if (options.cursor) params.set('cursor', options.cursor)
  if (options.channelId) params.set('channel_id', options.channelId)
  if (options.sourceId) params.set('source_id', options.sourceId)
  if (options.deliveryId) params.set('delivery_id', options.deliveryId)
  if (options.sentDay) params.set('sent_day', options.sentDay)
  return request<DeliveryPage>(workspacePath(workspaceId, `deliveries/page${params.size ? `?${params}` : ''}`))
}

export function fetchDelivery(workspaceId: string, deliveryId: string): Promise<DeliveryRecord> {
  return request<DeliveryRecord>(workspacePath(workspaceId, `deliveries/${encodeURIComponent(deliveryId)}`))
}

export function reviewDelivery(
  workspaceId: string,
  deliveryId: string,
  payload: { action: 'confirm_sent' | 'retry'; confirm_original_not_sent?: boolean; expected_review_version?: string },
): Promise<DeliveryRecord> {
  return request<DeliveryRecord>(workspacePath(workspaceId, `deliveries/${encodeURIComponent(deliveryId)}/review`), {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export type TemplateLayout = 'auto' | 'text_first'
export interface WorkspaceSettings { name: string; timezone: string }
export interface WorkspaceMember {
  id: string
  user_id: string
  is_platform_admin?: boolean
  telegram_id: number
  first_name: string
  last_name: string | null
  username: string | null
  role: WorkspaceRole
  created_at: string
}
export interface AdminOverview {
  counts: { users: number; workspaces: number; channels: number; subscriptions: number; x_sources: number }
  deliveries: Record<DeliveryStatus, number>
  oldest_queued_at: string | null
  recent_errors: { id: string; workspace_id: string; channel_title: string; status: DeliveryStatus; error_code: string | null; updated_at: string }[]
  audit_logs: { id: string; workspace_id: string | null; actor_user_id: string | null; action: string; target_type: string | null; target_id: string | null; created_at: string }[]
  telemetry: { stream: 'not_instrumented'; api_usage: 'not_instrumented' }
}

export function fetchTemplate(workspaceId: string): Promise<{ layout: TemplateLayout }> {
  return request(workspacePath(workspaceId, 'template'))
}

export function saveTemplate(workspaceId: string, layout: TemplateLayout): Promise<{ layout: TemplateLayout }> {
  return request(workspacePath(workspaceId, 'template'), { method: 'PATCH', body: JSON.stringify({ layout }) })
}

export function fetchWorkspaceSettings(workspaceId: string): Promise<WorkspaceSettings> {
  return request(workspacePath(workspaceId, 'settings'))
}

export function saveWorkspaceSettings(workspaceId: string, settings: WorkspaceSettings): Promise<WorkspaceSettings> {
  return request(workspacePath(workspaceId, 'settings'), { method: 'PATCH', body: JSON.stringify(settings) })
}

export function fetchMembers(workspaceId: string): Promise<WorkspaceMember[]> {
  return request(workspacePath(workspaceId, 'members'))
}

export function setMemberRole(workspaceId: string, memberId: string, role: Exclude<WorkspaceRole, 'owner'>, expectedRole: Exclude<WorkspaceRole, 'owner'>): Promise<WorkspaceMember> {
  return request(workspacePath(workspaceId, `members/${encodeURIComponent(memberId)}`), { method: 'PATCH', body: JSON.stringify({ role, expected_role: expectedRole }) })
}

export function removeMember(workspaceId: string, memberId: string, expectedRole?: Exclude<WorkspaceRole, 'owner'>): Promise<void> {
  const query = expectedRole ? `?expected_role=${encodeURIComponent(expectedRole)}` : ''
  return request(workspacePath(workspaceId, `members/${encodeURIComponent(memberId)}${query}`), { method: 'DELETE' })
}

export function fetchAdminOverview(): Promise<AdminOverview> {
  return request('/api/v1/admin/overview')
}

export interface PlatformTelemetry {
  observed_at: string
  worker: {
    availability: 'never_observed' | 'fresh' | 'stale' | 'unavailable'
    instances_truncated: boolean
    instances: {
      instance_id: string
      started_at: string
      last_heartbeat_at: string
      heartbeat_status: 'fresh' | 'stale' | 'stopped'
      phase: 'starting' | 'polling' | 'idle' | 'backoff' | 'stopped'
      last_cycle_completed_at: string | null
      last_error: { code: string; http_status: number | null; at: string } | null
    }[]
  }
  alerts: {
    status: 'ok' | 'partial' | 'unavailable'
    checks: Record<'stream' | 'worker' | 'queue' | 'channel_failures' | 'source_invalid' | 'channel_permission_lost' | 'x_credentials' | 'telegram_credentials', 'ok' | 'alert' | 'unknown' | 'not_required'>
    truncated: boolean
    items: {
      code: 'stream_inactive' | 'worker_unresponsive' | 'worker_cycle_slow' | 'queue_overdue' | 'channel_failures' | 'source_invalid' | 'channel_permission_lost' | 'x_authentication_rejected' | 'telegram_authentication_rejected'
      since: string
      instance_id?: string
      workspace_id?: string
      channel_id?: string
      channel_title?: string
      count?: number
    }[]
  }
  collector: {
    availability: 'never_observed' | 'fresh' | 'stale' | 'unavailable'
    instances_truncated: boolean
    instances: {
      instance_id: string
      started_at: string
      last_heartbeat_at: string
      phase: 'starting' | 'maintenance' | 'idle_no_rules' | 'streaming' | 'polling' | 'idle' | 'backoff' | 'stopped'
      stream_status: 'connected' | 'disconnected' | 'stale'
      stream_connected_at: string | null
      last_stream_activity_at: string | null
      last_keepalive_at: string | null
      last_error: { code: string; http_status: number | null; at: string } | null
      collector_mode?: 'stream' | 'polling'
      last_poll_completed_at?: string | null
    }[]
  }
  x_requests: {
    status: 'ok' | 'unavailable'
    window_start: string
    window_end: string
    observed_attempts: number | null
    http_errors: number | null
    network_errors: number | null
    scope: 'instrumented_api_and_collector'
    completeness: 'best_effort'
    billing_usage: null
  }
  queue: {
    status: 'ok' | 'stream_missing' | 'group_missing' | 'unavailable'
    unread: number | null
    pending: number | null
    retained: number | null
    observed_at: string
  }
}

export function fetchPlatformTelemetry(): Promise<PlatformTelemetry> {
  return request('/api/v1/admin/telemetry')
}

export type RuleDraft = Required<Omit<SubscriptionCreate, 'channel_id' | 'require_video'>> & { require_video?: boolean }
export interface TestDeliveryResponse {
  rule_draft?: RuleDraft | null
  id: string
  status: 'prepared' | 'sending' | 'sent' | 'failed' | 'uncertain' | 'expired'
  channel_id: string
  channel_title: string
  source_delivery_id: string
  post_text: string
  post_url: string
  template_layout: TemplateLayout
  include_images: boolean
  media_types: string[]
  media?: MediaPreview[]
  messages: { kind: 'text' | 'photo' | 'video' | 'animation' | 'album'; text: string; media_types: string[]; original_link: boolean }[]
  created_at: string
  expires_at: string
  started_at: string | null
  finished_at: string | null
  error_code: string | null
  error_message: string | null
  telegram_message_url: string | null
  can_send: boolean
}

function validateTestDelivery(value: unknown): TestDeliveryResponse {
  const item = value as Partial<TestDeliveryResponse> | null
  if (!item || typeof item !== 'object'
    || !['id', 'channel_id', 'channel_title', 'source_delivery_id', 'post_text', 'post_url'].every((key) => typeof item[key as keyof TestDeliveryResponse] === 'string')
    || !['prepared', 'sending', 'sent', 'failed', 'uncertain', 'expired'].includes(item.status ?? '')
    || !['auto', 'text_first'].includes(item.template_layout ?? '')
    || typeof item.can_send !== 'boolean' || typeof item.include_images !== 'boolean'
    || !Array.isArray(item.media_types) || !item.media_types.every((kind) => typeof kind === 'string')
    || (item.media !== undefined && (!Array.isArray(item.media) || item.media.some((media) => !media || typeof media !== 'object' || typeof media.type !== 'string' || ![media.url, media.preview_url, media.alt_text].every((value) => value === undefined || value === null || typeof value === 'string'))))
    || !Array.isArray(item.messages) || (item.can_send && (item.status !== 'prepared' || !item.messages.length))
    || !item.messages.every((entry) => entry && typeof entry === 'object'
      && ['text', 'photo', 'video', 'animation', 'album'].includes(entry.kind) && typeof entry.text === 'string'
      && typeof entry.original_link === 'boolean' && Array.isArray(entry.media_types) && entry.media_types.every((kind: unknown) => typeof kind === 'string'))
    || typeof item.created_at !== 'string' || !Number.isFinite(Date.parse(item.created_at))
    || typeof item.expires_at !== 'string' || !Number.isFinite(Date.parse(item.expires_at))
    || !['error_message', 'telegram_message_url'].every((key) => item[key as keyof TestDeliveryResponse] === null || typeof item[key as keyof TestDeliveryResponse] === 'string')) {
    throw new ApiError(502, '测试记录格式异常，请查询状态或刷新后重试')
  }
  return item as TestDeliveryResponse
}

export async function fetchTestDeliveries(workspaceId: string): Promise<TestDeliveryResponse[]> {
  const result = await request<unknown>(workspacePath(workspaceId, 'test-deliveries'))
  if (!Array.isArray(result)) throw new ApiError(502, '测试记录格式异常，请刷新后重试')
  return result.map(validateTestDelivery)
}
export async function prepareTestDelivery(workspaceId: string, sourceDeliveryId: string, channelId: string, ruleDraft?: RuleDraft): Promise<TestDeliveryResponse> {
  const result = validateTestDelivery(await request(workspacePath(workspaceId, 'test-deliveries'), { method: 'POST', body: JSON.stringify({ source_delivery_id: sourceDeliveryId, channel_id: channelId, ...(ruleDraft ? { rule_draft: ruleDraft } : {}) }) }))
  if (result.channel_id !== channelId || result.source_delivery_id !== sourceDeliveryId || result.status !== 'prepared') {
    throw new ApiError(502, '预览与所选帖子或频道不一致，请刷新后重新准备')
  }
  if (ruleDraft ? !Object.entries(ruleDraft).every(([key,value]) => result.rule_draft?.[key as keyof RuleDraft] === value) : result.rule_draft) {
    throw new ApiError(502, '规则测试快照与当前草稿不一致，请重新准备')
  }
  return result
}
function validateTestRecord(value: unknown, id: string): TestDeliveryResponse {
  const result = validateTestDelivery(value)
  if (result.id !== id) throw new ApiError(502, '测试记录不匹配，请重新查询状态')
  return result
}
export async function fetchTestDelivery(workspaceId: string, id: string): Promise<TestDeliveryResponse> {
  return validateTestRecord(await request(workspacePath(workspaceId, `test-deliveries/${encodeURIComponent(id)}`)), id)
}
export async function sendTestDelivery(workspaceId: string, id: string): Promise<TestDeliveryResponse> {
  return validateTestRecord(await request(workspacePath(workspaceId, `test-deliveries/${encodeURIComponent(id)}/send`), { method: 'POST', body: JSON.stringify({ confirmed: true }) }), id)
}

export interface AlertNotifications {
  enabled: boolean
  configuration_status: 'disabled' | 'ready' | 'missing_bot' | 'missing_url' | 'missing_recipients'
  configured_recipient_count: number
  eligible_recipient_count: number
  last_scan_at: string | null
  last_scan_status: 'never' | 'ok' | 'partial' | 'unavailable'
  active_count: number
  items: {
    id: string
    code: string
    channel_title: string | null
    phase: 'firing' | 'resolved'
    resolution: string | null
    status: 'pending' | 'sending' | 'sent' | 'failed' | 'uncertain' | 'skipped'
    recipient_name: string
    created_at: string
    finished_at: string | null
    error_code: string | null
  }[]
  truncated: boolean
}

export async function fetchAlertNotifications(): Promise<AlertNotifications> {
  const data = await request<AlertNotifications>('/api/v1/admin/alert-notifications')
  const validDate = (value: unknown) => typeof value === 'string' && Number.isFinite(Date.parse(value))
  if (!data || typeof data !== 'object' || typeof data.enabled !== 'boolean' || typeof data.truncated !== 'boolean'
    || !['disabled', 'ready', 'missing_bot', 'missing_url', 'missing_recipients'].includes(data.configuration_status)
    || !['never', 'ok', 'partial', 'unavailable'].includes(data.last_scan_status)
    || ![data.configured_recipient_count, data.eligible_recipient_count, data.active_count].every((count) => Number.isInteger(count) && count >= 0)
    || !(data.last_scan_at === null || validDate(data.last_scan_at))
    || !Array.isArray(data.items) || !data.items.every((item) => item && typeof item === 'object'
      && typeof item.id === 'string' && typeof item.code === 'string' && typeof item.recipient_name === 'string'
      && [item.channel_title, item.resolution, item.error_code].every((value) => value === null || typeof value === 'string')
      && ['firing', 'resolved'].includes(item.phase)
      && ['pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped'].includes(item.status)
      && validDate(item.created_at) && (item.finished_at === null || validDate(item.finished_at)))) {
    throw new ApiError(502, '告警通知记录格式异常，请刷新后重试')
  }
  return data
}


export function fetchLoginMethods(): Promise<{ telegram_browser: boolean }> {
  return request('/api/v1/auth/methods')
}

export function startTelegramBrowserLogin(): Promise<{ authorization_url: string }> {
  return request('/api/v1/auth/telegram/browser/start', { method: 'POST' })
}

export interface DataDeletionPreview {
  token: string
  expires_at: string
  summary: {
    owned_workspaces: number
    shared_workspaces: number
    channels: number
    subscriptions: number
    deliveries: number
    test_deliveries: number
    sessions: number
  }
  blockers: { code: string; message: string }[]
  warnings: { code: string; message: string }[]
}

export async function prepareDataDeletion(): Promise<DataDeletionPreview> {
  const data = await request<DataDeletionPreview>('/api/v1/privacy/prepare', { method: 'POST' })
  const counts: (keyof DataDeletionPreview['summary'])[] = ['owned_workspaces', 'shared_workspaces', 'channels', 'subscriptions', 'deliveries', 'test_deliveries', 'sessions']
  if (!data || typeof data.token !== 'string' || !data.token || typeof data.expires_at !== 'string' || !Number.isFinite(Date.parse(data.expires_at))
    || !data.summary || counts.some((key) => !Number.isSafeInteger(data.summary[key]) || data.summary[key] < 0)
    || [data.blockers, data.warnings].some((items) => !Array.isArray(items) || items.some((item) => !item || typeof item.code !== 'string' || typeof item.message !== 'string'))) {
    throw new ApiError(502, '删除范围格式异常，请重新核对')
  }
  return data
}

export function deleteMyData(token: string, confirmation: string, acknowledgeUncertain: boolean): Promise<void> {
  return request('/api/v1/privacy', { method: 'DELETE', body: JSON.stringify({ token, confirmation, acknowledge_uncertain: acknowledgeUncertain }) })
}


export function transferWorkspaceOwnership(workspaceId: string, memberId: string, confirmation: string, expectedRole?: Exclude<WorkspaceRole, 'owner'>): Promise<WorkspaceMember> {
  const query = expectedRole ? `?expected_role=${encodeURIComponent(expectedRole)}` : ''
  return request(workspacePath(workspaceId, `ownership${query}`), { method: 'POST', body: JSON.stringify({ member_id: memberId, confirmation }) })
}

export interface PlatformPolicy {
  version: number
  active_subscription_limit: number
  x_daily_request_limit: number
  active_subscriptions: number
  x_requests: { date: string; attempts: number; remaining: number | null; status: 'ok' | 'unavailable' }
  updated_at: string | null
}

function validatePlatformPolicy(value: PlatformPolicy): PlatformPolicy {
  if (!value || ![value.version, value.active_subscription_limit, value.x_daily_request_limit, value.active_subscriptions].every(n => Number.isSafeInteger(n) && n >= 0)
    || !value.x_requests || !['ok', 'unavailable'].includes(value.x_requests.status) || typeof value.x_requests.date !== 'string'
    || !Number.isSafeInteger(value.x_requests.attempts) || value.x_requests.attempts < 0
    || !(value.x_requests.remaining === null || (Number.isSafeInteger(value.x_requests.remaining) && value.x_requests.remaining >= 0))
    || !(value.updated_at === null || (typeof value.updated_at === 'string' && Number.isFinite(Date.parse(value.updated_at))))) throw new ApiError(502, '平台策略格式异常，请刷新核对')
  return value
}

export async function fetchPlatformPolicy(): Promise<PlatformPolicy> {
  return validatePlatformPolicy(await request('/api/v1/admin/policy'))
}

export async function updatePlatformPolicy(payload: { expected_version: number; active_subscription_limit: number; x_daily_request_limit: number }): Promise<PlatformPolicy> {
  return validatePlatformPolicy(await request('/api/v1/admin/policy', { method: 'PATCH', body: JSON.stringify(payload) }))
}

export interface PlatformControlTargets {
  channels: { id: string; title: string; workspace_id: string; workspace_name: string; active_subscriptions: number }[]
  workspaces: { id: string; name: string; active_subscriptions: number }[]
  truncated: boolean
}

export async function fetchPlatformControlTargets(query: string): Promise<PlatformControlTargets> {
  const value = await request<PlatformControlTargets>(`/api/v1/admin/control-targets?${new URLSearchParams({ query, limit: '50' })}`)
  if (!value || typeof value.truncated !== 'boolean' || !Array.isArray(value.channels) || !Array.isArray(value.workspaces)
    || value.channels.some(item => !item || [item.id, item.title, item.workspace_id, item.workspace_name].some(text => typeof text !== 'string') || !Number.isSafeInteger(item.active_subscriptions) || item.active_subscriptions < 0)
    || value.workspaces.some(item => !item || [item.id, item.name].some(text => typeof text !== 'string') || !Number.isSafeInteger(item.active_subscriptions) || item.active_subscriptions < 0)) throw new ApiError(502, '平台目标格式异常，请刷新核对')
  return value
}

export async function pausePlatformSubscriptions(targetType: 'channel' | 'workspace', targetId: string): Promise<{ paused_count: number; target_type: 'channel' | 'workspace'; target_id: string }> {
  const result = await request<{ paused_count: number; target_type: 'channel' | 'workspace'; target_id: string }>('/api/v1/admin/pause-subscriptions', { method: 'POST', body: JSON.stringify({ target_type: targetType, target_id: targetId, confirmed: true }) })
  if (!result || !Number.isSafeInteger(result.paused_count) || result.paused_count < 0 || result.target_type !== targetType || result.target_id !== targetId) throw new ApiError(502, '暂停结果格式异常，请重新核对目标')
  return result
}

export interface OfficialTweetUsage {
  project_id: string | null
  project_usage: string | null
  project_cap: string | null
  cap_reset_day: number | null
  daily_project_usage: { date: string; usage: string | null }[] | null
  partial: boolean
}
export interface OfficialCreditUsage {
  currency: 'USD'
  total_balance: string | null
  prepaid_balance: string | null
  free_balance: string | null
  free_grants: { amount: string | null; expires_at: string | null }[] | null
  partial: boolean
}
export interface OfficialUsageItem<T> {
  status: 'never' | 'fresh' | 'partial' | 'stale' | 'error' | 'refreshing'
  data: T | null
  fetched_at: string | null
  last_attempt_at: string | null
  next_attempt_at: string | null
  error_code: string | null
  refreshing: boolean
}
export interface OfficialXUsage {
  enabled: boolean
  configuration_status: 'disabled' | 'missing_token' | 'ready'
  refreshing: boolean
  cache_seconds: number
  items: { tweets: OfficialUsageItem<OfficialTweetUsage>; credits: OfficialUsageItem<OfficialCreditUsage> }
  alerts: { code: string; status: 'unknown' | 'warning' | 'ok'; severity: 'warning' | 'info'; message: string }[]
  thresholds: { tweet_usage_percent: number | null; credit_balance_usd: string | null }
}

function validateOfficialXUsage(value: OfficialXUsage): OfficialXUsage {
  const stamp = (v: unknown) => v === null || (typeof v === 'string' && Number.isFinite(Date.parse(v)))
  const count = (v: unknown) => v === null || (typeof v === 'string' && /^[0-9]{1,40}$/.test(v))
  const amount = (v: unknown) => v === null || (typeof v === 'string' && /^-?[0-9]{1,40}(?:\.[0-9]{1,18})?$/.test(v))
  const item = (v: OfficialUsageItem<unknown>) => v && ['never', 'fresh', 'partial', 'stale', 'error', 'refreshing'].includes(v.status)
    && typeof v.refreshing === 'boolean' && [v.fetched_at, v.last_attempt_at, v.next_attempt_at].every(stamp) && (v.error_code === null || typeof v.error_code === 'string')
  const tweets = value?.items?.tweets?.data, credits = value?.items?.credits?.data
  if (!value || typeof value.enabled !== 'boolean' || !['disabled', 'missing_token', 'ready'].includes(value.configuration_status)
    || typeof value.refreshing !== 'boolean' || !Number.isSafeInteger(value.cache_seconds) || value.cache_seconds <= 0
    || !value.items || !item(value.items.tweets) || !item(value.items.credits)
    || !(tweets === null || (tweets && (tweets.project_id === null || typeof tweets.project_id === 'string') && count(tweets.project_usage) && count(tweets.project_cap)
      && (tweets.cap_reset_day === null || (Number.isInteger(tweets.cap_reset_day) && tweets.cap_reset_day >= 1 && tweets.cap_reset_day <= 31)) && typeof tweets.partial === 'boolean'
      && (tweets.daily_project_usage === null || (Array.isArray(tweets.daily_project_usage) && tweets.daily_project_usage.every(row => row && typeof row.date === 'string' && stamp(row.date) && count(row.usage))))))
    || !(credits === null || (credits && credits.currency === 'USD' && [credits.total_balance, credits.prepaid_balance, credits.free_balance].every(amount) && typeof credits.partial === 'boolean'
      && (credits.free_grants === null || (Array.isArray(credits.free_grants) && credits.free_grants.every(row => row && amount(row.amount) && stamp(row.expires_at))))))
    || !value.thresholds || !(value.thresholds.tweet_usage_percent === null || (Number.isFinite(value.thresholds.tweet_usage_percent) && value.thresholds.tweet_usage_percent >= 0 && value.thresholds.tweet_usage_percent <= 100)) || !amount(value.thresholds.credit_balance_usd)
    || !Array.isArray(value.alerts) || value.alerts.some(alert => !alert || typeof alert.code !== 'string' || !['unknown', 'warning', 'ok'].includes(alert.status) || !['warning', 'info'].includes(alert.severity) || typeof alert.message !== 'string')) {
    throw new ApiError(502, '官方用量数据格式异常，请重新读取缓存')
  }
  return value
}

export async function fetchOfficialXUsage(): Promise<OfficialXUsage> {
  return validateOfficialXUsage(await request('/api/v1/admin/x-usage'))
}
export async function refreshOfficialXUsage(): Promise<OfficialXUsage> {
  return validateOfficialXUsage(await request('/api/v1/admin/x-usage/refresh', { method: 'POST' }))
}

export interface ChannelAlert {
  id: string
  code: 'queue_overdue' | 'channel_failures' | 'channel_permission_lost' | 'source_invalid'
  episode: number
  active: boolean
  resolution: 'condition_cleared' | 'not_required' | null
  workspace_id: string
  channel_id: string
  channel_title: string
  first_observed_at: string
  last_observed_at: string
  resolved_at: string | null
  detail: { since: string | null; count: number | null }
}
export async function fetchChannelAlert(workspaceId: string, channelId: string, eventId: string): Promise<ChannelAlert> {
  const value = await request<ChannelAlert>(workspacePath(workspaceId, `channels/${encodeURIComponent(channelId)}/alerts/${encodeURIComponent(eventId)}`))
  const stamp = (v: unknown) => typeof v === 'string' && Number.isFinite(Date.parse(v))
  if (!value || value.id !== eventId || !['queue_overdue', 'channel_failures', 'channel_permission_lost', 'source_invalid'].includes(value.code)
    || !Number.isSafeInteger(value.episode) || value.episode < 1 || typeof value.active !== 'boolean' || ![null, 'condition_cleared', 'not_required'].includes(value.resolution)
    || value.channel_id !== channelId || value.workspace_id !== workspaceId || typeof value.channel_title !== 'string'
    || !stamp(value.first_observed_at) || !stamp(value.last_observed_at) || !(value.resolved_at === null || stamp(value.resolved_at))
    || !value.detail || !(value.detail.since === null || stamp(value.detail.since)) || !(value.detail.count === null || (Number.isSafeInteger(value.detail.count) && value.detail.count >= 0))) throw new ApiError(502, '告警详情格式异常，请刷新核对')
  return value
}

export interface CredentialHealthItem {
  scope?: 'workspace_credentials'
  provider: 'x' | 'telegram'
  status: 'not_configured' | 'unknown' | 'healthy' | 'authentication_rejected'
  last_result: 'success' | 'authentication_rejected' | 'access_denied' | 'rate_limited' | 'unavailable' | null
  http_status: number | null
  observed_at: string | null
  last_success_at: string | null
  rejected_at: string | null
  observation_status: 'never' | 'fresh' | 'stale'
}
export interface CredentialHealth {
  items: CredentialHealthItem[]
  observation: 'passive'
  stale_after_seconds: number
}
export async function fetchCredentialHealth(): Promise<CredentialHealth> {
  const value = await request<CredentialHealth>('/api/v1/admin/credential-health')
  const stamp = (v: unknown) => v === null || (typeof v === 'string' && Number.isFinite(Date.parse(v)))
  if (!value || value.observation !== 'passive' || !Number.isSafeInteger(value.stale_after_seconds) || value.stale_after_seconds <= 0
    || !Array.isArray(value.items) || value.items.length !== 2 || new Set(value.items.map(item => item?.provider)).size !== 2
    || value.items.some(item => !item || !['x', 'telegram'].includes(item.provider) || !['not_configured', 'unknown', 'healthy', 'authentication_rejected'].includes(item.status)
      || ![null, 'success', 'authentication_rejected', 'access_denied', 'rate_limited', 'unavailable'].includes(item.last_result)
      || ![item.observed_at, item.last_success_at, item.rejected_at].every(stamp)
      || !['never', 'fresh', 'stale'].includes(item.observation_status)
      || (item.scope !== undefined && (item.scope !== 'workspace_credentials' || item.provider !== 'x' || item.status !== 'unknown' || item.observation_status !== 'never'))
      || !(item.http_status === null || (Number.isInteger(item.http_status) && item.http_status >= 100 && item.http_status <= 599)))) throw new ApiError(502, '服务访问状态格式异常，请刷新核对')
  return value
}

export interface ManagedChannel extends TelegramChannel {
  template_layout: 'auto' | 'text_first' | null
  alert_recipient_user_ids: string[] | null
  disconnected_at: string | null
}
export interface ChannelDetails {
  consecutive_failures?: number
  channel: ManagedChannel
  subscription_count: number
  active_subscription_count: number
  last_sent_at: string | null
  recent_deliveries: (DeliveryRecord & { sent_at: string | null })[]
  can_manage: boolean
  alert_recipient_options: { user_id: string; first_name: string; username: string | null }[]
}
export type ChannelSettingsPatch = Pick<ManagedChannel, 'timezone' | 'template_layout' | 'alert_recipient_user_ids'>
function validateManagedChannel(value: ManagedChannel, id: string): ManagedChannel {
  if (!value || value.id !== id || typeof value.title !== 'string' || typeof value.timezone !== 'string'
    || !['pending_verification', 'active', 'permission_lost', 'disabled'].includes(value.status) || typeof value.bot_can_post !== 'boolean'
    || ![null, 'auto', 'text_first'].includes(value.template_layout)
    || !(value.alert_recipient_user_ids === null || (Array.isArray(value.alert_recipient_user_ids) && value.alert_recipient_user_ids.every(id => typeof id === 'string')))
    || !(value.disconnected_at === null || (typeof value.disconnected_at === 'string' && Number.isFinite(Date.parse(value.disconnected_at))))) throw new ApiError(502, '频道设置格式异常，请刷新核对')
  return value
}
export async function fetchChannelDetails(workspaceId: string, channelId: string): Promise<ChannelDetails> {
  const value = await request<ChannelDetails>(workspacePath(workspaceId, `channels/${encodeURIComponent(channelId)}/details`))
  if (!value || ![value.subscription_count, value.active_subscription_count].every(n => Number.isSafeInteger(n) && n >= 0) || value.active_subscription_count > value.subscription_count
    || typeof value.can_manage !== 'boolean' || !(value.last_sent_at === null || (typeof value.last_sent_at === 'string' && Number.isFinite(Date.parse(value.last_sent_at))))
    || !Array.isArray(value.recent_deliveries) || value.recent_deliveries.some(row => !row || row.channel_id !== channelId || typeof row.id !== 'string' || typeof row.post_text !== 'string' || !['queued', 'processing', 'sent', 'failed', 'skipped', 'uncertain'].includes(row.status) || !(row.sent_at === null || (typeof row.sent_at === 'string' && Number.isFinite(Date.parse(row.sent_at)))))
    || !Array.isArray(value.alert_recipient_options) || value.alert_recipient_options.some(option => !option || typeof option.user_id !== 'string' || typeof option.first_name !== 'string' || !(option.username === null || typeof option.username === 'string'))) throw new ApiError(502, '频道详情格式异常，请刷新核对')
  validateManagedChannel(value.channel, channelId)
  return value
}
export async function saveChannelSettings(workspaceId: string, channelId: string, patch: ChannelSettingsPatch): Promise<ManagedChannel> {
  return validateManagedChannel(await request(workspacePath(workspaceId, `channels/${encodeURIComponent(channelId)}`), { method: 'PATCH', body: JSON.stringify(patch) }), channelId)
}
export async function disconnectChannel(workspaceId: string, channelId: string): Promise<{ channel: ManagedChannel; paused_subscriptions: number; skipped_deliveries: number }> {
  const value = await request<{ channel: ManagedChannel; paused_subscriptions: number; skipped_deliveries: number }>(workspacePath(workspaceId, `channels/${encodeURIComponent(channelId)}/disconnect`), { method: 'POST', body: JSON.stringify({ confirmed: true }) })
  if (!value || ![value.paused_subscriptions, value.skipped_deliveries].every(n => Number.isSafeInteger(n) && n >= 0)) throw new ApiError(502, '解除结果格式异常，请刷新核对')
  validateManagedChannel(value.channel, channelId)
  return value
}

export interface WorkspaceOverview {
  timezone: string
  day: string
  day_start: string
  day_end: string
  sent_today: number
  sent_without_time: number
  delivery_counts: Record<DeliveryStatus, number>
  recent_deliveries: DeliveryRecord[]
  attention_deliveries: DeliveryRecord[]
  services: { scope: 'shared_platform_processes'; observed_at: string; collector: OverviewServiceStatus; worker: OverviewServiceStatus }
}
export function fetchWorkspaceOverview(workspaceId: string): Promise<WorkspaceOverview> {
  return request<WorkspaceOverview>(workspacePath(workspaceId, 'overview'))
}

export function unfollowXSource(workspaceId: string, sourceId: string): Promise<{ source_id: string; removed: true; paused_subscriptions: number; skipped_deliveries: number }> {
  return request(workspacePath(workspaceId, `x-sources/${encodeURIComponent(sourceId)}/unfollow`), { method: 'POST', body: JSON.stringify({ confirmed: true }) })
}

export interface RulePreview {
  matched: boolean
  reason: 'matched' | 'post_type_filtered' | 'image_required' | 'video_required'
  channel_id: string
  template_layout: 'auto' | 'text_first'
  post_text: string
  post_url: string
  media_types: string[]
  media?: MediaPreview[]
  messages: { kind: string; text: string; media_types: string[]; original_link: boolean }[]
}
export async function previewSubscription(workspaceId: string, payload: SubscriptionCreate & { sample_delivery_id: string }): Promise<RulePreview> {
  const value = await request<RulePreview>(workspacePath(workspaceId, 'subscriptions/preview'), { method: 'POST', body: JSON.stringify(payload) })
  if (!value || typeof value.matched !== 'boolean' || !['matched', 'post_type_filtered', 'image_required', 'video_required'].includes(value.reason)
    || value.channel_id !== payload.channel_id || !['auto','text_first'].includes(value.template_layout)
    || typeof value.post_text !== 'string' || typeof value.post_url !== 'string' || !Array.isArray(value.media_types) || value.media_types.some(kind => typeof kind !== 'string')
    || (value.media !== undefined && (!Array.isArray(value.media) || value.media.some(media => !media || typeof media !== 'object' || typeof media.type !== 'string' || ![media.url, media.preview_url, media.alt_text].every(item => item === undefined || item === null || typeof item === 'string'))))
    || !Array.isArray(value.messages) || value.messages.some(message => !message || typeof message.kind !== 'string' || typeof message.text !== 'string' || !Array.isArray(message.media_types) || message.media_types.some(kind => typeof kind !== 'string') || typeof message.original_link !== 'boolean')
    || value.matched !== (value.reason === 'matched')
    || value.matched !== (value.messages.length > 0)) throw new ApiError(502, '规则预览格式异常，请重新预览')
  return value
}

export type MetricCounter = 'received' | 'deduped' | 'filtered' | 'worker_publish_started' | 'worker_publish_success' | 'worker_publish_rejected' | 'worker_publish_unknown' | 'worker_publish_403' | 'worker_publish_429' | 'media_failure' | 'login_success' | 'login_rejected' | 'login_unavailable' | 'frontend_runtime' | 'frontend_unhandled_rejection'
export interface MetricHistogram { samples: number | null; approximate: true; p50_upper_ms: number | null; p95_upper_ms: number | null; p50_overflow: boolean; p95_overflow: boolean }
export interface PlatformMetrics {
  days: 7 | 30; window_start: string; window_end: string; completeness: 'best_effort'; status: 'never' | 'observed'
  counters: Record<MetricCounter, number | null>; daily: { day: string; counters: Record<MetricCounter, number | null> }[]
  first_observed_at: string | null; last_observed_at: string | null
  latencies: { api_latency: MetricHistogram; delivery_latency: MetricHistogram }
  login_failure: { scope: 'completed_authentication_attempts'; completed: number | null; rate_percent: number | null; success: number | null; rejected: number | null; unavailable: number | null }
  worker_publish_success: { scope: 'formal_worker_requests'; completed: number | null; rate_percent: number | null; success: number | null; rejected: number | null; unknown: number | null }
}
const metricCounterNames: MetricCounter[] = ['received', 'deduped', 'filtered', 'worker_publish_started', 'worker_publish_success', 'worker_publish_rejected', 'worker_publish_unknown', 'worker_publish_403', 'worker_publish_429', 'media_failure', 'login_success', 'login_rejected', 'login_unavailable', 'frontend_runtime', 'frontend_unhandled_rejection']
function metricCount(value: unknown) { return value === null || (Number.isSafeInteger(value) && (value as number) >= 0) }
function metricCounters(value: unknown) { return value !== null && typeof value === 'object' && metricCounterNames.every(key => metricCount((value as Record<string, unknown>)[key])) }
export async function fetchPlatformMetrics(days: 7 | 30): Promise<PlatformMetrics> {
  const value = await request<PlatformMetrics>(`/api/v1/admin/metrics?days=${days}`)
  const histogram = (item: MetricHistogram | undefined) => item && metricCount(item.samples) && metricCount(item.p50_upper_ms) && metricCount(item.p95_upper_ms) && item.approximate === true && typeof item.p50_overflow === 'boolean' && typeof item.p95_overflow === 'boolean'
  const stamp = (item: unknown) => item === null || (typeof item === 'string' && Number.isFinite(Date.parse(item)))
  const rate = value?.worker_publish_success
  const login = value?.login_failure
  if (!value || value.days !== days || value.completeness !== 'best_effort' || !['never', 'observed'].includes(value.status) || !metricCounters(value.counters)
    || !Array.isArray(value.daily) || value.daily.length !== days || !value.daily.every(row => row && /^\d{4}-\d{2}-\d{2}$/.test(row.day) && metricCounters(row.counters))
    || typeof value.window_start !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value.window_start) || typeof value.window_end !== 'string' || !stamp(value.window_end) || !stamp(value.first_observed_at) || !stamp(value.last_observed_at)
    || !histogram(value.latencies?.api_latency) || !histogram(value.latencies?.delivery_latency) || rate?.scope !== 'formal_worker_requests'
    || ![rate.completed, rate.success, rate.rejected, rate.unknown].every(metricCount) || !(rate.rate_percent === null || (Number.isFinite(rate.rate_percent) && rate.rate_percent >= 0 && rate.rate_percent <= 100))
    || login?.scope !== 'completed_authentication_attempts' || ![login.completed, login.success, login.rejected, login.unavailable].every(metricCount)
    || !(login.rate_percent === null || (Number.isFinite(login.rate_percent) && login.rate_percent >= 0 && login.rate_percent <= 100))) throw new Error('运营指标格式异常，请稍后重试')
  return value
}
export function reportFrontendError(kind: 'runtime' | 'unhandled_rejection'): Promise<void> {
  return request('/api/v1/metrics/frontend-error', { method: 'POST', body: JSON.stringify({ kind }) })
}

export async function fetchChannelConnection(workspaceId: string): Promise<{bot_url:string|null}> {
  const result = await request<{bot_url:string|null}>(workspacePath(workspaceId, 'channel-connection'))
  if (!result || (result.bot_url !== null && (typeof result.bot_url !== 'string' || !/^https:\/\/t\.me\/[A-Za-z0-9_]{5,32}$/.test(result.bot_url)))) throw new ApiError(502, 'Bot 入口格式异常，请稍后重试')
  return result
}

export interface WorkspaceXCredentialStatus {
  configured: boolean
  updated_at: string | null
  provider?: XCollectorProvider
  required?: boolean
  mode?: WorkspaceXCredentialMode
}

export function fetchWorkspaceXCredential(workspaceId: string): Promise<WorkspaceXCredentialStatus> {
  return request(workspacePath(workspaceId, 'x-credential'))
}

export function saveWorkspaceXCredential(workspaceId: string, bearerToken: string): Promise<WorkspaceXCredentialStatus> {
  return request(workspacePath(workspaceId, 'x-credential'), { method: 'PUT', body: JSON.stringify({ bearer_token: bearerToken }) })
}

export function removeWorkspaceXCredential(workspaceId: string): Promise<WorkspaceXCredentialStatus> {
  return request(workspacePath(workspaceId, 'x-credential'), { method: 'DELETE' })
}

export type AccountRole = 'owner' | 'admin' | 'member' | 'pending'
export interface PlatformAccessWorkspace { id: string; member_id: string; name: string; role: WorkspaceRole }
export interface PlatformAccessUser {
  id: string
  name: string
  username: string | null
  telegram_id: string
  account_role: AccountRole
  workspaces: PlatformAccessWorkspace[]
}
export interface PlatformAccessPage {
  current_user_id: string
  owner_count: number
  items: PlatformAccessUser[]
  next_cursor: string | null
}
function validateAccessUser(user: PlatformAccessUser): PlatformAccessUser {
  if (!user || typeof user.id !== 'string' || !user.id || typeof user.name !== 'string' ||
      !(user.username === null || typeof user.username === 'string') ||
      typeof user.telegram_id !== 'string' || !/^[1-9][0-9]*$/.test(user.telegram_id) ||
      !['owner', 'admin', 'member', 'pending'].includes(user.account_role) || !Array.isArray(user.workspaces) ||
      user.workspaces.some(space => !space || typeof space.id !== 'string' || !space.id || typeof space.member_id !== 'string' || !space.member_id || typeof space.name !== 'string' || !['owner', 'admin', 'operator', 'viewer'].includes(space.role))) throw new Error('用户数据格式异常，请重新读取。')
  if (new Set(user.workspaces.map(space => space.id)).size !== user.workspaces.length || new Set(user.workspaces.map(space => space.member_id)).size !== user.workspaces.length) throw new Error('空间授权列表重复，请重新读取。')
  return user
}
export async function fetchPlatformAccess(query = '', cursor = ''): Promise<PlatformAccessPage> {
  const params = new URLSearchParams({ query, limit: '25' })
  if (cursor) params.set('cursor', cursor)
  const value = await request<PlatformAccessPage>(`/api/v1/admin/access?${params}`)
  if (!value || typeof value.current_user_id !== 'string' || !value.current_user_id ||
      !Number.isSafeInteger(value.owner_count) || value.owner_count < 1 || !Array.isArray(value.items) ||
      !(value.next_cursor === null || typeof value.next_cursor === 'string')) throw new Error('用户列表格式异常，请重新读取。')
  value.items.forEach(validateAccessUser)
  if (new Set(value.items.map(user => user.id)).size !== value.items.length) throw new Error('用户列表重复，请重新读取。')
  return value
}
export async function provisionUserWorkspace(user: PlatformAccessUser, name: string): Promise<{ user: PlatformAccessUser; workspace: AuthWorkspace }> {
  const value = await request<{ user: PlatformAccessUser; workspace: AuthWorkspace }>(`/api/v1/admin/access/${encodeURIComponent(user.id)}/workspace`, {
    method: 'POST', body: JSON.stringify({ name, confirmed: true }),
  })
  if (!value) throw new Error('开通结果异常，请重新读取。')
  validateAccessUser(value.user)
  if (value.user.id !== user.id || value.user.telegram_id !== user.telegram_id || !value.workspace || typeof value.workspace.id !== 'string' || value.workspace.name !== name || value.workspace.role !== 'owner' || !value.user.workspaces.some(space => space.id === value.workspace.id && space.role === 'owner')) throw new Error('开通结果不一致，请重新读取。')
  return value
}

export async function updateWorkspaceAccess(user: PlatformAccessUser, workspace: PlatformAccessWorkspace, role: WorkspaceRole): Promise<PlatformAccessUser> {
  const value = await request<{ user: PlatformAccessUser }>(`/api/v1/admin/access/${encodeURIComponent(user.id)}/workspaces/${encodeURIComponent(workspace.id)}`, {
    method: 'PATCH', body: JSON.stringify({ role, expected_role: workspace.role, expected_member_id: workspace.member_id }),
  })
  const result = validateAccessUser(value?.user)
  const current = result.workspaces.find(space => space.id === workspace.id)
  if (result.id !== user.id || result.telegram_id !== user.telegram_id || !current || current.member_id !== workspace.member_id || current.role !== role) throw new Error('权限更新结果不一致，请重新读取。')
  return result
}
export async function revokeWorkspaceAccess(user: PlatformAccessUser, workspace: PlatformAccessWorkspace): Promise<PlatformAccessUser> {
  const value = await request<{ user: PlatformAccessUser }>(`/api/v1/admin/access/${encodeURIComponent(user.id)}/workspaces/${encodeURIComponent(workspace.id)}/revoke`, {
    method: 'POST', body: JSON.stringify({ expected_role: workspace.role, expected_member_id: workspace.member_id, confirmed: true }),
  })
  const result = validateAccessUser(value?.user)
  if (result.id !== user.id || result.telegram_id !== user.telegram_id || result.workspaces.some(space => space.id === workspace.id)) throw new Error('授权撤回结果不一致，请重新读取。')
  return result
}

export interface WorkspaceInvitation {
  client_request_id: string
  id: string
  workspace_id: string
  role: 'operator' | 'viewer'
  created_at: string
  expires_at: string
  revoked_at: string | null
  accepted_at: string | null
  status: 'pending' | 'accepted' | 'revoked' | 'expired' | 'invalid'
}
function validateInvitation(invitation: WorkspaceInvitation, workspaceId: string) {
  if (!invitation || typeof invitation.client_request_id !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(invitation.client_request_id) || typeof invitation.id !== 'string' || !invitation.id || invitation.workspace_id !== workspaceId ||
      !['operator', 'viewer'].includes(invitation.role) || !['pending', 'accepted', 'revoked', 'expired', 'invalid'].includes(invitation.status) ||
      !Number.isFinite(Date.parse(invitation.created_at)) || !Number.isFinite(Date.parse(invitation.expires_at)) ||
      ![invitation.revoked_at, invitation.accepted_at].every(value => value === null || (typeof value === 'string' && Number.isFinite(Date.parse(value))))) throw new Error('邀请数据格式异常，请刷新列表。')
  return invitation
}
export async function fetchInvitations(workspaceId: string, requestId?: string): Promise<WorkspaceInvitation[]> {
  const value = await request<{ items: WorkspaceInvitation[] }>(workspacePath(workspaceId, 'invitations') + (requestId ? `?${new URLSearchParams({ client_request_id: requestId })}` : ''))
  if (!value || !Array.isArray(value.items)) throw new Error('邀请列表格式异常，请刷新列表。')
  value.items.forEach(item => validateInvitation(item, workspaceId))
  if (new Set(value.items.map(item => item.id)).size !== value.items.length) throw new Error('邀请列表重复，请刷新列表。')
  return value.items
}
export async function createInvitation(workspaceId: string, role: 'operator' | 'viewer', days: number, requestId: string) {
  const value = await request<{ invitation: WorkspaceInvitation; code: string | null }>(workspacePath(workspaceId, 'invitations'), { method: 'POST', body: JSON.stringify({ role, expires_in_days: days, client_request_id: requestId }) })
  if (!value || !(value.code === null || (typeof value.code === 'string' && value.code.trim()))) throw new Error('邀请码未完整返回，请刷新列表后撤销该邀请。')
  validateInvitation(value.invitation, workspaceId)
  if (value.invitation.role !== role || value.invitation.client_request_id !== requestId || (value.code !== null && value.invitation.status !== 'pending')) throw new Error('邀请结果不一致，请刷新列表。')
  return value
}
export async function revokeInvitation(workspaceId: string, invitationId: string): Promise<void> {
  await request(workspacePath(workspaceId, `invitations/${encodeURIComponent(invitationId)}/revoke`), { method: 'POST', body: JSON.stringify({ confirmed: true }) })
}
export async function acceptInvitation(code: string): Promise<AuthSession> {
  const value = await request<AuthSession>('/api/v1/invitations/accept', { method: 'POST', body: JSON.stringify({ code }) })
  if (!value?.user?.id || !Array.isArray(value.workspaces) || !value.current_workspace?.id || !value.workspaces.some(space => space.id === value.current_workspace?.id)) throw new Error('加入结果未完整返回，请重新检查账户状态。')
  return value
}


export interface WorkspaceCode {
  id: string
  label: string
  max_uses: number
  used_count: number
  remaining_uses: number
  status: 'pending' | 'exhausted' | 'expired' | 'revoked' | 'invalid'
  expires_at: string
  revoked_at: string | null
  created_at: string
  client_request_id: string
}
function validateWorkspaceCode(value: WorkspaceCode): WorkspaceCode {
  if (!value || typeof value.id !== 'string' || !value.id || typeof value.label !== 'string' ||
    !Number.isInteger(value.max_uses) || value.max_uses < 1 || value.max_uses > 1000 ||
    !Number.isInteger(value.used_count) || value.used_count < 0 || value.used_count > value.max_uses ||
    value.remaining_uses !== value.max_uses - value.used_count ||
    !['pending', 'exhausted', 'expired', 'revoked', 'invalid'].includes(value.status) ||
    !Number.isFinite(Date.parse(value.expires_at)) || !Number.isFinite(Date.parse(value.created_at)) ||
    !(value.revoked_at === null || Number.isFinite(Date.parse(value.revoked_at))) ||
    typeof value.client_request_id !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value.client_request_id)) throw new Error('开通码数据格式异常，请重新读取。')
  return value
}
export async function fetchWorkspaceCodes(requestId?: string): Promise<WorkspaceCode[]> {
  const value = await request<{ items: WorkspaceCode[] }>('/api/v1/admin/workspace-codes' + (requestId ? `?${new URLSearchParams({ client_request_id: requestId })}` : ''))
  if (!value || !Array.isArray(value.items)) throw new Error('开通码列表格式异常，请重新读取。')
  value.items.forEach(validateWorkspaceCode)
  if (new Set(value.items.map(item => item.id)).size !== value.items.length) throw new Error('开通码列表重复，请重新读取。')
  return value.items
}
export async function createWorkspaceCode(input: { label: string; max_uses: number; expires_in_days: number; client_request_id: string }) {
  const value = await request<{ code_record: WorkspaceCode; code: string | null }>('/api/v1/admin/workspace-codes', { method: 'POST', body: JSON.stringify(input) })
  validateWorkspaceCode(value?.code_record)
  if (value.code_record.client_request_id !== input.client_request_id || value.code_record.max_uses !== input.max_uses ||
    !(value.code === null || (typeof value.code === 'string' && value.code.trim() && value.code_record.status === 'pending'))) throw new Error('开通码结果未完整返回，请核对状态。')
  return value
}
export async function revokeWorkspaceCode(id: string): Promise<WorkspaceCode> {
  const value = await request<{ code_record: WorkspaceCode }>(`/api/v1/admin/workspace-codes/${encodeURIComponent(id)}/revoke`, { method: 'POST', body: JSON.stringify({ confirmed: true }) })
  validateWorkspaceCode(value?.code_record)
  if (value.code_record.id !== id || value.code_record.status !== 'revoked') throw new Error('撤销结果未完整返回，请核对状态。')
  return value.code_record
}
export async function redeemWorkspaceCode(code: string, name: string): Promise<AuthSession> {
  const value = await request<AuthSession>('/api/v1/workspace-codes/redeem', { method: 'POST', body: JSON.stringify({ code, name }) })
  if (!value?.user?.id || !Array.isArray(value.workspaces) || !value.current_workspace?.id || !['owner', 'admin', 'operator', 'viewer'].includes(value.current_workspace.role) || !value.workspaces.some(space => space.id === value.current_workspace?.id && space.role === value.current_workspace?.role)) throw new Error('创建结果未完整返回，请重试同一开通码核对。')
  return value
}
