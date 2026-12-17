function parseSafeHttpsUrl(value: string | null | undefined, allowedHosts: readonly string[]): string | null {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  try {
    const url = new URL(trimmed)
    if (url.protocol !== 'https:') return null
    if (url.username || url.password || url.port) return null
    if (!allowedHosts.includes(url.hostname.toLowerCase())) return null
    if (!url.pathname.startsWith('/') || url.pathname.length <= 1) return null
    return url.href
  } catch {
    return null
  }
}

export function safeTwimgMediaUrl(value: string | null | undefined): string | null {
  return parseSafeHttpsUrl(value, ['pbs.twimg.com', 'video.twimg.com'])
}

export function safeExternalLinkUrl(value: string | null | undefined, allowedHosts: readonly string[]): string | null {
  return parseSafeHttpsUrl(value, allowedHosts)
}
