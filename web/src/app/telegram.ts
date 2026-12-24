import { hasMiniAppContext, loadTelegramSdk } from '../lib/telegramSdk'

const FLAG = 'papervane.mini-app'
const PAPER = '#fffbf5'

function detect() {
  try {
    // 站内跳转后地址里的启动参数会消失，刷新时靠这个标记认出小程序环境。
    if (hasMiniAppContext()) {
      window.sessionStorage.setItem(FLAG, '1')
      return true
    }
    return window.sessionStorage.getItem(FLAG) === '1'
  } catch {
    return hasMiniAppContext()
  }
}

let context: boolean | undefined

export function inMiniApp() {
  context ??= detect()
  return context
}

/** 仅供测试重置环境判断。 */
export function resetMiniAppContext() {
  context = undefined
}

function app() {
  return window.Telegram?.WebApp
}

function supports(version: string) {
  return app()?.isVersionAtLeast?.(version) ?? false
}

export async function prepareMiniApp() {
  if (!inMiniApp()) return
  await loadTelegramSdk()
  const web = app()
  if (!web) return
  web.ready?.()
  web.expand?.()
  if (supports('6.9')) {
    web.setHeaderColor?.(PAPER)
    web.setBackgroundColor?.(PAPER)
  }
  if (supports('7.10')) web.setBottomBarColor?.(PAPER)
  // 列表下拉不再把小程序整个收起。
  if (supports('7.7')) web.disableVerticalSwipes?.()
}

/** 有上一层时显示系统返回键，在首页改为退出前先询问。 */
export function syncBackButton(canGoBack: boolean, onBack: () => void) {
  const web = app()
  if (!inMiniApp() || !web) return () => {}
  if (supports('6.2')) {
    if (canGoBack) web.disableClosingConfirmation?.()
    else web.enableClosingConfirmation?.()
  }
  if (!supports('6.1') || !web.BackButton) return () => {}
  const button = web.BackButton
  if (!canGoBack) {
    button.hide?.()
    return () => {}
  }
  button.onClick?.(onBack)
  button.show?.()
  return () => button.offClick?.(onBack)
}

export const haptic = {
  tap: () => supports('6.1') && app()?.HapticFeedback?.impactOccurred?.('light'),
  pick: () => supports('6.1') && app()?.HapticFeedback?.selectionChanged?.(),
  done: () => supports('6.1') && app()?.HapticFeedback?.notificationOccurred?.('success'),
  fail: () => supports('6.1') && app()?.HapticFeedback?.notificationOccurred?.('error'),
}

/** 小程序内交给 Telegram 打开，避免外链把当前页面顶掉。返回是否已接管。 */
export function openExternal(url: string) {
  const web = app()
  if (!inMiniApp() || !web) return false
  if (new URL(url).hostname === 't.me' && web.openTelegramLink) {
    web.openTelegramLink(url)
    return true
  }
  if (web.openLink) {
    web.openLink(url)
    return true
  }
  return false
}

/** 左缘跟手返回只在没有浏览器自带手势的环境启用，避免两套手势打架。 */
export function ownsEdgeSwipe() {
  return inMiniApp() || window.matchMedia?.('(display-mode: standalone)').matches === true
}
