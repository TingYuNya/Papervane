import { inMiniApp } from '../app/telegram'
import { Button, Dots, OutLink } from '../ui/Button'
import { Mascot } from '../ui/Mascot'

export function Splash() {
  return (
    <main className="entrance" role="status" aria-label="正在打开">
      <Mascot size={148} />
      <Dots />
    </main>
  )
}

/** 没登录，或登录了但还没有空间。 */
export function Entrance({ member, botUrl, error, onRetry }: { member: boolean; botUrl: string; error: string; onRetry: () => void }) {
  const title = error ? '没能登录' : member ? '还差一步' : 'Papervane'
  const note = error || (member ? '先给机器人发送 /start，再回来刷新。' : '把 X 上的新帖，送到你的 Telegram 频道。')
  return (
    <main className="entrance">
      <Mascot size={148} mood={error ? 'worry' : 'smile'} tone={error ? 'sakura' : 'peach'} />
      <h1>{title}</h1>
      <p>{note}</p>
      <div className="entrance-actions">
        {botUrl && !error && (
          <OutLink href={botUrl} kind="primary" icon="telegram">
            {member ? '打开机器人' : '在 Telegram 里打开'}
          </OutLink>
        )}
        {(error || member || inMiniApp()) && (
          <Button kind={error ? 'primary' : 'soft'} icon="refresh" onClick={onRetry}>
            {error ? '再试一次' : '刷新'}
          </Button>
        )}
      </div>
    </main>
  )
}
