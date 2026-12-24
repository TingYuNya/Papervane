import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { App } from '../App'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

function open(me: () => Response) {
  vi.stubGlobal('fetch', vi.fn(async (path: string) => (path.endsWith('/auth/me') ? me() : json({ bot_url: 'https://t.me/demo_bot' }))))
  render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <App /> }])} />)
}

it('没登录时引导去 Telegram 打开', async () => {
  open(() => json({ detail: '未登录或会话已过期' }, 401))
  expect(await screen.findByRole('link', { name: '在 Telegram 里打开' })).toHaveProperty('href', 'https://t.me/demo_bot')
})

it('读取失败可以再试', async () => {
  let ready = false
  open(() => (ready ? json({ detail: '未登录或会话已过期' }, 401) : json(null, 500)))
  expect(await screen.findByText('没能登录')).toBeTruthy()
  ready = true
  await userEvent.click(screen.getByRole('button', { name: '再试一次' }))
  expect(await screen.findByText('Papervane')).toBeTruthy()
})

it('登录了但没有空间时提示先找机器人', async () => {
  open(() => json({ user: { id: 'u', first_name: '小林' }, workspaces: [], current_workspace: null }))
  expect(await screen.findByText('还差一步')).toBeTruthy()
})
