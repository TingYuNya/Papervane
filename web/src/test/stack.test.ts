import { describe, expect, it } from 'vitest'
import { advance, chain, modern, tabOf } from '../app/stack'

const place = (pathname: string, search = '') => ({ pathname, search, hash: '' })
const paths = (stack: { pathname: string }[]) => stack.map((entry) => entry.pathname)

describe('屏幕栈', () => {
  it('直接打开深层页面时补齐上级', () => {
    expect(paths(chain(place('/deliveries/a'), 'k', 0))).toEqual(['/deliveries', '/deliveries/a'])
    expect(paths(chain(place('/'), 'k', 0))).toEqual(['/'])
  })
  it('前进压栈，返回出栈', () => {
    const home = chain(place('/'), 'a', 0)
    const pushed = advance(home, 'PUSH', place('/rules/x'), 'b', 1)
    expect([paths(pushed.stack), pushed.move]).toEqual([['/', '/rules/x'], 'push'])
    const popped = advance(pushed.stack, 'POP', place('/'), 'a', 0)
    expect([paths(popped.stack), popped.move]).toEqual([['/'], 'pop'])
  })
  it('没有历史时替换到上级也算返回', () => {
    const deep = chain(place('/channels/c'), 'a', 0)
    expect(advance(deep, 'REPLACE', place('/channels'), 'b', 0).move).toBe('pop')
  })
  it('切换标签和筛选不加深', () => {
    const home = chain(place('/'), 'a', 0)
    expect(advance(home, 'REPLACE', place('/settings'), 'b', 0).move).toBe('swap')
    const records = chain(place('/deliveries'), 'a', 0)
    expect(advance(records, 'REPLACE', place('/deliveries', '?status=sent'), 'b', 0).move).toBe('stay')
    const sources = chain(place('/sources'), 'a', 0)
    expect(advance(sources, 'REPLACE', place('/channels'), 'b', 0).move).toBe('stay')
  })
  it('旧网址换新，不认识的回首页', () => {
    expect(modern(place('/rules', '?new=1'))).toBe('/rules/new')
    expect(modern(place('/deliveries', '?delivery=d1'))).toBe('/deliveries/d1')
    expect(modern(place('/admin/users'))).toBe('/')
    expect(modern(place('/deliveries', '?status=sent'))).toBeNull()
  })
  it('详情页归到所属标签', () => {
    expect(tabOf('/channels/c')).toBe('connect')
    expect(tabOf('/rules/new')).toBe('home')
  })
})
