import { useState } from 'react'
import { useApp } from '../app/context'
import { useLive } from '../app/data'
import { useTask } from '../app/useTask'
import type { Layout } from '../lib/api'
import { zoneName, zoneOptions } from '../lib/format'
import { useDraft } from '../lib/unsavedChanges'
import { Button } from '../ui/Button'
import { Field, Option } from '../ui/controls'
import { Group, Row } from '../ui/List'
import { Screen } from '../ui/Screen'
import { Load, Problem } from '../ui/states'
import { useToast } from '../ui/toast'
import { Pick } from './Channel'

export function WorkspaceScreen() {
  const { api, workspace, canManage, reloadSession } = useApp()
  const owner = workspace.role === 'owner'
  const layout = useLive(`${workspace.id}/template`, api.template)
  const task = useTask()
  const toast = useToast()
  const [name, setName] = useState(workspace.name)
  const [zones, setZones] = useState(false)
  const dirty = name.trim() !== workspace.name
  const release = useDraft(dirty)
  const save = (value: { name?: string; timezone?: string }) =>
    void task.run('save', () => api.saveSettings(value), {
      done: () => {
        if (value.name) release()
        setZones(false)
        toast('已保存')
        void reloadSession()
      },
    })
  const pick = (next: Layout) =>
    void task.run('layout', () => api.saveTemplate(next), {
      done: (saved) => {
        layout.update(() => saved)
        toast('已保存')
      },
    })
  return (
    <Screen
      title="空间设置"
      small
      foot={
        dirty && (
          <Button busy={task.busy === 'save'} disabled={!name.trim()} onClick={() => save({ name: name.trim() })}>
            保存
          </Button>
        )
      }
    >
      <Field label="名称" value={name} onChange={setName} maxLength={120} disabled={!owner} />
      <Group label="时间">
        <Row icon="globe" tone="mint" title="时区" value={zoneName(workspace.timezone)} onClick={owner ? () => setZones(true) : undefined} />
      </Group>
      <div className="block">
        <h2 className="block-title">默认排版</h2>
        <Load live={layout} rows={2}>
          {(current) => (
            <div className="options" role="radiogroup" aria-label="默认排版">
              <Option type="radio" name="layout" title="图文一起" note="文字太长时自动分开" checked={current.layout === 'auto'} disabled={!canManage || task.busy !== ''} onChange={() => pick('auto')} />
              <Option type="radio" name="layout" title="先文后图" note="文字单独一条" checked={current.layout === 'text_first'} disabled={!canManage || task.busy !== ''} onChange={() => pick('text_first')} />
            </div>
          )}
        </Load>
      </div>
      <Problem text={zones ? '' : task.error} />
      <Pick open={zones} title="时区" task={task} onClose={() => setZones(false)} value={workspace.timezone} options={zoneOptions(workspace.timezone).map((value) => ({ value, title: zoneName(value) }))} onPick={(timezone) => save({ timezone })} />
    </Screen>
  )
}
