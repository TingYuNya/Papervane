import { describe, expect, it } from 'vitest'
import { formatWorkspaceDate } from '../lib/formatDate'

describe('工作空间时区', () => {
  it('将SQLite返回的无时区UTC日期与带Z日期一致显示', () => {
    expect(formatWorkspaceDate('2026-10-15T12:00:00', 'Asia/Shanghai')).toBe(formatWorkspaceDate('2026-10-15T12:00:00Z', 'Asia/Shanghai'))
    expect(formatWorkspaceDate('2026-10-15T12:00:00Z', 'Asia/Shanghai')).toContain('20:00:00')
    expect(formatWorkspaceDate('2026-10-15T12:00:00Z', 'America/New_York')).toContain('08:00:00')
  })
})
