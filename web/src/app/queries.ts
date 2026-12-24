import { useApp } from './context'
import { useLive } from './data'

const HALF_MINUTE = 30_000

export function useOverview() {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/overview`, api.overview, HALF_MINUTE)
}
export function useRules() {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/rules`, api.rules, HALF_MINUTE)
}
export function useSources() {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/sources`, api.sources, HALF_MINUTE)
}
export function useChannels(every = HALF_MINUTE) {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/channels`, api.channels, every)
}
export function useChannel(id: string) {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/channels/${id}`, () => api.channel(id))
}
export function useRecord(id: string) {
  const { api, workspace } = useApp()
  return useLive(`${workspace.id}/records/${id}`, () => api.record(id), 10_000)
}
