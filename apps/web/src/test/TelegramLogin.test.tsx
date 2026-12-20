import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'

function response(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
}

function installFetch(enabled = true, startUrl = 'javascript:alert(1)') {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith('/auth/me')) return response({ detail: '未登录' }, 401)
    if (String(input).endsWith('/auth/methods')) return response({ telegram_browser: enabled })
    if (String(input).endsWith('/browser/start')) return response({ authorization_url: startUrl })
    throw new Error('unexpected request')
  })
  vi.stubGlobal('fetch', fetch)
  vi.stubEnv('VITE_DEMO_AUTH', 'false')
  return fetch
}

function mount() { render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }])} />) }

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  window.history.replaceState(null, '', '/')
  document.querySelectorAll('script[src*="telegram.org"]').forEach((script) => script.remove())
})

describe('Telegram browser login', () => {
  it('本机体验跳过 Telegram 登录、登录方式查询和外部脚本', async () => {
    const fetch = installFetch()
    vi.stubEnv('VITE_LOCAL_PREVIEW', 'true')
    window.history.replaceState(null, '', '/#tgWebAppData=synthetic')
    mount()
    expect(await screen.findByRole('button', { name: '进入本机体验' })).toBeEnabled()
    expect(screen.getAllByRole('button')).toHaveLength(1)
    expect(document.querySelector('script[src*="telegram.org"]')).toBeNull()
    expect(fetch.mock.calls.every(([path]) => String(path).endsWith('/auth/me'))).toBe(true)
  })
  it('shows ordinary browser login without loading external SDK', async () => {
    installFetch()
    mount()
    expect(await screen.findByRole('button', { name: '使用 Telegram 登录' })).toBeEnabled()
    expect(document.querySelector('script[src*="telegram.org"]')).toBeNull()
  })

  it('describes unconfigured login without a dead action', async () => {
    installFetch(false)
    mount()
    expect(await screen.findByText('浏览器登录尚未配置，请从 Telegram Mini App 打开。')).toBeVisible()
    expect(screen.queryByRole('button', { name: '使用 Telegram 登录' })).not.toBeInTheDocument()
  })

  it('rejects a malformed authorization redirect and allows retry', async () => {
    const fetch = installFetch()
    mount()
    fireEvent.click(await screen.findByRole('button', { name: '使用 Telegram 登录' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('登录地址无效')
    expect(screen.getByRole('button', { name: '使用 Telegram 登录' })).toBeEnabled()
    expect(fetch).toHaveBeenCalledWith('/api/v1/auth/telegram/browser/start', expect.objectContaining({ method: 'POST', credentials: 'include' }))
  })

  it('shows safe callback error and removes URL marker', async () => {
    installFetch()
    window.history.replaceState(null, '', '/?telegram_login=failed')
    mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('Telegram 登录未完成')
    await waitFor(() => expect(window.location.search).toBe(''))
  })

  it('external SDK failure does not block browser fallback', async () => {
    installFetch()
    window.history.replaceState(null, '', '/#tgWebAppData=synthetic')
    mount()
    expect(await screen.findByRole('button', { name: '使用 Telegram 登录' })).toBeEnabled()
    await waitFor(() => expect(document.querySelector('script[src*="telegram.org"]')).not.toBeNull())
    fireEvent.error(document.querySelector('script[src*="telegram.org"]')!)
    expect(await screen.findByRole('alert')).toHaveTextContent('Telegram 组件加载失败')
    expect(screen.getByRole('button', { name: '重新加载 Telegram 组件' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '使用 Telegram 登录' })).toBeEnabled()
  })
})
