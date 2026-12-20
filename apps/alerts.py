"""Read-only operational alerts evaluated at the time of a platform sample."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import SQLAlchemyError

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import ChannelStatus, DeliveryTask, DeliveryTaskStatus, Subscription, SubscriptionStatus, TelegramChannel, WorkspaceXSource, WorkspaceSourceStatus, XSource, XSourceStatus
from apps.api.app.db.models import ProviderCredentialState, WorkspaceXCredential
from apps.delivery_stats import channel_failure_streaks


def _collector_poll_window(credential_settings) -> timedelta:
    interval = getattr(credential_settings, 'x_poll_interval_seconds', None)
    if isinstance(interval, int) and interval > 0:
        return timedelta(seconds=max(120, interval * 3))
    return timedelta(minutes=10)


def _collector_polling_healthy(item, now: datetime, poll_window: timedelta, *, require_completed: bool = False) -> bool:
    if item.get('collector_mode') != 'polling' or item.get('phase') == 'stopped':
        return False
    heartbeat_at = item.get('last_heartbeat_at')
    if not heartbeat_at or (now - datetime.fromisoformat(heartbeat_at)).total_seconds() > 45:
        return False
    last_poll = (
        item.get('last_poll_completed_at')
        if require_completed
        else (item.get('last_poll_completed_at') or item.get('started_at'))
    )
    if not last_poll:
        return False
    return now - datetime.fromisoformat(last_poll) < poll_window


def _collector_inactive_since(item, now: datetime) -> datetime:
    if item.get('collector_mode') == 'polling':
        heartbeat_at = item.get('last_heartbeat_at')
        heartbeat_fresh = (
            item.get('phase') != 'stopped'
            and bool(heartbeat_at)
            and (now - datetime.fromisoformat(heartbeat_at)).total_seconds() <= 45
        )
        if heartbeat_fresh:
            stamp = item.get('last_poll_completed_at') or item['started_at']
        else:
            stamp = heartbeat_at or item.get('last_poll_completed_at') or item['started_at']
        return datetime.fromisoformat(stamp)
    stamp = item.get('stream_disconnected_at') or item.get('last_stream_activity_at') or item['started_at']
    return datetime.fromisoformat(stamp)


def _collector_health(instances, truncated, now, poll_window):
    if any(
        (item.get('stream_status') == 'connected' and item.get('phase') != 'stopped')
        or _collector_polling_healthy(item, now, poll_window)
        for item in instances
    ):
        return 'ok', None
    if truncated or not instances:
        return 'unknown', None
    since = max(_collector_inactive_since(item, now) for item in instances)
    if any(item.get('collector_mode') != 'polling' and item.get('phase') != 'stopped'
           and now - _collector_inactive_since(item, now) < timedelta(minutes=2)
           for item in instances):
        return 'ok', None
    return 'alert', since


def operational_alerts(db, snapshot, *, limit=20, credential_settings=None):
    now = datetime.fromisoformat(snapshot['observed_at'])
    checks = {'stream': 'unknown', 'worker': 'unknown', 'queue': 'unknown', 'channel_failures': 'unknown', 'source_invalid': 'unknown', 'channel_permission_lost': 'unknown'}
    if credential_settings is not None:
        checks.update(x_credentials='unknown', telegram_credentials='unknown')
    items = []
    truncated = False
    scopes = set()
    try:
        if credential_settings is not None:
            from apps.credential_health import credential_snapshot
            for item in credential_snapshot(db, credential_settings, now=now)['items']:
                state = item['status']
                checks[item['provider'] + '_credentials'] = ('alert' if state == 'authentication_rejected'
                    else 'not_required' if state == 'not_configured' else 'ok' if state == 'healthy' else 'unknown')
                if state == 'authentication_rejected':
                    items.append({'code': item['provider'] + '_authentication_rejected', 'since': item['rejected_at'].isoformat()})
            provider = getattr(credential_settings, 'x_collector_provider', None)
            if provider in {'x_api', 'auto'}:
                # Only consider observations for the currently installed credential.
                rows = db.execute(select(
                    WorkspaceXCredential.workspace_id, ProviderCredentialState.rejected_at,
                ).join(ProviderCredentialState,
                    WorkspaceXCredential.token_fingerprint == ProviderCredentialState.credential_fingerprint
                ).where(
                    ProviderCredentialState.provider == 'x',
                    ProviderCredentialState.rejected_sequence > ProviderCredentialState.success_sequence,
                    ProviderCredentialState.rejected_at.is_not(None),
                ).order_by(WorkspaceXCredential.workspace_id).limit(None if limit is None else limit + 1)).all()
                if rows:
                    checks['x_credentials'] = 'alert'
                    truncated = limit is not None and len(rows) > limit
                    for workspace_id, since in rows[:limit]:
                        items.append({'code': 'x_authentication_rejected', 'workspace_id': workspace_id,
                                      'since': normalized_utc(since).isoformat()})
                elif checks['x_credentials'] in {'ok', 'not_required'}:
                    total, healthy = db.execute(select(
                        func.count(WorkspaceXCredential.workspace_id),
                        func.count(case((ProviderCredentialState.last_result == 'success', 1))),
                    ).select_from(WorkspaceXCredential).outerjoin(ProviderCredentialState, and_(
                        ProviderCredentialState.provider == 'x',
                        WorkspaceXCredential.token_fingerprint == ProviderCredentialState.credential_fingerprint,
                    ))).one()
                    if total:
                        checks['x_credentials'] = 'ok' if total == healthy else 'unknown'
                scopes = set(db.scalars(select(WorkspaceXCredential.workspace_id).select_from(Subscription)
                    .outerjoin(WorkspaceXCredential, WorkspaceXCredential.workspace_id == Subscription.workspace_id)
                    .where(Subscription.status == SubscriptionStatus.active).distinct()))
        active_rules = db.scalar(select(func.count()).select_from(Subscription).where(Subscription.status == SubscriptionStatus.active))
        due_at = func.coalesce(DeliveryTask.next_attempt_at, DeliveryTask.created_at)
        overdue = db.execute(select(
            TelegramChannel.id, TelegramChannel.workspace_id, TelegramChannel.title,
            func.min(due_at).label('since'), func.count().label('count'),
        ).join(DeliveryTask, DeliveryTask.channel_id == TelegramChannel.id).join(
            Subscription, DeliveryTask.subscription_id == Subscription.id,
        ).where(
            DeliveryTask.status == DeliveryTaskStatus.queued,
            DeliveryTask.workspace_id == TelegramChannel.workspace_id,
            Subscription.workspace_id == TelegramChannel.workspace_id,
            Subscription.channel_id == TelegramChannel.id,
            due_at <= now - timedelta(minutes=5),
            Subscription.status == SubscriptionStatus.active,
            TelegramChannel.status == ChannelStatus.active,
            TelegramChannel.bot_can_post.is_(True),
        ).group_by(TelegramChannel.id, TelegramChannel.workspace_id, TelegramChannel.title).order_by(func.min(due_at), TelegramChannel.id).limit(None if limit is None else limit + 1)).all()
        checks['queue'] = 'alert' if overdue else 'ok'
        truncated = truncated or (limit is not None and len(overdue) > limit)
        for channel_id, workspace_id, title, since, count in overdue[:limit]:
            items.append({'code': 'queue_overdue', 'channel_id': channel_id, 'workspace_id': workspace_id, 'channel_title': title, 'since': since.replace(tzinfo=since.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(), 'count': count})

        outcomes = channel_failure_streaks().subquery()
        failures = db.execute(select(
            TelegramChannel.id, TelegramChannel.workspace_id, TelegramChannel.title, outcomes.c.since, outcomes.c.count,
        ).join(outcomes, outcomes.c.channel_id == TelegramChannel.id).where(outcomes.c.count >= 3,
            TelegramChannel.status != ChannelStatus.disabled).order_by(TelegramChannel.id).limit(None if limit is None else limit + 1)).all()
        checks['channel_failures'] = 'alert' if failures else 'ok'
        truncated = truncated or (limit is not None and len(failures) > limit)
        for channel_id, workspace_id, title, since, count in failures[:limit]:
            items.append({'code': 'channel_failures', 'channel_id': channel_id, 'workspace_id': workspace_id, 'channel_title': title, 'since': since.replace(tzinfo=since.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(), 'count': count})
        invalid_sources = db.execute(select(
            TelegramChannel.id, TelegramChannel.workspace_id, TelegramChannel.title,
            func.count(func.distinct(XSource.id)),
        ).join(Subscription, Subscription.channel_id == TelegramChannel.id).join(
            XSource, XSource.id == Subscription.x_source_id,
        ).join(WorkspaceXSource, (WorkspaceXSource.workspace_id == TelegramChannel.workspace_id)
               & (WorkspaceXSource.x_source_id == XSource.id)).where(
            TelegramChannel.status != ChannelStatus.disabled,
            Subscription.workspace_id == TelegramChannel.workspace_id,
            WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            XSource.status == XSourceStatus.invalid,
        ).group_by(TelegramChannel.id, TelegramChannel.workspace_id, TelegramChannel.title)
          .order_by(TelegramChannel.id).limit(None if limit is None else limit + 1)).all()
        checks['source_invalid'] = 'alert' if invalid_sources else 'ok'
        truncated = truncated or (limit is not None and len(invalid_sources) > limit)
        for channel_id, workspace_id, title, count in invalid_sources[:limit]:
            items.append({'code': 'source_invalid', 'channel_id': channel_id, 'workspace_id': workspace_id, 'channel_title': title, 'count': count, 'source_ids': list(db.scalars(select(XSource.id).join(Subscription, Subscription.x_source_id == XSource.id).join(WorkspaceXSource, (WorkspaceXSource.x_source_id == XSource.id) & (WorkspaceXSource.workspace_id == workspace_id)).where(Subscription.channel_id == channel_id, Subscription.workspace_id == workspace_id, WorkspaceXSource.status == WorkspaceSourceStatus.enabled, XSource.status == XSourceStatus.invalid)))})
        lost = db.scalars(select(TelegramChannel).where(
            TelegramChannel.status == ChannelStatus.permission_lost,
        ).order_by(TelegramChannel.id).limit(None if limit is None else limit + 1)).all()
        checks['channel_permission_lost'] = 'alert' if lost else 'ok'
        truncated = truncated or (limit is not None and len(lost) > limit)
        for channel in lost[:limit]:
            items.append({'code': 'channel_permission_lost', 'channel_id': channel.id, 'workspace_id': channel.workspace_id, 'channel_title': channel.title})
    except SQLAlchemyError:
        db.rollback()
        return {'status': 'unavailable', 'checks': {key: 'unknown' for key in checks}, 'items': [], 'truncated': False}

    collector = snapshot['collector']
    poll_window = _collector_poll_window(credential_settings)
    if not active_rules:
        checks['stream'] = 'not_required'
    else:
        # A healthy public poller must not mask a disconnected workspace stream.
        groups = [collector['instances']]
        if scopes:
            by_scope = {}
            for instance in collector['instances']:
                by_scope.setdefault(instance.get('workspace_id'), []).append(instance)
            groups = [by_scope.get(scope, []) for scope in scopes]
        results = [_collector_health(group, collector['instances_truncated'], now, poll_window)
                   for group in groups]
        failures = [since for status, since in results if status == 'alert']
        if failures:
            checks['stream'] = 'alert'
            items.append({'code': 'stream_inactive', 'since': min(failures).isoformat()})
        else:
            checks['stream'] = 'ok' if all(status == 'ok' for status, _ in results) else 'unknown'

    worker = snapshot['worker']
    if not active_rules and not overdue:
        checks['worker'] = 'not_required'
    elif worker['instances']:
        live = [item for item in worker['instances'] if item['heartbeat_status'] == 'fresh']
        if not live and not worker['instances_truncated']:
            checks['worker'] = 'alert'
            items.append({'code': 'worker_unresponsive', 'since': max(item['last_heartbeat_at'] for item in worker['instances'])})
        elif live:
            checks['worker'] = 'ok'
            for item in live:
                last_cycle = item['last_cycle_completed_at'] or item['started_at']
                if now - datetime.fromisoformat(last_cycle) >= timedelta(minutes=10):
                    checks['worker'] = 'alert'
                    items.append({'code': 'worker_cycle_slow', 'since': last_cycle, 'instance_id': item['instance_id']})

    return {'status': 'partial' if 'unknown' in checks.values() else 'ok', 'checks': checks, 'items': items, 'truncated': truncated}
