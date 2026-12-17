import { fireEvent, render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { Avatar } from '../components/Avatar'
const source = '/api/v1/workspaces/w/x-sources/s/avatar'
describe('authenticated resource avatars', () => {
  it('shows local same-origin image without referrer or redundant accessible label', () => {
    const { container } = render(<Avatar name="样本" src={source} />)
    const image = container.querySelector('img')!
    expect(image).toHaveAttribute('src', source); expect(image).toHaveAttribute('alt', ''); expect(image).toHaveAttribute('referrerpolicy', 'no-referrer')
  })
  it('uses name fallback on failure and does not retry same source on rerender', () => {
    const { container, rerender } = render(<Avatar name="样本" src={source} />)
    fireEvent.error(container.querySelector('img')!)
    expect(container).toHaveTextContent('样');expect(container.querySelector('img')).toBeNull()
    rerender(<Avatar name="名字更新" src={source} />)
    expect(container).toHaveTextContent('名');expect(container.querySelector('img')).toBeNull()
    rerender(<Avatar name="新来源" src="/api/v1/workspaces/w/channels/c/avatar" />)
    expect(container.querySelector('img')).not.toBeNull()
  })
  it.each([null, 'https://api.telegram.org/file/botSENSITIVE/avatar.jpg', '//example.com/a', '/api/v1/workspaces/w/channels/c/avatar?token=hidden', '/api/v1/workspaces/w/channels/../avatar', 'data:image/svg+xml,untrusted'])('rejects missing or unsafe image source %s', src => {
    const { container } = render(<Avatar name=" Alice" src={src} />)
    expect(container.querySelector('img')).toBeNull();expect(container).toHaveTextContent('A')
  })
})
