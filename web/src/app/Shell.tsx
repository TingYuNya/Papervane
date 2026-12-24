import { useEffect, type ReactNode } from 'react'
import { ConnectScreen } from '../screens/Connect'
import { ChannelScreen } from '../screens/Channel'
import { HomeScreen } from '../screens/Home'
import { MeScreen } from '../screens/Me'
import { RecordScreen } from '../screens/Record'
import { RecordsScreen } from '../screens/Records'
import { RuleScreen } from '../screens/Rule'
import { NewRuleScreen } from '../screens/NewRule'
import { SourceScreen } from '../screens/Source'
import { WorkspaceScreen } from '../screens/Workspace'
import { useOverview } from './queries'
import { isTask, tabOf, type Entry } from './stack'
import { StackView, useStack } from './StackView'
import { TabBar } from './TabBar'
import { useWide } from '../ui/media'

function screenOf({ pathname }: Entry): ReactNode {
  const [, section, id] = pathname.split('/')
  if (section === 'rules') return id === 'new' ? <NewRuleScreen /> : <RuleScreen id={id!} />
  if (section === 'deliveries') return id ? <RecordScreen id={id} /> : <RecordsScreen />
  if (section === 'sources') return id ? <SourceScreen id={id} /> : <ConnectScreen show="sources" />
  if (section === 'channels') return id ? <ChannelScreen id={id} /> : <ConnectScreen show="channels" />
  if (section === 'settings') return id ? <WorkspaceScreen /> : <MeScreen />
  return <HomeScreen />
}

export function Shell() {
  const value = useStack()
  const wide = useWide()
  const overview = useOverview()
  useKeyboard()
  return (
    <div className="shell">
      <StackView value={value} render={screenOf} />
      <TabBar tab={tabOf(value.top.pathname)} root={value.root} hidden={!wide && isTask(value.top.pathname)} attention={overview.data?.delivery_counts.uncertain ?? 0} back={value.back} />
    </div>
  )
}

/** iPhone 键盘会盖住页面底部，把盖住的高度告诉样式。 */
function useKeyboard() {
  useEffect(() => {
    const view = window.visualViewport
    if (!view) return
    const update = () => {
      const covered = Math.max(0, window.innerHeight - view.height - view.offsetTop)
      document.documentElement.style.setProperty('--kb', `${covered > 80 ? Math.round(covered) : 0}px`)
    }
    view.addEventListener('resize', update)
    view.addEventListener('scroll', update)
    return () => {
      view.removeEventListener('resize', update)
      view.removeEventListener('scroll', update)
    }
  }, [])
}
