from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text

from apps.api.app.db import ProviderCredentialState, TelegramUser
from apps.api.tests.test_workspace_resources import login
from apps.credential_health import CredentialObserver, credential_snapshot, begin_observation, finish_observation
from apps.bot.telegram_api import TelegramApi, TelegramApiError
from apps.x_api import XApi, XApiError


def observer(app, settings, provider='telegram'):
    token = settings.telegram_bot_token if provider == 'telegram' else settings.x_api_bearer_token
    return CredentialObserver(app.state.database.session_factory, provider, token)


def item(app, settings, provider='telegram', **kwargs):
    with app.state.database.session_factory() as db:
        return next(row for row in credential_snapshot(db, settings, **kwargs)['items'] if row['provider'] == provider)


def test_out_of_order_results_and_unknown_do_not_clear_rejection(app, settings):
    o = observer(app, settings)
    earlier, later = o.begin(), o.begin()
    assert earlier is not None and later.sequence > earlier.sequence
    o.finish(later, 401)
    o.finish(earlier, 200, success=True)
    assert item(app, settings)['status'] == 'authentication_rejected'
    for status in [403, 429, 500, None]:
        o.finish(o.begin(), status)
        assert item(app, settings)['status'] == 'authentication_rejected'
    o.finish(o.begin(), 200, success=True)
    assert item(app, settings)['status'] == 'healthy'
    o.finish(later, 401)
    assert item(app, settings)['status'] == 'healthy'


def test_success_started_after_rejection_can_finish_first(app, settings):
    o = observer(app, settings)
    reject, success = o.begin(), o.begin()
    o.finish(success, 200, success=True)
    o.finish(reject, 401)
    assert item(app, settings)['status'] == 'healthy'


def test_rotation_never_uses_old_token_observation(app, settings):
    old = observer(app, settings)
    ticket = old.begin()
    old.finish(ticket, 401)
    settings.telegram_bot_token = 'rotated-synthetic-token'
    assert item(app, settings)['status'] == 'unknown'
    new = observer(app, settings)
    new.finish(new.begin(), 401)
    old.finish(old.begin(), 200, success=True)
    assert item(app, settings)['status'] == 'authentication_rejected'
    with app.state.database.session_factory() as db:
        assert len(db.scalars(select(ProviderCredentialState)).all()) == 2


def test_never_and_stale_are_explicit(app, settings):
    assert item(app, settings)['observation_status'] == 'never'
    assert item(app, settings, 'x')['status'] == 'not_configured'
    now = datetime.now(timezone.utc)
    o = observer(app, settings)
    o.clock = lambda: now - timedelta(minutes=16)
    o.finish(o.begin(), 200, success=True)
    assert item(app, settings, now=now)['observation_status'] == 'stale'


def test_sqlite_writer_lock_fails_fast_without_changing_send_result(app, settings, monkeypatch):
    o = observer(app, settings)
    with app.state.database.engine.connect() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        assert o.begin() is None
        api = TelegramApi('synthetic', credential_observer=o)
        monkeypatch.setattr(api, '_call', lambda *args, **kwargs: {'message_id': 42})
        assert api.call('sendMessage') == {'message_id': 42}
        connection.rollback()
    o.finish(o.begin(), 200, success=True)
    assert item(app, settings)['status'] == 'healthy'
    with app.state.database.engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA busy_timeout').scalar() == 5000


def test_observer_exceptions_never_change_telegram_result(monkeypatch):
    bad = SimpleNamespace(begin=lambda: 1, finish=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('secret')))
    api = TelegramApi('synthetic', credential_observer=bad)
    monkeypatch.setattr(api, '_call', lambda *args, **kwargs: {'message_id': 9})
    assert api.call('sendMessage') == {'message_id': 9}
    def fail(*args, **kwargs):
        raise TelegramApiError('sendMessage', 401, 'rejected')
    monkeypatch.setattr(api, '_call', fail)
    with pytest.raises(TelegramApiError) as exc:
        api.call('sendMessage')
    assert exc.value.error_code == 401
    bad.begin = lambda: (_ for _ in ()).throw(RuntimeError('secret'))
    assert begin_observation(bad) is None


@pytest.mark.parametrize('code', [401, 403])
def test_telegram_http_error_preserves_classification_even_invalid_body(app, settings, monkeypatch, code):
    def fail(*args, **kwargs):
        raise HTTPError('https://synthetic.invalid', code, 'error', {}, BytesIO(b'not-json'))
    monkeypatch.setattr('apps.bot.telegram_api.urlopen', fail)
    api = TelegramApi('synthetic', credential_observer=observer(app, settings))
    with pytest.raises(TelegramApiError):
        api.call('getMe')
    state = item(app, settings)
    assert state['status'] == ('authentication_rejected' if code == 401 else 'unknown')
    assert state['last_result'] == ('authentication_rejected' if code == 401 else 'access_denied')


@pytest.mark.parametrize('code', [401, 403])
def test_x_http_error_not_all_forbidden_are_bad_credentials(app, settings, monkeypatch, code):
    settings.x_api_bearer_token = 'synthetic-x'
    def fail(*args, **kwargs):
        raise HTTPError('https://synthetic.invalid', code, 'error', {}, BytesIO(b''))
    monkeypatch.setattr('apps.x_api.urlopen', fail)
    api = XApi('synthetic-x', credential_observer=observer(app, settings, 'x'))
    with pytest.raises(XApiError) as exc:
        api.get_tweet_usage()
    assert exc.value.title == ('credential_rejected' if code == 401 else 'access_denied')
    assert item(app, settings, 'x')['status'] == ('authentication_rejected' if code == 401 else 'unknown')


def test_platform_read_only_access_and_no_sensitive_fields(app, client, settings):
    path = '/api/v1/admin/credential-health'
    assert client.get(path).status_code == 401
    login(client, settings, 88001)
    assert client.get(path).status_code == 403
    with app.state.database.session_factory() as db:
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88001)).is_platform_admin = True
        db.commit()
    o = observer(app, settings)
    o.finish(o.begin(), 401)
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert 'fingerprint' not in response.text and settings.telegram_bot_token not in response.text
    assert response.json()['items'][1]['status'] == 'authentication_rejected'


def test_telegram_rejection_is_persisted_and_notification_is_failed(app, settings):
    from apps.api.app.db import AlertScanState, AlertNotification, OperationalAlert
    from apps.notifications.service import AlertNotificationService
    now = datetime.now(timezone.utc)
    with app.state.database.session_factory() as db:
        db.add(AlertScanState(id=1, last_scan_status='never'))
        db.add(TelegramUser(telegram_id=11, first_name='Synthetic', is_platform_admin=True))
        db.commit()
    o = observer(app, settings)
    o.finish(o.begin(), 401)
    def denied(*args, **kwargs):
        raise TelegramApiError('sendMessage', 401, 'unauthorized')
    snapshot = {'observed_at': now.isoformat(), 'collector': {'instances': [], 'instances_truncated': False},
                'worker': {'instances': [], 'instances_truncated': False}}
    service = AlertNotificationService(app.state.database.session_factory, SimpleNamespace(snapshot=lambda: snapshot),
        SimpleNamespace(call=denied), enabled=True, recipient_ids=[11], web_app_url='https://panel.invalid',
        credential_settings=settings)
    service.run_once()
    service.run_once()
    with app.state.database.session_factory() as db:
        event = db.scalar(select(OperationalAlert))
        assert event.code == 'telegram_authentication_rejected' and event.active
        assert db.scalar(select(AlertNotification)).status == 'failed'
    settings.telegram_bot_token = 'rotated-synthetic'
    service.run_once()
    with app.state.database.session_factory() as db:
        event = db.scalar(select(OperationalAlert))
        assert not event.active and event.resolution == 'not_required'
    new = observer(app, settings)
    new.finish(new.begin(), 401)
    service.run_once()
    with app.state.database.session_factory() as db:
        event = db.scalar(select(OperationalAlert))
        assert event.active and event.episode == 2
    new.finish(new.begin(), 200, success=True)
    service.run_once()
    with app.state.database.session_factory() as db:
        assert db.scalar(select(OperationalAlert)).resolution == 'condition_cleared'


def test_x_json_success_and_stream_connection_are_passive_success(app, settings, monkeypatch):
    settings.x_api_bearer_token = 'synthetic-x'
    o = observer(app, settings, 'x')
    o.finish(o.begin(), 401)
    monkeypatch.setattr('apps.x_api.urlopen', lambda *args, **kwargs: BytesIO(b'{}'))
    api = XApi('synthetic-x', credential_observer=o)
    assert api.get_tweet_usage() == {}
    assert item(app, settings, 'x')['status'] == 'healthy'
    o.finish(o.begin(), 401)
    assert list(api.iter_filtered_stream(stop_after_seconds=0)) == []
    assert item(app, settings, 'x')['status'] == 'healthy'


@pytest.mark.parametrize('code,body_code', [(401, 403), (403, 401)])
def test_telegram_http_auth_status_overrides_conflicting_error_body(app, settings, monkeypatch, code, body_code):
    def fail(*args, **kwargs):
        body = ('{"ok":false,"error_code":' + str(body_code) + '}').encode()
        raise HTTPError('https://synthetic.invalid', code, 'error', {}, BytesIO(body))
    monkeypatch.setattr('apps.bot.telegram_api.urlopen', fail)
    with pytest.raises(TelegramApiError) as exc:
        TelegramApi('synthetic', credential_observer=observer(app, settings)).call('getMe')
    assert exc.value.error_code == code
    assert item(app, settings)['status'] == ('authentication_rejected' if code == 401 else 'unknown')


def test_observation_does_not_checkout_main_pool(app, settings, monkeypatch):
    from time import monotonic
    o = observer(app, settings)
    def unavailable():
        raise AssertionError('main pool must not be used for observation')
    with monkeypatch.context() as patch:
        patch.setattr(app.state.database.engine,'connect',unavailable)
        start = monotonic()
        ticket = o.begin()
        assert ticket is not None
        o.finish(ticket,200,success=True)
        assert monotonic()-start < 1
    assert item(app,settings)['status'] == 'healthy'


def test_busy_observation_slots_skip_without_delaying_telegram(app, settings, monkeypatch):
    from time import monotonic
    from apps.credential_health import _OBSERVATION_SLOTS
    o = observer(app,settings)
    api = TelegramApi('synthetic',credential_observer=o)
    monkeypatch.setattr(api,'_call',lambda *args,**kwargs:{'message_id':9})
    assert _OBSERVATION_SLOTS.acquire(blocking=False)
    assert _OBSERVATION_SLOTS.acquire(blocking=False)
    try:
        start=monotonic()
        assert api.call('sendMessage') == {'message_id':9}
        assert monotonic()-start < .1
    finally:
        _OBSERVATION_SLOTS.release()
        _OBSERVATION_SLOTS.release()
    assert o.begin() is not None


def test_observation_connections_are_closed_and_connect_failure_is_best_effort(app,settings,monkeypatch):
    from sqlalchemy import event
    from sqlalchemy.pool import NullPool
    o=observer(app,settings)
    assert isinstance(o.engine.pool,NullPool)
    counts={'connect':0,'close':0}
    event.listen(o.engine,'connect',lambda *args:counts.__setitem__('connect',counts['connect']+1))
    event.listen(o.engine,'close',lambda *args:counts.__setitem__('close',counts['close']+1))
    o.finish(o.begin(),200,success=True)
    assert counts == {'connect':2,'close':2}
    monkeypatch.setattr(o.engine,'connect',lambda:(_ for _ in ()).throw(OSError('synthetic connect failure')))
    api=TelegramApi('synthetic',credential_observer=o)
    monkeypatch.setattr(api,'_call',lambda *args,**kwargs:{'message_id':10})
    assert api.call('sendMessage') == {'message_id':10}
