import { act, renderHook } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { useTask } from '../app/useTask'
import { ApiError } from '../lib/api'

it('连点只执行一次', async () => {
  const { result } = renderHook(() => useTask())
  let finish = () => {}
  const work = vi.fn(() => new Promise<void>((done) => (finish = done)))
  act(() => {
    void result.current.run('save', work)
    void result.current.run('save', work)
  })
  await act(async () => finish())
  expect(work).toHaveBeenCalledTimes(1)
  expect(result.current.busy).toBe('')
})

it('断线算结果未知，被拒绝不算', async () => {
  const { result } = renderHook(() => useTask())
  await act(() => result.current.run('save', () => Promise.reject(new ApiError(503, '连接中断'))))
  expect(result.current.unknown).toBe(true)
  act(() => result.current.reset())
  await act(() => result.current.run('save', () => Promise.reject(new ApiError(409, '已变化'))))
  expect([result.current.unknown, result.current.error]).toEqual([false, '已变化'])
})
