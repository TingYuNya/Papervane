import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RulesPage } from '../pages/RulesPage'
const channels = ['一','二','三'].map((name,index)=>({id:`c${index+1}`,title:`频道${name}`,status:'active',bot_can_post:true}))
const source = {id:'s1',username:'sample',display_name:'样本来源',source_status:'active',workspace_status:'enabled'}
const baseRule = {id:'r1',channel_id:'c1',channel_title:'频道一',x_source_id:'s1',x_source_username:'sample',include_originals:true,include_quotes:true,include_replies:false,include_reposts:false,include_images:true,require_image:false,status:'paused',created_at:'2026-10-16T00:00:00Z',updated_at:'2026-10-16T00:00:00Z'}
function response(value:unknown,status=200){return new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}})}
function setup({initial=[] as typeof baseRule[],create,createSource,sourceRows=[source],channelRows=channels}:{initial?:typeof baseRule[];create?:(body:Record<string,unknown>,rows:typeof baseRule[])=>Response|Promise<Response>;createSource?:(body:Record<string,unknown>)=>Response|Promise<Response>;sourceRows?:typeof source[];channelRows?:typeof channels}={}) {
  const rows=[...initial]
  const fetch=vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
    const path=String(input), body=init?.body ? JSON.parse(String(init.body)):{}
    if(path.endsWith('/channels'))return response(channelRows)
    if(path.endsWith('/x-sources')){
      if(init?.method==='POST'&&createSource)return createSource(body)
      return response(sourceRows)
    }
    if(path.endsWith('/subscriptions')){
      if(init?.method==='POST'){if(create)return create(body,rows);const rule={...baseRule,...body,status:'active',id:`r-${body.channel_id}`,channel_title:channels.find(c=>c.id===body.channel_id)?.title??''};rows.push(rule);return response(rule,201)}
      return response(rows)
    }
    if(init?.method==='PATCH')return response({...baseRule,...body})
    throw new Error(path)
  });vi.stubGlobal('fetch',fetch);return fetch
}
function mount(path='/rules'){render(<MemoryRouter initialEntries={[path]}><RulesPage workspaceId="w1" role="owner" notify={vi.fn()}/></MemoryRouter>)}
async function compose(){fireEvent.click(await screen.findByRole('button',{name:'新建规则'}));await screen.findByRole('option',{name:'@sample · 已验证'});fireEvent.change(screen.getByRole('combobox',{name:'X 账号'}),{target:{value:'s1'}});fireEvent.change(screen.getByRole('combobox',{name:'目标频道'}),{target:{value:'c1'}})}
function posts(fetch:ReturnType<typeof setup>){return fetch.mock.calls.filter(([path,init])=>String(path).endsWith('/subscriptions')&&init?.method==='POST')}
afterEach(()=>{vi.unstubAllGlobals();vi.restoreAllMocks()})
describe('rule management',()=>{
  it('keeps original-only separate from quote and persists video independently of photos', async () => {
    const fetch = setup()
    mount()
    await compose()
    fireEvent.click(screen.getByRole('button', { name: '仅原帖' }))
    fireEvent.click(screen.getByText('更多筛选').closest('summary')!)
    fireEvent.click(screen.getByRole('checkbox', { name: '仅转发含视频的帖子' }))
    fireEvent.click(screen.getByRole('button', { name: '创建并运行' }))
    await waitFor(() => expect(posts(fetch)).toHaveLength(1))
    expect(JSON.parse(String(posts(fetch)[0]![1]?.body))).toMatchObject({
      include_originals: true, include_quotes: false, include_replies: false,
      include_reposts: false, require_image: false, require_video: true, include_images: true,
    })
  })
  it('creates separate running rules and keeps image input independent of output media',async()=>{
    const fetch=setup();mount();await compose();fireEvent.click(screen.getByRole('checkbox',{name:'频道二'}));fireEvent.click(screen.getByRole('checkbox',{name:'仅转发含图片的帖子'}));fireEvent.click(screen.getByRole('checkbox',{name:'包含图片/视频'}));fireEvent.click(screen.getByRole('button',{name:'创建并运行'}));await screen.findByRole('button',{name:'完成'});expect(posts(fetch)).toHaveLength(2);for(const [,init]of posts(fetch))expect(JSON.parse(String(init?.body))).toMatchObject({require_image:true,include_images:false});expect(screen.getByRole('button',{name:'明确重试未创建目标'})).toBeDisabled();fireEvent.click(screen.getByRole('button',{name:'完成'}));expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
  it('keeps successful targets and retries only definite failed targets',async()=>{
    let rejected=false
    const fetch=setup({create:(body,rows)=>{if(body.channel_id==='c2'&&!rejected){rejected=true;return response({detail:'目标权限已变更'},403)}const row={...baseRule,...body,status:'active',id:`r-${body.channel_id}`};rows.push(row);return response(row,201)}});mount();await compose();fireEvent.click(screen.getByRole('checkbox',{name:'频道二'}));fireEvent.click(screen.getByRole('button',{name:'创建并运行'}));await screen.findByText(/目标权限已变更/);expect(posts(fetch)).toHaveLength(2);fireEvent.click(screen.getByRole('button',{name:'明确重试未创建目标'}));await screen.findByRole('button',{name:'完成'});expect(posts(fetch).map(([,init])=>JSON.parse(String(init?.body)).channel_id)).toEqual(['c1','c2','c2'])
  })
  it('stops after unknown result, locks draft and reconciles before retrying only absent targets',async()=>{
    let unknown=true
    const fetch=setup({create:(body,rows)=>{rows.push({...baseRule,...body,status:'active',id:`r-${body.channel_id}`});if(unknown){unknown=false;throw new TypeError('connection lost')}return response(rows.at(-1),201)}});mount();await compose();fireEvent.click(screen.getByRole('checkbox',{name:'频道二'}));fireEvent.click(screen.getByRole('checkbox',{name:'频道三'}));fireEvent.click(screen.getByRole('button',{name:'创建并运行'}));await screen.findByText(/请求结果尚未确定/);expect(posts(fetch)).toHaveLength(1);expect(screen.getByRole('combobox',{name:'X 账号'})).toBeDisabled();expect(screen.getByRole('button',{name:'明确重试未创建目标'})).toBeDisabled();fireEvent.click(screen.getByRole('button',{name:'读取规则核对结果'}));await waitFor(()=>expect(screen.getByRole('button',{name:'明确重试未创建目标'})).toBeEnabled());fireEvent.click(screen.getByRole('button',{name:'明确重试未创建目标'}));await screen.findByRole('button',{name:'完成'});expect(posts(fetch).map(([,init])=>JSON.parse(String(init?.body)).channel_id)).toEqual(['c1','c2','c3'])
  })
  it('skips an existing source-target rule without overwriting it',async()=>{
    const fetch=setup({initial:[baseRule]});mount();await compose();fireEvent.click(screen.getByRole('checkbox',{name:'频道二'}));fireEvent.click(screen.getByRole('button',{name:'创建并运行'}));await screen.findByRole('button',{name:'完成'});expect(posts(fetch)).toHaveLength(1);expect(JSON.parse(String(posts(fetch)[0]?.[1]?.body)).channel_id).toBe('c2');expect(screen.getByText(/已存在同来源规则/)).toBeVisible()
  })
  it('combines status, source and channel URL filters',async()=>{
    setup({initial:[baseRule,{...baseRule,id:'r2',channel_id:'c2',channel_title:'频道二',status:'active'},{...baseRule,id:'r3',x_source_id:'s2',x_source_username:'other'}]});mount('/rules?status=paused&channel=c1&source=s1');await screen.findByRole('button',{name:'编辑 @sample 到 频道一'});expect(screen.queryByRole('button',{name:'编辑 @sample 到 频道二'})).not.toBeInTheDocument();expect(screen.queryByRole('button',{name:'编辑 @other 到 频道一'})).not.toBeInTheDocument()
  })
})

it('keeps a resource readiness failure visible and preserves the selected creation draft', async () => {
  const fetch = setup({create:()=>response({detail:'频道没有发布权限'},409)})
  mount(); await compose(); fireEvent.click(screen.getByRole('button',{name:'创建并运行'}))
  await screen.findByText(/频道没有发布权限/)
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  expect(screen.getByRole('combobox',{name:'X 账号'})).toHaveValue('s1')
  expect(screen.getByRole('combobox',{name:'目标频道'})).toHaveValue('c1')
  expect(screen.getByRole('button',{name:'明确重试未创建目标'})).toBeEnabled()
  expect(posts(fetch)).toHaveLength(1)
})
it('does not falsely report running when creation returns a paused rule', async () => {
  setup({create:body=>response({...baseRule,...body},201)})
  const notify = vi.fn()
  render(<MemoryRouter><RulesPage workspaceId="w1" role="owner" notify={notify}/></MemoryRouter>)
  await compose(); fireEvent.click(screen.getByRole('button',{name:'创建并运行'}))
  await screen.findByText(/请求结果尚未确定/)
  expect(notify).not.toHaveBeenCalled()
  expect(screen.getByRole('button',{name:'明确重试未创建目标'})).toBeDisabled()
})


it('keeps unavailable resources visible with precise reasons and native disabled controls', async () => {
  const user = userEvent.setup()
  setup({sourceRows:[source,
    {...source,id:'s2',username:'pending',source_status:'pending_verification'},
    {...source,id:'s3',username:'invalid',source_status:'invalid'},
    {...source,id:'s4',username:'disabled',source_status:'disabled'},
    {...source,id:'s5',username:'paused',workspace_status:'disabled'}],
    channelRows:[channels[0]!,
      {...channels[1]!,status:'active',bot_can_post:false},
      {...channels[2]!,status:'pending_verification'},
      {...channels[0]!,id:'c4',title:'频道四',status:'disabled'},
      {...channels[0]!,id:'c5',title:'频道五',status:'permission_lost'}]})
  mount(); await compose()
  for (const name of ['@pending · 账号尚未验证','@invalid · 账号无效，需重新添加验证','@disabled · 平台已停用','@paused · 工作空间已停用',
    '频道二 · 缺少发布权限','频道三 · 频道尚未绑定验证','频道四 · 频道已停用','频道五 · 缺少发布权限']) {
    expect(screen.getByRole('option',{name})).toBeDisabled()
  }
  for (const name of ['频道二 · 缺少发布权限','频道三 · 频道尚未绑定验证','频道四 · 频道已停用','频道五 · 缺少发布权限']) {
    expect(screen.getByRole('checkbox',{name})).toBeDisabled()
  }
  const account = screen.getByRole('combobox',{name:'X 账号'})
  await user.selectOptions(account,'s2')
  expect(account).toHaveValue('s1')
  const channel = screen.getByRole('combobox',{name:'目标频道'})
  channel.focus()
  await user.tab()
  expect(screen.getByRole('link',{name:'绑定新频道'})).toHaveFocus()
  await user.tab()
  const presets = screen.getByRole('group',{name:'转发内容预设'})
  expect(within(presets).getByRole('button',{name:'全部帖子'})).toHaveFocus()
  await user.tab()
  const originalsPreset = within(presets).getByRole('button',{name:'原帖与引用'})
  expect(originalsPreset).toHaveFocus()
  expect(originalsPreset).toHaveAttribute('aria-pressed','true')
  await user.tab()
  expect(within(presets).getByRole('button',{name:'仅原帖'})).toHaveFocus()
  await user.tab()
  const mediaPreset = within(presets).getByRole('button',{name:'含照片'})
  expect(mediaPreset).toHaveFocus()
  const moreSummary = screen.getByText('更多筛选').closest('summary')!
  expect(moreSummary.closest('details')).not.toHaveAttribute('open')
  await user.tab()
  expect(moreSummary).toHaveFocus()
  // jsdom does not synthesize a native summary click on Enter.
  await user.click(moreSummary)
  expect(moreSummary.closest('details')).toHaveAttribute('open')
  moreSummary.focus()
  await user.tab()
  expect(screen.getByRole('checkbox',{name:'原帖'})).toHaveFocus()
})

it('blocks empty or unavailable source and target submissions even when submitted directly', async () => {
  const fetch = setup({sourceRows:[source,{...source,id:'s2',source_status:'invalid'}],
    channelRows:[channels[0]!,{...channels[1]!,bot_can_post:false}]})
  mount(); fireEvent.click(await screen.findByRole('button',{name:'新建规则'}))
  await screen.findByRole('option',{name:'@sample · 已验证'})
  const form = screen.getByRole('button',{name:'创建并运行'}).closest('form')!
  fireEvent.submit(form)
  expect(posts(fetch)).toHaveLength(0)
  fireEvent.change(screen.getByRole('combobox',{name:'X 账号'}),{target:{value:'s2'}})
  fireEvent.change(screen.getByRole('combobox',{name:'目标频道'}),{target:{value:'c1'}})
  expect(screen.getByRole('button',{name:'创建并运行'})).toBeDisabled()
  fireEvent.submit(form)
  fireEvent.change(screen.getByRole('combobox',{name:'X 账号'}),{target:{value:'s1'}})
  fireEvent.change(screen.getByRole('combobox',{name:'目标频道'}),{target:{value:'c2'}})
  fireEvent.submit(form)
  expect(posts(fetch)).toHaveLength(0)
  expect(screen.getByRole('alert')).toHaveTextContent('请选择已验证且启用的 X 账号')
})

it('offers both repair paths when existing resources cannot run', async () => {
  setup({sourceRows:[{...source,workspace_status:'disabled'}],channelRows:[{...channels[0]!,bot_can_post:false}]})
  mount(); fireEvent.click(await screen.findByRole('button',{name:'新建规则'}))
  expect(await screen.findByRole('link',{name:'处理 X 账号状态'})).toHaveAttribute('href','/sources')
  expect(screen.getByRole('link',{name:'处理频道权限'})).toHaveAttribute('href','/channels')
  expect(screen.getByRole('combobox',{name:'X 账号'}).closest('label')?.nextElementSibling).toContainElement(screen.getByRole('link',{name:'处理 X 账号状态'}))
  expect(screen.getByRole('combobox',{name:'目标频道'}).closest('label')?.nextElementSibling).toContainElement(screen.getByRole('link',{name:'处理频道权限'}))
  expect(screen.getByRole('button',{name:'创建并运行'})).toBeDisabled()
})

it('still edits existing rule options when its source and channel are unavailable', async () => {
  const fetch=setup({initial:[baseRule],sourceRows:[{...source,source_status:'invalid'}],channelRows:[{...channels[0]!,bot_can_post:false}]})
  mount(); fireEvent.click(await screen.findByRole('button',{name:'编辑 @sample 到 频道一'}))
  fireEvent.click(screen.getByRole('checkbox',{name:'回复'}))
  const save=screen.getByRole('button',{name:'保存转发内容'})
  expect(save).toBeEnabled()
  fireEvent.click(save)
  await waitFor(()=>expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(fetch.mock.calls.filter(([,init])=>init?.method==='PATCH')).toHaveLength(1)
  expect(posts(fetch)).toHaveLength(0)
})

it('renders rules header status and updates truthful natural-language summary via visual pickers and presets', async () => {
  setup({initial:[{...baseRule,status:'active'}]})
  mount('/rules')
  expect(await screen.findByRole('heading', { level: 1, name: '转发' })).toBeVisible()
  expect(screen.queryByRole('navigation', { name: '转发配置切换' })).not.toBeInTheDocument()
  const statusRegion = screen.getByRole('region', { name: '运行状态' })
  const activeMetricPill = statusRegion.querySelector('.rules-metric-pill')
  expect(activeMetricPill).toBeVisible()
  expect(activeMetricPill).toHaveTextContent(/^运行中\s*1$/)
  expect(within(statusRegion).getByRole('link', { name: '投递记录' })).toHaveAttribute('href', '/deliveries')

  fireEvent.click(screen.getByRole('button', { name: '新建规则' }))
  await screen.findByRole('option', { name: '@sample · 已验证' })
  const drawer = screen.getByRole('dialog', { name: '新建转发规则' })
  expect(drawer).not.toHaveAttribute('data-keyboard-focus')
  expect(screen.getByRole('combobox', { name: 'X 账号' })).toHaveFocus()
  fireEvent.keyDown(drawer, { key: 'Tab' })
  expect(drawer).toHaveAttribute('data-keyboard-focus', 'true')
  fireEvent.pointerDown(drawer)
  expect(drawer).not.toHaveAttribute('data-keyboard-focus')
  const sourceBtn = document.querySelector<HTMLButtonElement>('[data-source-option="s1"]')
  const channelBtn = document.querySelector<HTMLButtonElement>('[data-channel-option="c1"]')
  expect(sourceBtn).not.toBeNull()
  expect(channelBtn).not.toBeNull()
  fireEvent.click(sourceBtn!)
  fireEvent.click(channelBtn!)
  expect(screen.getByRole('combobox', { name: 'X 账号' })).toHaveValue('s1')
  expect(screen.getByRole('combobox', { name: '目标频道' })).toHaveValue('c1')
  const summary = document.querySelector('.rule-summary')
  expect(summary).toHaveTextContent('样本来源 的原帖和引用帖，连同图片和视频，会出现在「频道一」。')
  expect(summary).not.toHaveTextContent('1 分钟内')
  const presets = within(drawer).getByRole('group', { name: '转发内容预设' })
  fireEvent.click(within(presets).getByRole('button', { name: '含照片' }))
  expect(within(presets).getByRole('button', { name: '含照片' })).toHaveAttribute('aria-pressed', 'true')
  expect(summary).toHaveTextContent('样本来源 的原帖和引用帖（需照片），连同图片和视频，会出现在「频道一」。')
})

it('adds and auto-selects a new @handle source inline inside the rule sheet without leaving creation', async () => {
  const user = userEvent.setup()
  const notify = vi.fn()
  const createdSource = {
    id: 's-openai',
    username: 'openai',
    display_name: 'OpenAI',
    source_status: 'active',
    workspace_status: 'enabled',
  }
  let attempts = 0
  const fetch = setup({
    createSource: (body) => {
      attempts += 1
      if (attempts === 1) return response({ detail: 'X 账号不存在' }, 422)
      expect(body).toEqual({ username: '@openai' })
      return response(createdSource, 201)
    },
  })
  render(<MemoryRouter><RulesPage workspaceId="w1" role="owner" notify={notify} /></MemoryRouter>)

  await user.click(await screen.findByRole('button', { name: '新建规则' }))
  await screen.findByRole('option', { name: '@sample · 已验证' })
  const drawer = screen.getByRole('dialog', { name: '新建转发规则' })

  await user.click(within(drawer).getByRole('button', { name: '添加 @用户名' }))
  const handleInput = within(drawer).getByRole('textbox', { name: '添加 X 账号用户名' })
  const addButton = within(drawer).getByRole('button', { name: '添加' })
  expect(addButton).toBeDisabled()

  await user.type(handleInput, '@missing')
  await user.click(addButton)
  expect(await within(drawer).findByRole('alert')).toHaveTextContent('X 账号不存在')
  expect(handleInput).toHaveValue('@missing')
  expect(posts(fetch)).toHaveLength(0)

  await user.clear(handleInput)
  await user.type(handleInput, '@openai{Enter}')
  await waitFor(() => expect(within(drawer).getByRole('combobox', { name: 'X 账号' })).toHaveValue('s-openai'))
  expect(within(drawer).queryByRole('textbox', { name: '添加 X 账号用户名' })).not.toBeInTheDocument()
  expect(within(drawer).getByRole('button', { name: '添加 @用户名' })).toBeVisible()
  expect(notify).toHaveBeenCalledWith('已添加并选中 @openai。')

  fireEvent.change(within(drawer).getByRole('combobox', { name: '目标频道' }), { target: { value: 'c1' } })
  await user.click(within(drawer).getByRole('button', { name: '创建并运行' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(posts(fetch)).toHaveLength(1)
  expect(JSON.parse(String(posts(fetch)[0]?.[1]?.body))).toMatchObject({
    x_source_id: 's-openai',
    channel_id: 'c1',
  })
})

it('expands inline @handle input automatically when workspace has no sources yet', async () => {
  const user = userEvent.setup()
  setup({
    sourceRows: [],
    createSource: () =>
      response(
        { id: 's-fresh', username: 'fresh', display_name: 'Fresh', source_status: 'active', workspace_status: 'enabled' },
        201,
      ),
  })
  mount()

  await user.click(await screen.findByRole('button', { name: '新建规则' }))
  const drawer = screen.getByRole('dialog', { name: '新建转发规则' })
  const handleInput = await within(drawer).findByRole('textbox', { name: '添加 X 账号用户名' })
  expect(handleInput).toHaveFocus()
  expect(within(drawer).queryByRole('button', { name: '收起添加账号' })).not.toBeInTheDocument()

  await user.type(handleInput, '@fresh')
  await user.click(within(drawer).getByRole('button', { name: '添加' }))
  await waitFor(() => expect(within(drawer).getByRole('combobox', { name: 'X 账号' })).toHaveValue('s-fresh'))
})
