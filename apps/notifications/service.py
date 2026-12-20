"""One-shot private notifications; ambiguous network outcomes are never retried."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select, update

from apps.alerts import _collector_poll_window, _collector_polling_healthy, operational_alerts
from apps.credential_health import AUTH_CODES, credential_snapshot, fingerprint, workspace_x_credential_status
from apps.channel_alerts import CHANNEL_ALERT_CODES, alert_channel_id, channel_notice_scope, channel_recipients
from apps.api.app.db import AlertNotification, AlertScanState, OperationalAlert, TelegramUser, TelegramChannel, ChannelStatus, Subscription, WorkspaceXSource, WorkspaceSourceStatus, XSource, XSourceStatus
from apps.bot.telegram_api import TelegramApiError
from apps.bot.console_ui import clean


LABELS = {
    "x_authentication_rejected": "X API 认证被拒绝，请核查凭证",
    "telegram_authentication_rejected": "Telegram Bot API 认证被拒绝，请核查凭证",
    'source_invalid': '频道关联的 X 来源验证失效',
    'channel_permission_lost': 'Bot 已失去频道发布权限，相关规则已暂停',
    'queue_overdue': '可投递队列已等待至少 5 分钟',
    'channel_failures': '频道最近 3 次终态投递均失败',
    'stream_inactive': '采集流已断开至少 2 分钟',
    'worker_unresponsive': '当前观测的 Worker 均未及时心跳',
    'worker_cycle_slow': '当前在线 Worker 存在至少 10 分钟未完成循环的进程',
}


def panel_url(value):
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip('/') + '/admin', '', ''))


def configuration_status(settings):
    if not settings.operational_alerts_enabled:
        return 'disabled'
    if not settings.telegram_bot_token:
        return 'missing_bot'
    if not settings.alert_recipient_ids and not settings.channel_alerts_enabled:
        return 'missing_recipients'
    return 'ready'


class AlertNotificationService:
    def __init__(self, session_factory, telemetry, api, *, enabled=False, channel_alerts_enabled=False, recipient_ids=(), web_app_url=None, clock=None, batch_size=20, should_stop=None, credential_settings=None):
        self.credential_settings = credential_settings
        self.session_factory = session_factory
        self.telemetry = telemetry
        self.api = api
        self.enabled = enabled
        self.channel_alerts_enabled = channel_alerts_enabled
        self.recipient_ids = tuple(value for value in set(recipient_ids) if type(value) is int and value > 0)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.batch_size = batch_size
        self.should_stop = should_stop or (lambda: False)

    def _lock(self, db):
        # A write lock works on both PostgreSQL and SQLite. Migration seeds this row.
        result = db.execute(update(AlertScanState).where(AlertScanState.id == 1).values(last_scan_status=AlertScanState.last_scan_status))
        if result.rowcount != 1:
            raise RuntimeError('alert_scan_state_missing')

    def _eligible(self, db):
        return db.scalars(select(TelegramUser).where(TelegramUser.is_platform_admin.is_(True), TelegramUser.telegram_id.in_(self.recipient_ids))).all()

    def _recipients(self, db, alert):
        if alert.code in ("source_invalid", "channel_permission_lost") and not self.channel_alerts_enabled:
            return []
        users = {user.id: user for user in self._eligible(db)}
        channel_id = alert_channel_id(alert)
        if self.channel_alerts_enabled and channel_id:
            channel = db.get(TelegramChannel, channel_id)
            chosen = channel.alert_recipient_user_ids if channel else []
            users.update({user.id: user for user in channel_recipients(db, channel_id)
                          if chosen is None or user.id in chosen})
        return [user for user in users.values() if user.telegram_id > 0]

    def _enqueue(self, db, alert, phase, recipients, now):
        for user in recipients:
            exists = db.scalar(select(AlertNotification.id).where(AlertNotification.alert_id == alert.id, AlertNotification.episode == alert.episode, AlertNotification.phase == phase, AlertNotification.recipient_user_id == user.id))
            if exists is None:
                db.add(AlertNotification(alert_id=alert.id, episode=alert.episode, phase=phase, recipient_user_id=user.id, status='pending', resolution=alert.resolution, created_at=now))

    def _credential_fingerprint(self, db, code, workspace_id=None):
        if workspace_id and code == 'x_authentication_rejected':
            return workspace_x_credential_status(db, workspace_id)[0]
        provider = AUTH_CODES[code]
        token = (self.credential_settings.x_api_bearer_token if provider == 'x'
                 else self.credential_settings.telegram_bot_token)
        return fingerprint(provider, token) if token else None

    def _resolution(self, db, alert, evaluation, snapshot):
        if alert.code in AUTH_CODES:
            if self.credential_settings is None:
                return None
            workspace_id = alert.detail.get('workspace_id')
            if workspace_id and alert.code == 'x_authentication_rejected':
                current, state = workspace_x_credential_status(db, workspace_id)
                if (self.credential_settings.x_collector_provider not in {'auto', 'x_api'}
                        or not current or alert.detail.get('credential_fingerprint') != current):
                    return 'not_required'
                return 'condition_cleared' if state == 'healthy' else None
            if alert.detail.get('credential_fingerprint') != self._credential_fingerprint(db, alert.code):
                return 'not_required'
            item = next(item for item in credential_snapshot(db, self.credential_settings)['items']
                        if item['provider'] == AUTH_CODES[alert.code])
            return 'condition_cleared' if item['status'] == 'healthy' else None
        check = {'source_invalid': 'source_invalid', 'channel_permission_lost': 'channel_permission_lost', 'queue_overdue': 'queue', 'channel_failures': 'channel_failures', 'stream_inactive': 'stream', 'worker_unresponsive': 'worker', 'worker_cycle_slow': 'worker'}[alert.code]
        state = evaluation['checks'][check]
        if state == 'not_required':
            return 'not_required'
        if alert.code in CHANNEL_ALERT_CODES:
            channel = db.get(TelegramChannel, alert_channel_id(alert))
            if state == 'unknown' or evaluation['truncated']:
                return None
            if channel is None or channel.status == ChannelStatus.disabled:
                return 'not_required'
            if alert.code == 'source_invalid':
                statuses = db.scalars(select(XSource.status).join(Subscription,
                    Subscription.x_source_id == XSource.id).join(WorkspaceXSource,
                    (WorkspaceXSource.x_source_id == XSource.id)
                    & (WorkspaceXSource.workspace_id == channel.workspace_id)).where(
                        Subscription.channel_id == channel.id,
                        Subscription.workspace_id == channel.workspace_id,
                        XSource.id.in_(alert.detail.get('source_ids', [])),
                        WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                        XSource.status != XSourceStatus.disabled)).all()
                if not statuses:
                    return 'not_required'
                return 'condition_cleared' if all(status == XSourceStatus.active for status in statuses) else None
            if alert.code == 'channel_permission_lost':
                return 'condition_cleared' if channel.status == ChannelStatus.active and channel.bot_can_post else None
            return 'condition_cleared'
        if check == 'stream':
            observed_at = datetime.fromisoformat(snapshot['observed_at']) if snapshot.get('observed_at') else self.clock()
            poll_window = _collector_poll_window(self.credential_settings)
            healthy = any(
                (item.get('stream_status') == 'connected' and item.get('phase') != 'stopped')
                or _collector_polling_healthy(item, observed_at, poll_window, require_completed=True)
                for item in snapshot['collector']['instances']
            )
            return 'condition_cleared' if state == 'ok' and healthy else None
        worker = snapshot['worker']
        fresh = any(item['heartbeat_status'] == 'fresh' for item in worker['instances'])
        if alert.code == 'worker_unresponsive' and fresh:
            return 'condition_cleared'
        if state == 'ok' and fresh and not worker['instances_truncated']:
            return 'condition_cleared'
        return None

    def run_once(self):
        if not (self.enabled and self.api and (self.recipient_ids or self.channel_alerts_enabled)):
            return {'status': 'disabled', 'processed': 0}
        with self.session_factory() as db:
            self._lock(db)
            snapshot = self.telemetry.snapshot()
            now = self.clock()
            evaluation = (operational_alerts(db, snapshot, limit=None, credential_settings=self.credential_settings)
                          if self.credential_settings is not None else operational_alerts(db, snapshot, limit=None))
            if evaluation['status'] == 'unavailable':
                # The evaluator rolls back on a query failure; regain the lock.
                self._lock(db)
                state = db.get(AlertScanState, 1)
                state.last_scan_at, state.last_scan_status = now, 'unavailable'
                db.commit()
                return {'status': 'unavailable', 'processed': 0}
            state = db.get(AlertScanState, 1)
            state.last_scan_at, state.last_scan_status = now, evaluation['status']
            db.execute(update(AlertNotification).where(AlertNotification.status == 'sending', AlertNotification.started_at <= now - timedelta(minutes=15)).values(status='uncertain', finished_at=now, error_code='send_interrupted'))
            current = {}
            for item in evaluation['items']:
                if item['code'] in ('source_invalid', 'channel_permission_lost') and not self.channel_alerts_enabled:
                    continue
                key = item['code'] + ':' + item.get('channel_id', 'global')
                if item['code'] == 'x_authentication_rejected' and item.get('workspace_id'):
                    key = item['code'] + ':workspace:' + item['workspace_id']
                current.setdefault(key, item)
            alerts = {item.fingerprint: item for item in db.scalars(select(OperationalAlert)).all()}
            for key, item in current.items():
                alert = alerts.get(key)
                if alert is None:
                    alert = OperationalAlert(fingerprint=key, code=item['code'], episode=1, active=True, detail={}, first_observed_at=now, last_observed_at=now)
                    db.add(alert)
                    db.flush()
                elif (alert.code in AUTH_CODES and self.credential_settings is not None
                      and alert.detail.get('credential_fingerprint') !=
                      self._credential_fingerprint(db, alert.code, item.get('workspace_id'))):
                    alert.episode += 1
                    alert.first_observed_at = now
                elif not alert.active:
                    alert.episode += 1
                    alert.first_observed_at = now
                alert.active, alert.resolution, alert.resolved_at = True, None, None
                alert.last_observed_at = now
                alert.channel_title = ''.join(c for c in item.get('channel_title', '') if c.isprintable())[:120] or None
                alert.detail = {key: item[key] for key in ('since', 'count', 'source_ids', 'workspace_id') if key in item}
                if alert.code in AUTH_CODES and self.credential_settings is not None:
                    alert.detail = {**alert.detail, 'credential_fingerprint':
                                    self._credential_fingerprint(db, alert.code, item.get('workspace_id'))}
                self._enqueue(db, alert, 'firing', self._recipients(db, alert), now)
            for key, alert in alerts.items():
                if alert.code in ("source_invalid", "channel_permission_lost") and not self.channel_alerts_enabled:
                    continue
                if not alert.active or key in current:
                    continue
                resolution = self._resolution(db, alert, evaluation, snapshot)
                if resolution is None:
                    continue
                alert.active, alert.resolution, alert.resolved_at = False, resolution, now
                sent_to = set(db.scalars(select(AlertNotification.recipient_user_id).where(AlertNotification.alert_id == alert.id, AlertNotification.episode == alert.episode, AlertNotification.phase == 'firing', AlertNotification.status.in_(['sent', 'sending', 'uncertain']))))
                self._enqueue(db, alert, 'resolved', [user for user in self._recipients(db, alert) if user.id in sent_to], now)
            db.commit()
        with self.session_factory() as db:
            ids = db.scalars(select(AlertNotification.id).where(AlertNotification.status == 'pending').order_by(AlertNotification.created_at, AlertNotification.id).limit(self.batch_size)).all()
        processed = 0
        for notification_id in ids:
            if self.should_stop():
                break
            self._send(notification_id)
            processed += 1
        return {'status': evaluation['status'], 'processed': processed}

    def _send(self, notification_id):
        if self.should_stop():
            return
        with self.session_factory() as db:
            self._lock(db)
            if self.should_stop():
                return
            item = db.get(AlertNotification, notification_id)
            if item is None or item.status != 'pending':
                return
            alert = db.get(OperationalAlert, item.alert_id)
            user = db.get(TelegramUser, item.recipient_user_id)
            now = self.clock()
            valid = (self.enabled and self.api and user and alert and user.id in {recipient.id for recipient in self._recipients(db, alert)} and alert.episode == item.episode and alert.active == (item.phase == 'firing'))
            if valid and alert.code in AUTH_CODES:
                valid = (self.credential_settings is not None
                         and alert.detail.get('credential_fingerprint') == self._credential_fingerprint(
                             db, alert.code, alert.detail.get('workspace_id')))
            if valid and item.phase == 'resolved':
                firing = db.scalar(select(AlertNotification).where(
                    AlertNotification.alert_id == item.alert_id,
                    AlertNotification.episode == item.episode,
                    AlertNotification.phase == 'firing',
                    AlertNotification.recipient_user_id == item.recipient_user_id))
                if firing is not None and firing.status == 'sending':
                    return
                valid = firing is not None and firing.status in ('sent', 'uncertain')
            if not valid:
                item.status, item.finished_at, item.error_code = 'skipped', now, 'transition_ineligible'
                db.commit()
                return
            item.status, item.started_at = 'sending', now
            # Only channel managers get channel-specific instructions. The same
            # button opens platform monitoring for platform-only recipients.
            scope = None
            channel_id = alert_channel_id(alert)
            if channel_id and channel_recipients(db, channel_id, only_user_id=user.id):
                channel = db.get(TelegramChannel, channel_id)
                if channel:
                    scope = channel_notice_scope(channel)
            text = self._text(alert, item, scope=scope)
            chat_id = user.telegram_id
            destination = "notice:" + item.id
            db.commit()
        outcome, error, message_id = 'sent', None, None
        try:
            result = self.api.call('sendMessage', chat_id=chat_id, text=text, protect_content=True, reply_markup={'inline_keyboard': [[{'text': '查看当前状态', 'callback_data': destination}]]}, link_preview_options={'is_disabled': True})
            message_id = result.get('message_id') if isinstance(result, dict) else None
            if type(message_id) is not int or message_id <= 0:
                outcome, error, message_id = 'uncertain', 'invalid_send_response', None
        except TelegramApiError as exc:
            outcome = 'failed' if exc.error_code is not None and 400 <= exc.error_code < 500 else 'uncertain'
            error = 'telegram_rejected' if outcome == 'failed' else 'send_unknown'
        except Exception:
            outcome, error = 'uncertain', 'send_unknown'
        with self.session_factory() as db:
            self._lock(db)
            item = db.get(AlertNotification, notification_id)
            if item is None:
                return
            if message_id is not None:
                item.telegram_message_id = message_id
            if item.status == 'sending':
                item.status, item.error_code, item.finished_at = outcome, error, self.clock()
            db.commit()

    @staticmethod
    def _text(alert, item, *, scope=None):
        heading = '运营告警' if item.phase == 'firing' else '告警条件解除'
        label = LABELS.get(alert.code, '运营状态异常')
        detail = '请点下方按钮核查当前状态。'
        if item.phase == 'resolved':
            detail = '监控条件不再适用。' if item.resolution == 'not_required' else '当前已不再满足触发条件。'
            if alert.code == 'channel_permission_lost':
                label = '频道发布权限'
                if item.resolution == 'condition_cleared':
                    label = '机器人的频道发布权限已恢复'
                    detail = '规则不会自动恢复。'
                    if scope:
                        detail += '请点「查看当前状态」→「检查规则」，核对后再启用。'
            if alert.code in ('queue_overdue', 'channel_failures'):
                detail += '不代表历史任务成功。'
            if alert.code.startswith('worker_'):
                detail += '仅描述当前观测的 Worker 整体状态。'
        if not scope and alert.channel_title:
            scope = f'频道：{clean(alert.channel_title, 120)}'
        lines = [heading, label, scope, detail, f'事件：{clean(alert.id, 36)} / {item.episode}']
        return '\n'.join(line for line in lines if line)
