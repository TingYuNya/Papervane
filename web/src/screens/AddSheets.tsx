import { useEffect, useState } from 'react'
import { useApp } from '../app/context'
import { useChannels, useSources } from '../app/queries'
import { useTask } from '../app/useTask'
import type { Channel, Source } from '../lib/api'
import { Button, Dots, OutLink } from '../ui/Button'
import { Field } from '../ui/controls'
import { Sheet } from '../ui/Sheet'
import { Problem } from '../ui/states'
import { useToast } from '../ui/toast'

export function AddSourceSheet({ open, onClose, onAdded }: { open: boolean; onClose: () => void; onAdded?: (source: Source) => void }) {
  const { api } = useApp()
  const live = useSources()
  const task = useTask()
  const toast = useToast()
  const [name, setName] = useState('')
  const submit = () => {
    if (!name.trim()) return
    void task.run('add', () => api.addSource(name.trim()), {
      done: (source) => {
        live.update((list) => [...list.filter((item) => item.id !== source.id), source])
        toast(`已添加 ${source.display_name}`)
        setName('')
        onClose()
        onAdded?.(source)
      },
    })
  }
  return (
    <Sheet
      open={open}
      onClose={() => {
        task.reset()
        onClose()
      }}
      title="添加 X 账号"
      locked={task.busy !== ''}
      footer={
        <Button type="submit" form="add-source" busy={task.busy !== ''} disabled={!name.trim()}>
          添加
        </Button>
      }
    >
      <form
        id="add-source"
        onSubmit={(event) => {
          event.preventDefault()
          submit()
        }}
      >
        <Field
          label="用户名或主页链接"
          value={name}
          onChange={(value) => {
            setName(value)
            if (task.error) task.reset()
          }}
          placeholder="@username"
          autoFocus
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          enterKeyHint="done"
          error={task.error}
          note="只能是公开账号"
        />
      </form>
    </Sheet>
  )
}

/** 绑定要在 Telegram 里选频道。面板开着时每 3 秒看一次，绑好后自动继续。 */
export function AddChannelSheet({ open, onClose, onAdded }: { open: boolean; onClose: () => void; onAdded?: (channel: Channel) => void }) {
  const { botUrl } = useApp()
  return (
    <Sheet
      open={open}
      onClose={onClose}
      title="连接频道"
      footer={
        botUrl ? (
          <OutLink href={botUrl} kind="primary" icon="telegram">
            打开机器人
          </OutLink>
        ) : undefined
      }
    >
      <ol className="how">
        <li>在机器人里点「绑定频道」</li>
        <li>选中你的频道，并允许机器人发帖</li>
        <li>回到这里，会自动出现</li>
      </ol>
      {open && <Watch onFound={onAdded} onClose={onClose} />}
      {!botUrl && <Problem text="暂时读不到机器人地址，请直接在 Telegram 里打开机器人。" />}
    </Sheet>
  )
}

function Watch({ onFound, onClose }: { onFound?: (channel: Channel) => void; onClose: () => void }) {
  const live = useChannels(3000)
  const toast = useToast()
  const [before, setBefore] = useState<Map<string, string> | null>(null)
  if (!before && live.data && !live.loading) setBefore(new Map(live.data.map((item) => [item.id, item.status])))
  // 新频道，或失去权限后重新绑好的频道。
  const found = before && live.data?.find((item) => item.status === 'active' && before.get(item.id) !== 'active')
  useEffect(() => {
    if (!found) return
    toast(`已连接 ${found.title}`)
    onClose()
    onFound?.(found)
  }, [found, onClose, onFound, toast])
  return (
    <p className="waiting" role="status">
      <Dots />
      等待绑定
    </p>
  )
}
