import { createContext, use } from 'react'
import type { Session, Workspace, WorkspaceApi } from '../lib/api'
import type { Entry } from './stack'

export interface AppValue {
  session: Session
  workspace: Workspace
  api: WorkspaceApi
  botUrl: string
  /** 所有者与管理员：可新建、修改、恢复。 */
  canManage: boolean
  /** 操作员也可暂停转发、重试明确失败的消息。 */
  canOperate: boolean
  reloadSession: () => Promise<void>
  openWorkspace: (id: string) => void
  signOut: () => Promise<void>
}

export const AppContext = createContext<AppValue | null>(null)

export function useApp() {
  const value = use(AppContext)
  if (!value) throw new Error('页面需要在登录后的外壳内使用')
  return value
}

export interface ScreenValue {
  entry: Entry
  root: boolean
  active: boolean
  back: () => void
  leave: () => void
}

export const ScreenContext = createContext<ScreenValue | null>(null)

export function useScreen() {
  const value = use(ScreenContext)
  if (!value) throw new Error('页面需要放在屏幕栈内')
  return value
}
