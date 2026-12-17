import { ApiError, request } from './api'

export type ResourceKind = 'users' | 'workspaces' | 'channels' | 'sources' | 'subscriptions'
export interface PlatformResource {
  id: string
  name: string
  username?: string | null
  telegram_id?: string
  owned_workspaces?: number
  personal?: boolean
  owner_user_ids?: string[]
  active_channels?: number
  consecutive_failures?: number
  active_subscriptions?: number
  today_sent?: number | null
  workspace_id?: string
  workspace_name?: string
  workspace_count?: number
  status?: string
}
export interface ResourceScope { kind: ResourceKind; query: string; owner?: { id: string; name: string }; workspace?: { id: string; name: string }; cursor?: string }
export interface PlatformResourcePage { kind: ResourceKind; items: PlatformResource[]; next_cursor: string | null; day_utc: string; owner_user_id: string | null; workspace_id: string | null }
const validCount = (value: unknown) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
export async function fetchPlatformResources(scope: ResourceScope): Promise<PlatformResourcePage> {
  const params = new URLSearchParams({ query: scope.query, limit: '25' })
  if (scope.owner) params.set('owner_user_id', scope.owner.id)
  if (scope.workspace) params.set('workspace_id', scope.workspace.id)
  if (scope.cursor) params.set('cursor', scope.cursor)
  const result = await request<PlatformResourcePage>(`/api/v1/admin/resources/${scope.kind}?${params}`)
  if (!result || result.kind !== scope.kind || result.owner_user_id !== (scope.owner?.id ?? null) || result.workspace_id !== (scope.workspace?.id ?? null)
    || typeof result.day_utc !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(result.day_utc)
    || !(result.next_cursor === null || typeof result.next_cursor === 'string') || !Array.isArray(result.items)
    || result.items.some(item => !item || typeof item.id !== 'string' || typeof item.name !== 'string'
      || (item.username !== undefined && item.username !== null && typeof item.username !== 'string')
      || (item.status !== undefined && typeof item.status !== 'string')
      || (scope.kind === 'users' && (!validCount(item.owned_workspaces) || typeof item.telegram_id !== 'string'))
      || (scope.kind === 'workspaces' && (!validCount(item.active_channels) || !validCount(item.active_subscriptions) || !(item.today_sent === null || validCount(item.today_sent)) || !Array.isArray(item.owner_user_ids) || item.owner_user_ids.some(id => typeof id !== 'string')))
      || (['channels', 'subscriptions'].includes(scope.kind) && (typeof item.workspace_id !== 'string' || typeof item.workspace_name !== 'string'))
      || (['channels', 'sources'].includes(scope.kind) && !validCount(item.active_subscriptions))
      || (scope.kind === 'sources' && !validCount(item.workspace_count)))) throw new ApiError(502, '平台资源格式异常，请重新查询')
  return result
}
export async function pauseOwnedWorkspace(workspaceId: string, ownerId?: string) {
  const result = await request<{ paused_count: number; target_type: string; target_id: string }>('/api/v1/admin/pause-subscriptions', {
    method: 'POST', body: JSON.stringify({ target_type: 'workspace', target_id: workspaceId, confirmed: true, ...(ownerId ? { expected_owner_user_id: ownerId } : {}) }),
  })
  if (!result || !validCount(result.paused_count) || result.target_type !== 'workspace' || result.target_id !== workspaceId) throw new ApiError(502, '暂停结果格式异常，请重新查询核对')
  return result
}
