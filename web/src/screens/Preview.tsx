import { useState } from 'react'
import { useApp } from '../app/context'
import { useLive } from '../app/data'
import { textOf, useTask } from '../app/useTask'
import type { NewRule, Preview } from '../lib/api'
import { Button } from '../ui/Button'
import { Sheet } from '../ui/Sheet'
import { Empty, Notice, Problem, Skeleton } from '../ui/states'
import { Thumbs } from './shared'

const reasons = {
  matched: '',
  post_type_filtered: '类型不在转发范围内',
  image_required: '没有图片',
  video_required: '没有视频',
  keyword_excluded: '原文含有要排除的关键词',
  keyword_required: '原文不含指定关键词',
}

/** 拿这个账号最近的一条帖子试看效果。没有可用的帖子时不显示。 */
export function PreviewButton({ rule }: { rule: NewRule }) {
  const { api, workspace } = useApp()
  const samples = useLive(`${workspace.id}/samples/${rule.x_source_id}`, () => api.records({ source_id: rule.x_source_id, limit: 5 }))
  const sample = samples.data?.items.find((item) => item.content_available)
  const task = useTask()
  const [open, setOpen] = useState(false)
  const [result, setResult] = useState<Preview | null>(null)
  if (!sample) return null
  return (
    <>
      <Button
        kind="soft"
        icon="eye"
        onClick={() => {
          setResult(null)
          setOpen(true)
          void task.run('preview', () => api.preview(rule, sample.id), { reads: true, done: setResult, fail: (reason) => textOf(reason) })
        }}
      >
        看看效果
      </Button>
      <Sheet open={open} onClose={() => setOpen(false)} title={result?.matched && !result.translation_enabled ? '最近一条会这样发' : '看看效果'}>
        {task.error ? <Problem text={task.error} /> : !result ? <Skeleton rows={2} label="正在生成" /> : <PreviewResult result={result} />}
      </Sheet>
    </>
  )
}

export function PreviewResult({ result }: { result: Preview }) {
  return (
    <>
      {result.translation_enabled && <Notice>这条规则已开启翻译，预览不翻译原文。</Notice>}
      {result.matched ? <Bubbles result={result} /> : <Empty title="最近一条不会转发" note={reasons[result.reason]} />}
    </>
  )
}

function Bubbles({ result }: { result: Preview }) {
  // 各条消息按顺序取用附件。
  const starts = result.messages.map((_, index) => result.messages.slice(0, index).reduce((sum, message) => sum + message.media_types.length, 0))
  return (
    <div className="bubbles">
      {result.messages.map((message, index) => {
        const media = result.media.slice(starts[index], starts[index]! + message.media_types.length)
        return (
          <div key={index} className="bubble">
            <Thumbs media={media} />
            {message.text && <p>{message.text}</p>}
          </div>
        )
      })}
    </div>
  )
}
