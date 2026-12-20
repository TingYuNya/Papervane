import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChannelsPage } from '../pages/ChannelsPage'
import { ChannelDetailsPage } from '../pages/ChannelDetailsPage'
const channel = { id: 'c1', title: '目标频道', telegram_chat_id: -123, username: null, timezone: 'UTC', status: 'active', bot_can_post: true, template_layout: null, alert_recipient_user_ids: null, disconnected_at: null, last_permission_checked_at: null }
const details = { channel, subscription_count: 3, active_subscription_count: 2, last_sent_at: null, recent_deliveries: [], can_manage: true, alert_recipient_options: [{user_id:'u1',first_name:'频道管理员',username:'synthetic'}] }
function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }) }
function setup(patch?: (init: RequestInit) => Promise<Response>, disconnect?: () => Promise<Response>, manage = true) {
  let disconnected = false
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    if (path.endsWith('/details')) return response({...details,can_manage:manage,channel:disconnected?{...channel,status:'disabled',bot_can_post:false}:channel})
    if (path.endsWith('/disconnect')) { if(disconnect)return disconnect();disconnected=true;return response({channel:{...channel,status:'disabled',bot_can_post:false},paused_subscriptions:2,skipped_deliveries:4}) }
    if (init?.method==='PATCH') return patch ? patch(init) : response({...channel,...JSON.parse(String(init.body))})
    if(path.endsWith('/channels'))return response([channel,{...channel,id:'c2',title:'其他频道'}])
    if(path.includes('/deliveries/page'))return response({items:[],next_cursor:null})
    if(path.endsWith('/test-deliveries'))return response([])
    throw new Error(path)
  });vi.stubGlobal('fetch',fetch);return fetch
}
function mount() { render(<MemoryRouter><ChannelDetailsPage workspaceId="w1" channelId="c1" timezone="UTC" role="owner" /></MemoryRouter>) }
afterEach(() => vi.unstubAllGlobals())
describe('channel lifecycle details', () => {
  it('reads ready-channel URL filter and separates lost permission from disabled', async () => {
    vi.stubGlobal('fetch', vi.fn(async()=>response([channel,{...channel,id:'c2',title:'权限丢失频道',status:'permission_lost',bot_can_post:false},{...channel,id:'c3',title:'停用频道',status:'disabled',bot_can_post:false},{...channel,id:'c4',title:'不可发布频道',status:'active',bot_can_post:false}])))
    render(<MemoryRouter initialEntries={['/channels?status=active']}><ChannelsPage workspaceId="w1" role="owner" timezone="UTC" notify={vi.fn()} /></MemoryRouter>)
    expect(await screen.findByRole('heading',{name:'目标频道'})).toBeVisible()
    expect(screen.queryByRole('heading',{name:'不可发布频道'})).not.toBeInTheDocument()
    const statusFilter = screen.getByRole('group',{name:'按频道状态筛选'})
    expect(within(statusFilter).getByRole('button',{name:'可发布'})).toHaveAttribute('aria-pressed','true')
    fireEvent.click(within(statusFilter).getByRole('button',{name:'待处理'}))
    expect(within(statusFilter).getByRole('button',{name:'待处理'})).toHaveAttribute('aria-pressed','true')
    expect(screen.getByRole('heading',{name:'权限丢失频道'})).toBeVisible();expect(screen.getByRole('heading',{name:'不可发布频道'})).toBeVisible();expect(screen.queryByRole('heading',{name:'停用频道'})).not.toBeInTheDocument()
    fireEvent.click(within(statusFilter).getByRole('button',{name:'已停用'}))
    expect(within(statusFilter).getByRole('button',{name:'已停用'})).toHaveAttribute('aria-pressed','true')
    expect(screen.getByRole('heading',{name:'停用频道'})).toBeVisible();expect(screen.queryByRole('heading',{name:'权限丢失频道'})).not.toBeInTheDocument()
  })

  it('loads historical facts without fabricating last-sent time',async()=>{
    setup();mount();expect(await screen.findByText('2 条启用 / 共 3 条')).toBeVisible();expect(screen.getByText('暂无可确认的发送时间')).toBeVisible();expect(screen.getByText(/旧投递记录可能没有成功发送时间/)).toBeVisible()
  })
  it('saves timezone, template override and explicit empty notification recipients',async()=>{
    const fetch=setup();mount();fireEvent.change(await screen.findByLabelText('频道时区'),{target:{value:'Asia/Shanghai'}});fireEvent.change(screen.getByLabelText('频道消息模板'),{target:{value:'text_first'}});fireEvent.change(screen.getByLabelText('频道告警接收人'),{target:{value:'none'}});fireEvent.click(screen.getByRole('button',{name:'保存频道设置'}));expect(await screen.findByText('频道设置已保存。')).toBeVisible();expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/channels/c1',expect.objectContaining({method:'PATCH',body:JSON.stringify({timezone:'Asia/Shanghai',template_layout:'text_first',alert_recipient_user_ids:[]})}));expect(screen.getByRole('button',{name:'保存频道设置'})).toBeDisabled()
  })
  it('sends null for inheritance and all eligible recipients, selects only current options',async()=>{
    const fetch=setup();mount();fireEvent.change(await screen.findByLabelText('频道告警接收人'),{target:{value:'selected'}});expect(screen.getByRole('checkbox',{name:'频道管理员 · @synthetic'})).toBeChecked();fireEvent.click(screen.getByRole('button',{name:'保存频道设置'}));await screen.findByText('频道设置已保存。');expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/channels/c1',expect.objectContaining({body:JSON.stringify({timezone:'UTC',template_layout:null,alert_recipient_user_ids:['u1']})}));fireEvent.change(screen.getByLabelText('频道告警接收人'),{target:{value:'all'}});fireEvent.click(screen.getByRole('button',{name:'保存频道设置'}));await waitFor(()=>expect(fetch).toHaveBeenLastCalledWith('/api/v1/workspaces/w1/channels/c1',expect.objectContaining({body:JSON.stringify({timezone:'UTC',template_layout:null,alert_recipient_user_ids:null})})))
  })
  it('keeps draft after rejected save and permits correction',async()=>{
    setup(async()=>response({detail:'时区无效'},422));mount();fireEvent.change(await screen.findByLabelText('频道时区'),{target:{value:'wrong'}});fireEvent.click(screen.getByRole('button',{name:'保存频道设置'}));expect(await screen.findByRole('alert')).toHaveTextContent('时区无效');expect(screen.getByLabelText('频道时区')).toHaveValue('wrong');expect(screen.getByRole('button',{name:'保存频道设置'})).toBeEnabled()
  })
  it('requires read after uncertain save and confirms discarding draft before reload',async()=>{
    setup(async()=>{throw new TypeError('network')});vi.stubGlobal('confirm',vi.fn(()=>true));mount();fireEvent.change(await screen.findByLabelText('频道时区'),{target:{value:'Asia/Shanghai'}});fireEvent.click(screen.getByRole('button',{name:'保存频道设置'}));expect(await screen.findByRole('alert')).toHaveTextContent('保存结果未确定');expect(screen.getByRole('button',{name:'保存频道设置'})).toBeDisabled();fireEvent.click(screen.getByRole('button',{name:'刷新频道详情'}));await waitFor(()=>expect(screen.getByLabelText('频道时区')).toHaveValue('UTC'));expect(window.confirm).toHaveBeenCalled()
  })
  it('uses server verified permission in addition to workspace role',async()=>{
    setup(undefined,undefined,false);mount();expect(await screen.findByLabelText('频道时区')).toBeDisabled();expect(screen.queryByRole('button',{name:'解除频道连接'})).not.toBeInTheDocument();expect(screen.queryByRole('button',{name:'发送测试消息'})).not.toBeInTheDocument()
  })
  it('requires second confirmation and reports soft-disconnect counts with reconnect guidance',async()=>{
    const fetch=setup();mount();fireEvent.click(await screen.findByRole('button',{name:'解除频道连接'}));expect(screen.getByRole('button',{name:'确认解除连接'})).toBeDisabled();expect(screen.getByText(/已开始处理的任务仍可能发送完成/)).toBeVisible();fireEvent.click(screen.getByRole('checkbox'));fireEvent.click(screen.getByRole('button',{name:'确认解除连接'}));expect(await screen.findByText('已解除连接，暂停 2 条规则，跳过 4 条待发送任务。')).toBeVisible();expect(screen.queryByRole('dialog')).not.toBeInTheDocument();expect(fetch).toHaveBeenCalledWith('/api/v1/workspaces/w1/channels/c1/disconnect',expect.objectContaining({method:'POST',body:JSON.stringify({confirmed:true})}));expect(await screen.findByText(/重新连接后规则仍保持暂停/)).toBeVisible()
  })
  it('does not retry unknown disconnect until detail refreshed',async()=>{
    setup(undefined,async()=>{throw new TypeError('network')});mount();fireEvent.click(await screen.findByRole('button',{name:'解除频道连接'}));fireEvent.click(screen.getByRole('checkbox'));fireEvent.click(screen.getByRole('button',{name:'确认解除连接'}));expect(await screen.findByRole('alert')).toHaveTextContent('解除结果尚未确认');expect(screen.getByRole('button',{name:'确认解除连接'})).toBeDisabled();fireEvent.click(screen.getByRole('button',{name:'取消'}));expect(screen.getByRole('button',{name:'解除频道连接'})).toBeDisabled()
  })
  it('defaults to this channel, allows another authorized target and never sends automatically',async()=>{
    const fetch=setup();mount()
    const trigger=await screen.findByRole('button',{name:'发送测试消息'})
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('目标频道')).not.toBeInTheDocument()
    fireEvent.click(trigger)
    const dialog=await screen.findByRole('dialog',{name:'发送测试消息'})
    const select=await within(dialog).findByLabelText('目标频道')
    expect(select).toBeEnabled()
    expect(select).toHaveValue('c1')
    fireEvent.change(select,{target:{value:'c2'}})
    expect(select).toHaveValue('c2')
    expect(within(dialog).getByText(/已改为「其他频道」/)).toBeVisible()
    expect(fetch.mock.calls.some(([,init])=>init?.method==='POST')).toBe(false)
  })
})

it('频道列表展示批量聚合规则数与真实发送时间，不逐行请求详情', async () => {
  const fetch = vi.fn(async () => response([{...channel,subscription_count:4,last_sent_at:'2026-10-16T10:00:00Z'}]))
  vi.stubGlobal('fetch',fetch)
  render(<MemoryRouter initialEntries={['/channels']}><ChannelsPage workspaceId="w1" role="owner" timezone="UTC" notify={vi.fn()} /></MemoryRouter>)
  expect(await screen.findByText('4 条')).toBeVisible()
  expect(screen.getByText(/最近投递/)).toHaveTextContent('10:00')
  expect(fetch.mock.calls).toHaveLength(1)
  expect(screen.getByRole('link', { name: '返回设置' })).toHaveAttribute('href', '/settings')
})
