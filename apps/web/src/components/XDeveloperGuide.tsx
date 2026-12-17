import { useEffect, useId, useRef, useState, type SyntheticEvent } from 'react'
import { Icon } from './Icon'
import { Disclosure } from './ui/Disclosure'
import './XDeveloperGuide.css'

type Props = { audience: 'pending' | 'manager' | 'member'; configured?: boolean; optional?: boolean }

const PURPOSE_EXAMPLE =
  'I use the X API to follow selected public X accounts and relay their new posts to Telegram channels that I manage or am authorized to manage. Forwarded posts include author attribution and a link to the original post. I use public account lookup and filtered stream to receive matching posts. I do not need access to protected posts or permission to publish on behalf of X users.'

const FAQ_ITEMS = [
  {
    q: '看不到或遗失了 Bearer Token？',
    a: '在 X 控制台对应 App 的 Keys and Tokens 中点击 Regenerate 重新生成；旧令牌会立即失效，请同步更新。',
  },
  {
    q: 'X API 会产生费用吗？',
    a: '阅读指南与保存凭证不扣费；添加账号和实时转发按 X 官方按量计费消耗额度，建议在 Billing / Credits 设置消费上限。',
  },
  {
    q: '保存后为什么没有新消息？',
    a: '保存仅加密存储令牌；请确认 X 账号验证通过、频道权限正常、转发规则处于“运行中”，且开启后有新的公开帖子。',
  },
] as const

export function XDeveloperGuide({ audience, configured, optional = false }: Props) {
  const [copied, setCopied] = useState<'idle' | 'success' | 'error'>('idle')
  const copyAttempt = useRef(0)
  const copyResetTimer = useRef<number | null>(null)
  const purposeRef = useRef<HTMLTextAreaElement>(null)
  const purposeId = useId()

  function clearCopyTimer() {
    if (copyResetTimer.current !== null) {
      window.clearTimeout(copyResetTimer.current)
      copyResetTimer.current = null
    }
  }

  useEffect(() => clearCopyTimer, [])

  function handleToggle(event: SyntheticEvent<HTMLDetailsElement>) {
    if (event.target !== event.currentTarget || event.currentTarget.open) return
    copyAttempt.current += 1
    clearCopyTimer()
    setCopied('idle')
  }

  async function copyPurpose() {
    const attempt = ++copyAttempt.current
    clearCopyTimer()
    try {
      await navigator.clipboard.writeText(PURPOSE_EXAMPLE)
      if (attempt !== copyAttempt.current) return
      setCopied('success')
      copyResetTimer.current = window.setTimeout(() => {
        if (attempt !== copyAttempt.current) return
        setCopied('idle')
        copyResetTimer.current = null
      }, 2000)
    } catch {
      if (attempt !== copyAttempt.current) return
      purposeRef.current?.focus()
      purposeRef.current?.select()
      setCopied('error')
    }
  }

  const summarySubtitle = optional
    ? audience === 'member'
      ? '免 API 模式无需配置；了解管理员如何按需接入'
      : configured
        ? '3 步完成官方凭证配置、更换与排查'
        : '免 API 模式无需配置；仅当使用官方凭证时参考'
    : audience === 'member'
      ? '普通成员无需配置；由空间管理员填入凭证'
      : configured
        ? '3 步完成凭证配置、更换与连接核对'
        : '3 步获取并填入 Bearer Token'

  const introText =
    audience === 'member'
      ? '普通成员无需申请开发者账号，由空间所有者或管理员在 Papervane 设置中填入即可。'
      : audience === 'pending'
        ? '先用空间开通码创建或加入空间，再按以下 3 步将 Bearer Token 填入 Papervane。'
        : '按以下 3 步获取 Bearer Token 并填入 Papervane；阅读本指南不会请求 X。'

  const step3Text =
    audience === 'member'
      ? '由空间所有者或管理员将令牌粘贴到 Papervane「设置 → 工作空间 X 凭证」保存，必要时检查连接状态。'
      : configured
        ? '如需更换，将新令牌粘贴到上方输入框并保存；留空不会改动现有凭证，必要时检查连接状态。'
        : '将令牌粘贴到上方输入框并保存；保存后添加公开 X 账号，必要时检查连接状态。'

  return (
    <details className="x-developer-guide" onToggle={handleToggle}>
      <summary className="x-guide-trigger">
        <Icon name="guide" size={18} className="x-guide-icon" />
        <span className="x-guide-trigger-copy">
          <strong>{optional ? '官方 X API 接入指南（可选参考）' : 'X API 新手图文教程'}</strong>
          <small>{summarySubtitle}</small>
        </span>
        <Icon name="next" size={14} className="x-guide-chevron" />
      </summary>

      <div className="x-guide-content">
        <p className="x-guide-intro">{introText}</p>

        <ol className="x-guide-list">
          <li className="x-guide-item">
            <div className="x-guide-step-head">
              <span className="x-guide-num" aria-hidden="true">01</span>
              <h3>创建应用</h3>
            </div>
            <p>
              在 X Developer Portal 创建 Project 与 App（示例名 <strong>Papervane Personal</strong>）。
            </p>
            <a className="x-guide-link" href="https://console.x.com/" target="_blank" rel="noopener noreferrer">
              打开 X Developer Portal
              <Icon name="external" size={14} />
              <span className="sr-only">（在新窗口打开）</span>
            </a>
            <div className="x-guide-purpose">
              <div className="x-guide-purpose-head">
                <label htmlFor={purposeId}>英文用途说明</label>
                <button
                  className="btn btn-secondary x-guide-copy-btn"
                  type="button"
                  data-copied={copied === 'success' ? 'true' : undefined}
                  onClick={() => void copyPurpose()}
                >
                  <Icon
                    name={copied === 'success' ? 'check' : 'copy'}
                    size={16}
                    motion={copied === 'success' ? 'confirm' : 'none'}
                  />
                  {copied === 'success' ? '已复制' : '复制用途说明'}
                </button>
              </div>
              <textarea id={purposeId} ref={purposeRef} readOnly rows={4} value={PURPOSE_EXAMPLE} />
              {copied !== 'idle' && (
                <p className="x-guide-note" role="status">
                  {copied === 'success'
                    ? '已复制英文用途说明，请按你的实际用途修改后填写。'
                    : '无法自动复制，已选中示例文字，可手动复制。'}
                </p>
              )}
            </div>
          </li>

          <li className="x-guide-item">
            <div className="x-guide-step-head">
              <span className="x-guide-num" aria-hidden="true">02</span>
              <h3>复制 Bearer Token</h3>
            </div>
            <p>
              进入 App 的 <strong>Keys and Tokens</strong>，生成并复制完整 <strong>Bearer Token</strong>（勿带{' '}
              <code>Bearer </code> 前缀或换行）。
            </p>
            <p className="x-guide-note">令牌属敏感凭证，切勿截图或外泄；无需填写 API Key 或 Access Token。</p>
          </li>

          <li className="x-guide-item">
            <div className="x-guide-step-head">
              <span className="x-guide-num" aria-hidden="true">03</span>
              <h3>粘贴并保存</h3>
            </div>
            <p>{step3Text}</p>
          </li>
        </ol>

        <Disclosure
          summary="常见问题"
          className="x-guide-faq"
          summaryClassName="x-guide-faq-summary"
          contentClassName="x-guide-faq-body"
        >
          <dl className="x-guide-faq-list">
            {FAQ_ITEMS.map((item) => (
              <div key={item.q}>
                <dt>{item.q}</dt>
                <dd>{item.a}</dd>
              </div>
            ))}
          </dl>
        </Disclosure>
      </div>
    </details>
  )
}
