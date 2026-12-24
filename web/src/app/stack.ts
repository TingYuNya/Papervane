export interface Place {
  pathname: string
  search: string
  hash: string
}

export interface Entry extends Place {
  id: string
  /** 浏览器历史里的序号；由网址推导出的上层没有对应历史，记为 -1。 */
  idx: number
}

export type Move = 'push' | 'pop' | 'swap' | 'stay'

export type Tab = 'home' | 'records' | 'connect' | 'me'

export const tabRoots: Record<Tab, string> = { home: '/', records: '/deliveries', connect: '/sources', me: '/settings' }

const roots = new Map<string, Tab>([
  ['/', 'home'],
  ['/deliveries', 'records'],
  ['/sources', 'connect'],
  ['/channels', 'connect'],
  ['/settings', 'me'],
])

export function isRoot(pathname: string) {
  return roots.has(pathname)
}

/** 每个页面的上一级。没有历史可退时，返回键按这张表回去。 */
export function parentOf(pathname: string): string | null {
  if (isRoot(pathname)) return null
  if (pathname.startsWith('/rules/')) return '/'
  if (pathname.startsWith('/deliveries/')) return '/deliveries'
  if (pathname.startsWith('/sources/')) return '/sources'
  if (pathname.startsWith('/channels/')) return '/channels'
  if (pathname.startsWith('/settings/')) return '/settings'
  return '/'
}

export function tabOf(pathname: string): Tab {
  const root = roots.get(pathname)
  return root ?? tabOf(parentOf(pathname) ?? '/')
}

/** 需要专心完成的步骤页，暂时收起标签栏。 */
export function isTask(pathname: string) {
  return pathname === '/rules/new'
}

/** 直接打开深层网址时补齐上层页面，保证总有地方可返回。 */
export function chain(place: Place, key: string, idx: number): Entry[] {
  const list: Entry[] = [{ pathname: place.pathname, search: place.search, hash: place.hash, id: key, idx }]
  for (let up = parentOf(place.pathname); up; up = parentOf(up)) {
    list.unshift({ pathname: up, search: '', hash: '', id: `${key}:${up}`, idx: -1 })
  }
  return list
}

export function advance(stack: readonly Entry[], action: 'PUSH' | 'POP' | 'REPLACE', place: Place, key: string, idx: number): { stack: Entry[]; move: Move } {
  const top = stack.at(-1)
  const next: Entry = { pathname: place.pathname, search: place.search, hash: place.hash, id: key, idx }
  if (top?.pathname === place.pathname && (action !== 'PUSH' || isRoot(place.pathname))) {
    return { stack: [...stack.slice(0, -1), { ...top, ...place, idx }], move: 'stay' }
  }
  const sameRoot = (entry: Entry | undefined) => entry && isRoot(entry.pathname) && isRoot(place.pathname) && tabOf(entry.pathname) === tabOf(place.pathname)
  if (stack.length === 1 && sameRoot(top)) return { stack: [{ ...top!, ...place, idx }], move: 'stay' }

  if (action !== 'PUSH') {
    const at = stack.findIndex((entry) => entry.pathname === place.pathname && (action === 'REPLACE' || entry.idx === idx))
    if (at >= 0 && at < stack.length - 1) {
      return { stack: [...stack.slice(0, at), { ...stack[at]!, ...place, idx }], move: 'pop' }
    }
  }
  if (isRoot(place.pathname)) return { stack: [next], move: 'swap' }
  if (action === 'PUSH') return { stack: [...stack, next], move: 'push' }
  if (action === 'REPLACE') return { stack: [...stack.slice(0, -1), next], move: 'swap' }
  return { stack: chain(place, key, idx), move: 'swap' }
}

const pages = [/^\/$/, /^\/(deliveries|sources|channels|settings)$/, /^\/(rules|deliveries|sources|channels)\/[\w-]+$/, /^\/settings\/workspace$/]

/** 旧版网址进入后换成新网址，不认识的回首页。返回空表示网址正常。 */
export function modern({ pathname, search }: Place): string | null {
  const params = new URLSearchParams(search)
  const id = (name: string) => encodeURIComponent(params.get(name) ?? '')
  const clean = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname
  if ((clean === '/' || clean === '/rules') && params.get('new') === '1') return '/rules/new'
  if (clean === '/channels' && params.get('channel')) return `/channels/${id('channel')}`
  if (clean === '/deliveries' && params.get('delivery')) return `/deliveries/${id('delivery')}`
  if (clean === '/templates') return '/settings/workspace'
  if (!pages.some((page) => page.test(clean))) return '/'
  return clean === pathname ? null : `${clean}${search}`
}
