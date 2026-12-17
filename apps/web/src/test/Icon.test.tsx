import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { BrandMark, TelegramPlaneMark, XBrandMark } from '../components/BrandMarks'
import { Icon, resolveIconWeight, type IconName } from '../components/Icon'
import { ICON_NAMES } from '../components/iconRegistry'

describe('semantic icon contract', () => {
  it('keeps decorative SVGs out of accessible control names and emits no inline style for inherit color', () => {
    const { container } = render(
      <button>
        <Icon name="pause" size={16} />
        暂停
      </button>,
    )
    expect(screen.getByRole('button', { name: '暂停' })).toBeInTheDocument()
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
    const svg = container.querySelector('svg')
    expect(svg).toHaveAttribute('viewBox', '0 0 56 56')
    expect(svg).toHaveAttribute('aria-hidden', 'true')
    expect(svg).toHaveAttribute('focusable', 'false')
    expect(svg).toHaveAttribute('fill', 'currentColor')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '0.6')
    expect(svg).toHaveAttribute('stroke-linecap', 'round')
    expect(svg).toHaveAttribute('stroke-linejoin', 'round')
    expect(svg).not.toHaveAttribute('style')
    expect(svg).not.toHaveAttribute('data-state')
    expect(svg).not.toHaveAttribute('data-motion')
  })

  it('names standalone icons, applies semantic CSS vars, and changes geometry for the active state', () => {
    const { rerender } = render(<Icon name="overview" label="运行概览" />)
    const beforeSvg = screen.getByRole('img', { name: '运行概览' })
    const beforeHtml = beforeSvg.innerHTML
    expect(beforeSvg).toHaveAttribute('viewBox', '0 0 56 56')
    expect(beforeSvg).toHaveAttribute('data-weight', 'regular')
    expect(beforeSvg).toHaveAttribute('stroke', 'currentColor')
    expect(beforeSvg).toHaveAttribute('stroke-width', '0.3')
    expect(beforeSvg).not.toHaveAttribute('aria-hidden')

    rerender(<Icon name="overview" label="运行概览" state="active" color="accent" />)
    const activeSvg = screen.getByRole('img', { name: '运行概览' })
    expect(activeSvg).toHaveAttribute('data-state', 'active')
    expect(activeSvg).toHaveAttribute('data-weight', 'fill')
    expect(activeSvg).toHaveAttribute('stroke', 'none')
    expect(activeSvg).not.toHaveAttribute('stroke-width')
    expect(activeSvg).toHaveStyle({ color: 'var(--accent-text)' })
    expect(activeSvg.innerHTML).not.toEqual(beforeHtml)
    expect(activeSvg).not.toHaveAttribute('aria-hidden')
  })

  it('renders every registered IconName on the SF56 56x56 viewBox with currentColor fill', () => {
    expect(ICON_NAMES.length).toBe(45)
    expect(ICON_NAMES).toContain('globe')

    const { container } = render(
      <div>
        {ICON_NAMES.map((name) => (
          <Icon key={name} name={name} />
        ))}
      </div>,
    )

    for (const name of ICON_NAMES) {
      const svg = container.querySelector(`svg[data-icon="${name}"]`)
      expect(svg).not.toBeNull()
      expect(svg).toHaveAttribute('viewBox', '0 0 56 56')
      expect(svg).toHaveAttribute('width', '20')
      expect(svg).toHaveAttribute('height', '20')
      expect(svg).toHaveAttribute('fill', 'currentColor')
      expect(svg).toHaveAttribute('data-weight', 'regular')
      expect(svg).toHaveAttribute('aria-hidden', 'true')
      expect(svg).toHaveAttribute('focusable', 'false')
      expect(svg).not.toHaveAttribute('style')
      expect(svg?.querySelectorAll('path, circle, rect, line, polyline, polygon').length).toBeGreaterThan(0)
    }
  })

  it('resolves SF-style optical weights and stroke compensation by size, active state, and explicit override', () => {
    expect(resolveIconWeight(14, 'default')).toBe('bold')
    expect(resolveIconWeight(16, 'default')).toBe('regular')
    expect(resolveIconWeight(20, 'default')).toBe('regular')
    expect(resolveIconWeight(24, 'active')).toBe('fill')
    expect(resolveIconWeight(14, 'active')).toBe('fill')
    expect(resolveIconWeight(20, 'default', 'bold')).toBe('bold')
    expect(resolveIconWeight(14, 'active', 'regular')).toBe('regular')

    const { container, rerender } = render(<Icon name="next" size={14} />)
    let svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'bold')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '1')
    expect(svg).toHaveAttribute('stroke-linecap', 'round')
    expect(svg).toHaveAttribute('stroke-linejoin', 'round')

    rerender(<Icon name="add" size={16} />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'regular')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '0.6')

    rerender(<Icon name="permissions" size={18} />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'regular')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '0.6')

    rerender(<Icon name="overview" size={20} />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'regular')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '0.3')

    rerender(<Icon name="back" size={18} weight="bold" />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'bold')
    expect(svg).toHaveAttribute('stroke', 'currentColor')
    expect(svg).toHaveAttribute('stroke-width', '1.35')

    rerender(<Icon name="loading" size={20} motion="spin" />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'regular')
    expect(svg).toHaveAttribute('data-motion', 'spin')
    expect(svg).toHaveAttribute('stroke', 'none')
    expect(svg).not.toHaveAttribute('stroke-width')
    expect(svg).not.toHaveAttribute('data-state')

    rerender(<Icon name="loading" size={24} state="disabled" />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'regular')
    expect(svg).toHaveAttribute('data-state', 'disabled')
    expect(svg).toHaveAttribute('stroke', 'none')
    expect(svg).not.toHaveAttribute('data-motion')

    rerender(<Icon name="overview" size={20} state="active" />)
    svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('data-weight', 'fill')
    expect(svg).toHaveAttribute('data-state', 'active')
    expect(svg).toHaveAttribute('stroke', 'none')
    expect(svg).not.toHaveAttribute('stroke-width')
  })

  it('scales internal strokes on stroked SF56 glyphs (key, bot) and swaps to solid fills when active', () => {
    for (const name of ['key', 'bot'] as const) {
      const { container, rerender, unmount } = render(<Icon name={name} size={20} />)
      let svg = container.querySelector('svg')!
      let outlinePath = svg.querySelector('path')!
      const outlineHtml = svg.innerHTML
      expect(svg).toHaveAttribute('stroke', 'none')
      expect(svg).not.toHaveAttribute('stroke-width')
      expect(outlinePath).toHaveAttribute('fill', 'none')
      expect(outlinePath).toHaveAttribute('stroke', 'currentColor')
      expect(outlinePath).toHaveAttribute('stroke-width', '4.1')

      rerender(<Icon name={name} size={16} />)
      expect(container.querySelector('svg path')).toHaveAttribute('stroke-width', '4.5')

      rerender(<Icon name={name} size={18} />)
      expect(container.querySelector('svg path')).toHaveAttribute('stroke-width', '4.5')

      rerender(<Icon name={name} size={14} />)
      expect(container.querySelector('svg')).toHaveAttribute('data-weight', 'bold')
      expect(container.querySelector('svg path')).toHaveAttribute('stroke-width', '4.9')

      rerender(<Icon name={name} size={20} weight="bold" />)
      expect(container.querySelector('svg path')).toHaveAttribute('stroke-width', '5.3')

      rerender(<Icon name={name} size={20} state="active" />)
      svg = container.querySelector('svg')!
      outlinePath = svg.querySelector('path')!
      expect(svg).toHaveAttribute('data-weight', 'fill')
      expect(svg).toHaveAttribute('stroke', 'none')
      expect(outlinePath).toHaveAttribute('fill-rule', 'evenodd')
      expect(svg.innerHTML).not.toEqual(outlineHtml)
      unmount()
    }
  })

  it('renders the 8-petal Apple UIActivityIndicatorView for loading without optical stroke boost', () => {
    const { container } = render(<Icon name="loading" size={14} motion="spin" />)
    const svg = container.querySelector('svg')!
    expect(svg).toHaveAttribute('viewBox', '0 0 56 56')
    expect(svg).toHaveAttribute('stroke', 'none')
    expect(svg).not.toHaveAttribute('stroke-width')

    const petals = Array.from(svg.querySelectorAll('rect'))
    expect(petals).toHaveLength(8)
    expect(petals.map((el) => el.getAttribute('opacity'))).toEqual([
      '1',
      '0.86',
      '0.72',
      '0.58',
      '0.46',
      '0.34',
      '0.24',
      '0.14',
    ])
  })

  it('maps every semantic color token cleanly without inline style for inherit', () => {
    const { container: inheritContainer, unmount: unmountInherit } = render(
      <Icon name="info" color="inherit" />,
    )
    expect(inheritContainer.querySelector('svg')).not.toHaveAttribute('style')
    unmountInherit()

    const colorCases = [
      ['accent', 'var(--accent-text)'],
      ['muted', 'var(--ink-3)'],
      ['success', 'var(--ok)'],
      ['warning', 'var(--warn)'],
      ['error', 'var(--danger)'],
      ['info', 'var(--info)'],
    ] as const

    for (const [color, expectedVar] of colorCases) {
      const { container, unmount } = render(<Icon name="info" color={color} />)
      expect(container.querySelector('svg')).toHaveStyle({ color: expectedVar })
      unmount()
    }
  })

  it('switches active geometry across all 10 navigation and section icons', () => {
    const activeNames: IconName[] = [
      'overview',
      'rules',
      'deliveries',
      'settings',
      'channel',
      'source',
      'template',
      'members',
      'permissions',
      'admin',
    ]
    for (const name of activeNames) {
      const { container, rerender, unmount } = render(<Icon name={name} />)
      const regularSvg = container.querySelector('svg')!
      const regularHtml = regularSvg.innerHTML
      expect(regularSvg).toHaveAttribute('data-weight', 'regular')
      expect(regularSvg).toHaveAttribute('stroke', 'currentColor')
      expect(regularSvg).toHaveAttribute('stroke-width', '0.3')

      rerender(<Icon name={name} state="active" />)
      const activeSvg = container.querySelector('svg')!
      expect(activeSvg).toHaveAttribute('data-weight', 'fill')
      expect(activeSvg).toHaveAttribute('stroke', 'none')
      expect(activeSvg).not.toHaveAttribute('stroke-width')
      expect(activeSvg.innerHTML).not.toEqual(regularHtml)
      unmount()
    }
  })

  it('maps Apple-native rules, deliveries, and globe icons with active geometry swaps', () => {
    const { container } = render(
      <div>
        <Icon name="rules" />
        <Icon name="bolt" />
        <Icon name="deliveries" />
        <Icon name="empty" />
        <Icon name="globe" />
        <Icon name="globe" state="active" />
      </div>,
    )

    const rulesSvg = container.querySelector('svg[data-icon="rules"]')!
    const boltSvg = container.querySelector('svg[data-icon="bolt"]')!
    const deliveriesSvg = container.querySelector('svg[data-icon="deliveries"]')!
    const emptySvg = container.querySelector('svg[data-icon="empty"]')!
    const globeRegular = container.querySelector('svg[data-icon="globe"][data-weight="regular"]')!
    const globeActive = container.querySelector('svg[data-icon="globe"][data-weight="fill"]')!

    expect(rulesSvg.innerHTML).toEqual(boltSvg.innerHTML)
    expect(deliveriesSvg.innerHTML).toEqual(emptySvg.innerHTML)
    expect(globeActive.innerHTML).not.toEqual(globeRegular.innerHTML)
    expect(globeActive).toHaveAttribute('stroke', 'none')
    expect(globeActive.querySelector('path')).toHaveAttribute('fill-rule', 'evenodd')
  })

  it('renders monochrome geometric BrandMark without filters, gradients, or accent blue', () => {
    const { container } = render(
      <div>
        <BrandMark size={20} />
        <BrandMark size={28} />
        <BrandMark size={56} />
        <XBrandMark size={16} className="x-mark" />
        <TelegramPlaneMark size={16} className="tg-mark" />
      </div>,
    )

    const svgs = container.querySelectorAll('svg')
    expect(svgs).toHaveLength(5)
    expect(container.querySelector('filter, linearGradient, radialGradient, defs')).toBeNull()

    const [brandSm, brandMd, brandLg, xMark, tgMark] = Array.from(svgs)
    for (const [el, size] of [
      [brandSm, '20'],
      [brandMd, '28'],
      [brandLg, '56'],
    ] as const) {
      expect(el).toBeDefined()
      if (!el) continue
      expect(el).toHaveClass('brand-symbol')
      expect(el).toHaveAttribute('viewBox', '0 0 32 32')
      expect(el).toHaveAttribute('width', size)
      expect(el).toHaveAttribute('height', size)
      expect(el).toHaveAttribute('aria-hidden', 'true')
      expect(el).toHaveAttribute('focusable', 'false')

      const paths = el.querySelectorAll('path')
      expect(paths).toHaveLength(3)
      expect(paths[0]).toHaveAttribute('fill', 'var(--ink, #1C1C1E)')
      expect(paths[1]).toHaveAttribute('fill', 'var(--surface, #FFFFFF)')
      expect(paths[2]).toHaveAttribute('fill', 'var(--surface, #FFFFFF)')
      expect(paths[2]).toHaveAttribute('fill-opacity', '0.58')
    }

    expect(xMark).toHaveClass('x-mark')
    expect(xMark).toHaveAttribute('fill', 'currentColor')
    expect(xMark).toHaveAttribute('width', '16')

    expect(tgMark).toHaveClass('tg-mark')
    expect(tgMark).toHaveAttribute('fill', 'currentColor')
    expect(tgMark).toHaveAttribute('width', '16')
  })
})
