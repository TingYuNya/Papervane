import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { CredentialHealthPanel } from '../components/CredentialHealthPanel'
const item = { provider: 'x', status: 'unknown', last_result: null, http_status: null, observed_at: null, last_success_at: null, rejected_at: null, observation_status: 'never' }
const snapshot = { items: [item, { ...item, provider: 'telegram', status: 'not_configured' }], observation: 'passive', stale_after_seconds: 900 }
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }) }
function mount() { render(<CredentialHealthPanel timezone="UTC" />) }
afterEach(() => vi.unstubAllGlobals())
describe('passive service access observations', () => {
  it('only reads cached records and marks never observed/unconfigured as unknown', async () => {
    const fetch = vi.fn(async () => response(snapshot));vi.stubGlobal('fetch',fetch);mount()
    expect(await screen.findByText('访问状态未知')).toBeVisible();expect(screen.getByText('未配置访问凭证')).toBeVisible()
    expect(screen.getAllByText('尚未观测')).toHaveLength(2)
    fireEvent.click(screen.getByRole('button',{name:'刷新访问记录'}));await screen.findByText('访问状态未知')
    expect(fetch).toHaveBeenCalledTimes(2)
    for (const call of fetch.mock.calls) expect(call).toEqual(['/api/v1/admin/credential-health', expect.objectContaining({ credentials: 'include' })])
  })
  it('reports workspace credentials without implying a global health observation', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...snapshot, items: [{ ...item, scope: 'workspace_credentials' }, snapshot.items[1]] }))); mount()
    expect(await screen.findByText(/工作空间凭证已配置/)).toBeVisible()
    expect(screen.getByText('访问状态未知')).toBeVisible()
    expect(screen.queryByText('存在成功请求记录')).not.toBeInTheDocument()
  })
  it('keeps prior 401 warning when last response is 403 and does not call the token expired', async () => {
    vi.stubGlobal('fetch',vi.fn(async () => response({...snapshot,items:[{...item,status:'authentication_rejected',last_result:'access_denied',http_status:403,observation_status:'fresh',observed_at:'2026-10-16T01:00:00Z',rejected_at:'2026-10-16T00:00:00Z'},snapshot.items[1]]})));mount()
    expect(await screen.findByText('认证拒绝尚未解除')).toBeVisible()
    expect(screen.getByText(/最近结果：访问被拒绝/)).toHaveTextContent('HTTP 403')
    expect(screen.getByText(/不能据此判定凭证失效/)).toBeVisible()
    expect(screen.getByText(/这不单独证明凭证已过期/)).toBeVisible()
  })
  it('labels stale successful observations without declaring current health', async () => {
    vi.stubGlobal('fetch',vi.fn(async () => response({...snapshot,items:[{...item,status:'healthy',last_result:'success',http_status:200,observation_status:'stale',observed_at:'2026-10-15T00:00:00Z',last_success_at:'2026-10-15T00:00:00Z'},snapshot.items[1]]})));mount()
    expect(await screen.findByText('旧观测')).toBeVisible();expect(screen.getByText(/以下为旧记录/)).toBeVisible()
    expect(screen.getByText(/最近结果：最近请求通过/)).toBeVisible()
    expect(screen.queryByText('服务正常',{exact:true})).not.toBeInTheDocument()
  })
  it('does not imply successful notifications when Telegram rejects authentication', async () => {
    vi.stubGlobal('fetch',vi.fn(async () => response({...snapshot,items:[item,{...item,provider:'telegram',status:'authentication_rejected',last_result:'authentication_rejected',http_status:401,observation_status:'fresh'}]})));mount()
    expect(await screen.findByText(/最近结果：认证被拒绝/)).toHaveTextContent('HTTP 401')
    expect(screen.getByText(/告警私信可能无法送达/)).toBeVisible()
  })
  it('hides old observations when a refresh fails and supports safe GET retry', async () => {
    vi.stubGlobal('fetch',vi.fn().mockResolvedValueOnce(response(snapshot)).mockResolvedValueOnce(response({detail:'读取暂不可用'},503)).mockResolvedValue(response(snapshot)));mount()
    await screen.findByText('访问状态未知');fireEvent.click(screen.getByRole('button',{name:'刷新访问记录'}))
    expect(await screen.findByRole('alert')).toHaveTextContent('读取暂不可用');expect(screen.queryByText('访问状态未知')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button',{name:'重新加载'}));expect(await screen.findByText('访问状态未知')).toBeVisible()
  })
  it.each([{}, {...snapshot,items:[item,item]}, {...snapshot,items:[{...item,http_status:'401'},snapshot.items[1]]}])('rejects malformed responses', async value => {
    vi.stubGlobal('fetch',vi.fn(async()=>response(value)));mount();expect(await screen.findByRole('alert')).toHaveTextContent('服务访问状态格式异常')
  })
})
