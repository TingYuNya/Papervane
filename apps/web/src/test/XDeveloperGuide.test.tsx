import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { XDeveloperGuide } from '../components/XDeveloperGuide'

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function openGuide(summaryText = 'X API 新手图文教程') {
  const details = screen.getByText(summaryText).closest('details') as HTMLDetailsElement
  fireEvent.click(screen.getByText(summaryText))
  if (!details.open) {
    details.open = true
    fireEvent(details, new Event('toggle'))
  }
  return details
}

function closeGuide(details: HTMLDetailsElement) {
  details.open = false
  fireEvent(details, new Event('toggle'))
}

it('展示 3 步清单与 Papervane 品牌，折叠常见问题且保留相邻凭证草稿而不请求或持久化', () => {
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  const storage = vi.spyOn(Storage.prototype, 'setItem')
  const { container } = render(
    <>
      <input aria-label="凭证草稿" defaultValue="unsaved" />
      <XDeveloperGuide audience="manager" configured />
    </>,
  )

  const details = openGuide()
  expect(details).toHaveAttribute('open')

  const headings = screen.getAllByRole('heading', { level: 3 }).map((el) => el.textContent)
  expect(headings).toEqual(['创建应用', '复制 Bearer Token', '粘贴并保存'])

  expect(container.textContent).toContain('Papervane')
  expect(container.textContent).not.toMatch(/RelayDesk/i)

  const portalLink = screen.getByRole('link', { name: /打开 X Developer Portal/ })
  expect(portalLink).toHaveAttribute('href', 'https://console.x.com/')
  expect(portalLink).toHaveAttribute('target', '_blank')
  expect(portalLink).toHaveAttribute('rel', 'noopener noreferrer')

  expect(screen.getByLabelText('英文用途说明')).toBeInTheDocument()

  const faqSummary = screen.getByText('常见问题')
  const faqDetails = faqSummary.closest('details') as HTMLDetailsElement
  expect(faqDetails).not.toHaveAttribute('open')
  fireEvent.click(faqSummary)
  expect(screen.getByText('看不到或遗失了 Bearer Token？')).toBeInTheDocument()
  expect(screen.getByText('X API 会产生费用吗？')).toBeInTheDocument()
  expect(screen.getByText('保存后为什么没有新消息？')).toBeInTheDocument()

  expect(screen.getByLabelText('凭证草稿')).toHaveValue('unsaved')
  expect(fetch).not.toHaveBeenCalled()
  expect(storage).not.toHaveBeenCalled()
})

it('复制英文用途说明后按钮变为已复制并在 2 秒后自动恢复，收起教程也会立即重置', async () => {
  vi.useFakeTimers()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  render(<XDeveloperGuide audience="manager" />)

  const details = openGuide()
  const button = screen.getByRole('button', { name: '复制用途说明' })
  const textarea = screen.getByLabelText('英文用途说明') as HTMLTextAreaElement

  await act(async () => {
    fireEvent.click(button)
  })
  expect(button).toHaveTextContent('已复制')
  expect(button).toHaveAttribute('data-copied', 'true')
  expect(screen.getByRole('status')).toHaveTextContent('请按你的实际用途修改')
  expect(writeText).toHaveBeenCalledWith(textarea.value)

  act(() => {
    vi.advanceTimersByTime(2000)
  })
  expect(button).toHaveTextContent('复制用途说明')
  expect(button).not.toHaveAttribute('data-copied')
  expect(screen.queryByRole('status')).not.toBeInTheDocument()

  // Closing the outer guide immediately resets copied feedback
  await act(async () => {
    fireEvent.click(button)
  })
  expect(button).toHaveTextContent('已复制')
  closeGuide(details)
  expect(button).toHaveTextContent('复制用途说明')
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})

it('复制失败时选中英文用途说明文本以便手动复制，不错误显示已复制', async () => {
  vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
  render(<XDeveloperGuide audience="manager" />)
  openGuide()
  fireEvent.click(screen.getByRole('button', { name: '复制用途说明' }))
  expect(await screen.findByRole('status')).toHaveTextContent('无法自动复制')
  const text = screen.getByLabelText('英文用途说明') as HTMLTextAreaElement
  expect(text).toHaveFocus()
  expect(text.selectionStart).toBe(0)
  expect(text.selectionEnd).toBe(text.value.length)
  expect(screen.getByRole('button', { name: '复制用途说明' })).toBeInTheDocument()
})

it('收起教程后迟到的复制失败结果不会显示错误或抢走焦点，可选模式下展示可选标题', async () => {
  let reject!: (reason: Error) => void
  vi.stubGlobal('navigator', { clipboard: { writeText: () => new Promise<void>((_, fail) => { reject = fail }) } })
  const { container } = render(<XDeveloperGuide audience="member" optional />)
  const details = openGuide('官方 X API 接入指南（可选参考）')
  expect(container.textContent).toContain('Papervane')
  expect(container.textContent).not.toMatch(/RelayDesk/i)

  fireEvent.click(screen.getByRole('button', { name: '复制用途说明' }))
  closeGuide(details)
  await act(async () => {
    reject(new Error('denied'))
  })
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(screen.getByLabelText('英文用途说明')).not.toHaveFocus()
})
