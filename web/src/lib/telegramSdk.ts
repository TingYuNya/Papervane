let loading: Promise<void> | undefined

export function loadTelegramSdk(): Promise<void> {
  if (window.Telegram?.WebApp) return Promise.resolve()
  if (loading) return loading
  loading = new Promise<void>((resolve, reject) => {
    const script = document.createElement('script')
    script.src = 'https://telegram.org/js/telegram-web-app.js'
    script.async = true
    const finish = (error?: Error) => {
      window.clearTimeout(timer)
      script.onload = null
      script.onerror = null
      if (error) { script.remove(); loading = undefined; reject(error) } else resolve()
    }
    const timer = window.setTimeout(() => finish(new Error('Telegram 组件加载超时，请重试或使用浏览器登录')), 8000)
    script.onload = () => finish(window.Telegram?.WebApp ? undefined : new Error('Telegram 组件不可用'))
    script.onerror = () => finish(new Error('Telegram 组件加载失败，请重试或使用浏览器登录'))
    document.head.append(script)
  })
  return loading
}

export function hasMiniAppContext(): boolean {
  return Boolean(window.Telegram?.WebApp?.initData || new URLSearchParams(window.location.hash.slice(1)).has('tgWebAppData'))
}
