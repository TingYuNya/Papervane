import { useEffect, useRef, useState } from 'react'
import {
  fetchDeliveryPage, previewSubscription, type DeliveryRecord, type RuleDraft,
  type RulePreview, type TelegramChannel,
} from '../lib/api'
import { safeExternalLinkUrl } from '../lib/safeUrl'

type Props = {
  workspaceId: string
  draft: RuleDraft
  channels: TelegramChannel[]
  primaryId: string
}

const labels: Record<string, string> = {
  text: '正文', album: '媒体组', photo: '照片', video: '视频', animation: '动图', animated_gif: '动图',
}

export function RuleSamplePreview({ workspaceId, draft, channels, primaryId }: Props) {
  const [samples, setSamples] = useState<DeliveryRecord[]>([])
  const [sampleId, setSampleId] = useState('')
  const [chosenId, setChosenId] = useState('')
  const [loading, setLoading] = useState(false)
  const [note, setNote] = useState('')
  const channelId = channels.some((item) => item.id === chosenId) ? chosenId : primaryId

  async function loadSamples() {
    if (loading) return
    setLoading(true)
    setNote('')
    try {
      const page = await fetchDeliveryPage(workspaceId, { sourceId: draft.x_source_id })
      const posts = page.items.filter((post) => post.x_source_id === draft.x_source_id)
      setSamples(posts)
      if (!posts.length) setNote('这个账号还没有投递记录。可先保存规则，首次投递后再预览。')
    } catch {
      setNote('历史帖子读取失败，请重试。')
    } finally {
      setLoading(false)
    }
  }

  return (
    <section className="rule-sample-preview" aria-label="规则预览">
      {!samples.length ? (
        <button type="button" className="btn btn-secondary" disabled={loading} onClick={loadSamples}>
          {loading ? '正在读取历史帖子…' : '用历史帖子预览'}
        </button>
      ) : (
        <>
          <label>
            选择本账号的历史帖子
            <select value={sampleId} onChange={(event) => setSampleId(event.target.value)}>
              <option value="">选择历史帖子</option>
              {samples.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.post_text?.slice(0, 56) || '媒体帖'} · {item.x_post_id}
                </option>
              ))}
            </select>
          </label>
          {channels.length > 1 && (
            <label>
              预览频道
              <select value={channelId} onChange={(event) => setChosenId(event.target.value)}>
                {channels.map((channel) => (
                  <option value={channel.id} key={channel.id}>{channel.title}</option>
                ))}
              </select>
            </label>
          )}
          {sampleId && (
            <PreviewResult
              key={JSON.stringify([sampleId, channelId, draft])}
              workspaceId={workspaceId}
              payload={{ ...draft, channel_id: channelId, sample_delivery_id: sampleId }}
            />
          )}
        </>
      )}
      {note && <p className="rule-extra-note" role="status">{note}</p>}
    </section>
  )
}

// Remount on any change to the sample, channel or draft. Late responses cannot
// replace the current preview, even after switching away and back.
function PreviewResult({ workspaceId, payload }: {
  workspaceId: string
  payload: Parameters<typeof previewSubscription>[1]
}) {
  const [preview, setPreview] = useState<RulePreview | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const result = useRef<HTMLDivElement>(null)
  const link = import.meta.env.VITE_LOCAL_PREVIEW === 'true' ? null : safeExternalLinkUrl(preview?.post_url, ['x.com'])

  useEffect(() => {
    if (preview || error) result.current?.scrollIntoView?.({ block: 'nearest' })
  }, [preview, error])

  async function generate() {
    if (loading) return
    setLoading(true)
    setPreview(null)
    setError('')
    try {
      setPreview(await previewSubscription(workspaceId, payload))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '无法预览，请重新选择帖子')
    } finally {
      setLoading(false)
    }
  }

  return (
    <>
      <button type="button" className="btn btn-secondary" disabled={loading} onClick={generate}>
        {loading ? '正在预览…' : '预览规则效果（不会发送）'}
      </button>
      {(error || preview) && (
        <div ref={result} className="rule-preview-result">
          {error && <p className="inline-error" role="alert">{error}</p>}
          {preview && !preview.matched && (
            <p className="rule-extra-note" role="status">
              {preview.reason === 'image_required' ? '这条帖子没有照片，只有视频或动图也会被过滤。'
                : preview.reason === 'video_required' ? '这条帖子没有视频，照片和动图不算视频。'
                  : '此类帖子不在已选类型中，将被过滤。'}
            </p>
          )}
          {preview?.matched && (
            <>
              <p className="rule-extra-note" role="status">
                符合规则 · {preview.template_layout === 'auto' ? '自动合并' : '正文优先'} · 实际发送时不可用的媒体可能被跳过。
              </p>
              <ol aria-label="预计发送顺序">
                {preview.messages.map((message, index) => (
                  <li key={index}>
                    <strong>{labels[message.kind] ?? '消息'}</strong>
                    {message.kind === 'album' && ` · ${message.media_types.map((kind) => labels[kind] ?? '媒体').join('、')}`}
                    {message.original_link && ' · 附原帖链接'}
                    {message.text && <p>{message.text}</p>}
                  </li>
                ))}
              </ol>
            </>
          )}
          {link && <a href={link} target="_blank" rel="noopener noreferrer">在 X 查看原帖</a>}
        </div>
      )}
    </>
  )
}
