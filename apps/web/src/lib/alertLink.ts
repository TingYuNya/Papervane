const key = 'relaydesk.alert-login-return'
const idPattern = /^[A-Za-z0-9_-]{1,36}$/
export function parseAlertLink(path: string) {
  if (!path.startsWith('/alerts?') || path.includes('#') || path.includes('\\')) return null
  const params = new URLSearchParams(path.slice('/alerts?'.length))
  const names = ['workspace', 'channel', 'event'] as const
  if ([...params.keys()].length !== 3 || names.some(name => params.getAll(name).length !== 1 || !idPattern.test(params.get(name) ?? ''))) return null
  const workspace = params.get('workspace')!, channel = params.get('channel')!, event = params.get('event')!
  return { workspace, channel, event, path: `/alerts?${new URLSearchParams({ workspace, channel, event })}` }
}
export function rememberAlertLogin(path: string) {
  const target = parseAlertLink(path)
  if (target) window.sessionStorage.setItem(key, JSON.stringify({ path: target.path, expires: Date.now() + 15 * 60_000 }))
}
export function consumeAlertLogin(): string | null {
  const raw = window.sessionStorage.getItem(key)
  window.sessionStorage.removeItem(key)
  try {
    const value = JSON.parse(raw ?? 'null')
    return value && typeof value.path === 'string' && typeof value.expires === 'number' && value.expires > Date.now() ? parseAlertLink(value.path)?.path ?? null : null
  } catch { return null }
}
