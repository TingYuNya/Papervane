import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { MediaPreviewGrid } from '../components/MediaPreviewGrid'

describe('MediaPreviewGrid', () => {
  it('显示图片缩略图、设置 no-referrer 并在加载失败时给出占位状态', () => {
    render(<MediaPreviewGrid items={[{ type: 'photo', url: 'https://pbs.twimg.com/example.jpg' }]} />)
    const image = screen.getByRole('img', { name: '图片 1' })
    expect(image).toHaveAttribute('src', 'https://pbs.twimg.com/example.jpg')
    expect(image).toHaveAttribute('referrerpolicy', 'no-referrer')
    fireEvent.error(image)
    expect(screen.getByRole('img', { name: '图片 1暂时无法预览' })).toBeInTheDocument()
  })

  it('视频没有预览图时不把视频地址当图片加载', () => {
    render(<MediaPreviewGrid items={[{ type: 'video', url: 'https://video.twimg.com/example.mp4' }]} />)
    expect(screen.getByRole('img', { name: '视频 1暂无缩略图' })).toBeInTheDocument()
    expect(screen.queryByRole('img', { name: '视频 1' })).not.toBeInTheDocument()
  })

  it.each([
    'http://pbs.twimg.com/insecure.jpg',
    'https://evil.example.com/tracker.png',
    'https://user:pass@pbs.twimg.com/auth.jpg',
    'javascript:alert(1)',
    'data:image/svg+xml,<svg/>',
    'https://pbs.twimg.com/',
    'https://pbs.twimg.com.evil.com/spoof.jpg',
  ])('拦截不可信或恶意媒体预览地址 %s，绝不渲染 img 标签', (maliciousUrl) => {
    const { container } = render(<MediaPreviewGrid items={[{ type: 'photo', url: maliciousUrl, preview_url: maliciousUrl }]} />)
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByRole('img', { name: '图片 1暂无缩略图' })).toBeInTheDocument()
  })

  it('compact 变体支持 maxItems 截断与 +N 提示，并在切换图片地址后重置失败占位', () => {
    const { rerender } = render(
      <MediaPreviewGrid
        variant="compact"
        maxItems={2}
        items={[
          { type: 'photo', url: 'https://pbs.twimg.com/one.jpg', alt_text: '图一' },
          { type: 'video', preview_url: 'https://pbs.twimg.com/two.jpg', alt_text: '视频二' },
          { type: 'photo', url: 'https://pbs.twimg.com/three.jpg', alt_text: '图三' },
          { type: 'photo', url: 'https://pbs.twimg.com/four.jpg', alt_text: '图四' },
        ]}
      />,
    )
    const list = screen.getByRole('list', { name: '媒体预览' })
    expect(list).toHaveAttribute('data-variant', 'compact')
    expect(list).toHaveAttribute('data-count', '2')
    expect(screen.getByRole('img', { name: '图一' })).toHaveAttribute('referrerpolicy', 'no-referrer')
    expect(screen.getByLabelText('另有 2 项媒体')).toHaveTextContent('+2')
    expect(screen.queryByRole('img', { name: '图三' })).not.toBeInTheDocument()

    fireEvent.error(screen.getByRole('img', { name: '图一' }))
    expect(screen.getByRole('img', { name: '图片 1暂时无法预览' })).toBeInTheDocument()

    rerender(
      <MediaPreviewGrid
        variant="compact"
        items={[{ type: 'photo', url: 'https://pbs.twimg.com/recovered.jpg', alt_text: '新图' }]}
      />,
    )
    expect(screen.getByRole('img', { name: '新图' })).toHaveAttribute('src', 'https://pbs.twimg.com/recovered.jpg')
  })
})
