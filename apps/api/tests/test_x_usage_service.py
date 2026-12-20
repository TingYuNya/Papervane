from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from contextlib import contextmanager
from threading import Event
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text

from apps.api.app.db.models import TelegramUser, XUsageCache, XRequestDay
from apps.api.tests.test_x_usage import tweets
from apps.x_api import XApi, XApiError
from apps.x_usage_service import XUsageService
from apps.platform_policy import XRequestBudget


class FakeUsageApi:
    def __init__(self):
        self.calls = []
        self.failure = None
    def get_tweet_usage(self):
        self.calls.append('tweets')
        if self.failure:
            raise self.failure
        return tweets()
    def get_credit_usage(self):
        self.calls.append('credits')
        return {'data': {'total_balance': Decimal('2.31'), 'prepaid_balance': Decimal('-0.12'),
                         'free_balance': Decimal('2.43'), 'free_grants': []}}


def setup(client, app, settings):
    from apps.api.tests.test_workspace_resources import login
    result = login(client, settings, 18901)
    user_id = result['user']['id']
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, user_id).is_platform_admin = True
        db.commit()
    settings.x_usage_enabled = True
    settings.x_api_bearer_token = 'synthetic'
    api = FakeUsageApi(); app.state.x_usage_api = api
    return user_id, api


def make_service(app, settings, user_id, api, now):
    service = XUsageService(app.state.database.session_factory, settings, lambda: api, clock=lambda: now[0])
    def auth(db):
        return db.get(TelegramUser, user_id, populate_existing=True)
    return service, auth


def test_routes_auth_origin_and_reads_never_fetch(client, app, settings):
    assert client.get('/api/v1/admin/x-usage').status_code == 401
    client.post('/api/v1/auth/demo')
    assert client.get('/api/v1/admin/x-usage').status_code == 403
    _, api = setup(client, app, settings)
    response = client.get('/api/v1/admin/x-usage')
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.json()['items']['tweets']['status'] == 'never' and not api.calls
    assert client.post('/api/v1/admin/x-usage/refresh', headers={'Origin': 'https://evil.invalid'}).status_code == 403
    fresh = client.post('/api/v1/admin/x-usage/refresh').json()
    assert fresh['items']['tweets']['status'] == 'fresh'
    assert fresh['items']['credits']['data']['prepaid_balance'] == '-0.12'
    assert len(api.calls) == 2
    for _ in range(3):
        assert client.post('/api/v1/admin/x-usage/refresh').status_code == 200
    assert len(api.calls) == 2


@pytest.mark.parametrize('enabled,token,status', [(False, 'synthetic', 'disabled'), (True, '', 'missing_token')])
def test_unconfigured_does_not_construct_usage_client(client, app, settings, enabled, token, status):
    user_id, api = setup(client, app, settings)
    settings.x_usage_enabled, settings.x_api_bearer_token = enabled, token
    def forbidden():
        raise AssertionError('must not construct client')
    service = XUsageService(app.state.database.session_factory, settings, forbidden)
    response = service.refresh(lambda db: db.get(TelegramUser, user_id))
    assert response['configuration_status'] == status and not api.calls


def test_failure_keeps_old_data_and_independent_credits_with_429_backoff(client, app, settings):
    user_id, api = setup(client, app, settings)
    now = [datetime(2026,10,16,tzinfo=timezone.utc)]
    service, auth = make_service(app, settings, user_id, api, now)
    service.refresh(auth)
    now[0] += timedelta(seconds=301)
    api.failure = XApiError(429, 'raw-secret', 'never expose this', 900)
    snapshot = service.refresh(auth)
    assert snapshot['items']['tweets']['status'] == 'stale'
    assert snapshot['items']['tweets']['data']['project_usage'] == '42'
    assert snapshot['items']['tweets']['error_code'] == 'rate_limited'
    assert snapshot['items']['tweets']['next_attempt_at'] == now[0]+timedelta(seconds=900)
    assert snapshot['items']['credits']['status'] == 'fresh'
    assert 'raw-secret' not in str(snapshot) and 'never expose' not in str(snapshot)
    now[0] += timedelta(seconds=301)
    service.refresh(auth)
    assert api.calls.count('tweets') == 2 and api.calls.count('credits') == 3


def test_partial_and_stale_thresholds_remain_unknown(client, app, settings):
    user_id, api = setup(client, app, settings)
    settings.x_usage_tweet_warning_percent = 40
    settings.x_usage_credit_warning_usd = Decimal('3')
    now = [datetime(2026,10,16,tzinfo=timezone.utc)]
    service, auth = make_service(app, settings, user_id, api, now)
    assert all(a['status'] == 'warning' for a in service.refresh(auth)['alerts'])
    now[0] += timedelta(seconds=301)
    assert all(a['status'] == 'unknown' for a in service.snapshot(auth)['alerts'])
    api.get_tweet_usage = lambda: {'data': {'project_id': 'p', 'project_usage':'42'}}
    response = service.refresh(auth)
    assert response['items']['tweets']['status'] == 'partial'
    assert next(a for a in response['alerts'] if a['code'] == 'tweets_threshold')['status'] == 'unknown'


def test_sqlite_shared_claim_prevents_second_refresh_and_held_transaction(client, app, settings):
    user_id, api = setup(client, app, settings)
    now = [datetime(2026,10,16,tzinfo=timezone.utc)]
    service, auth = make_service(app, settings, user_id, api, now)
    entered, release = Event(), Event()
    original = api.get_credit_usage
    def waiting():
        entered.set()
        assert release.wait(10)
        return original()
    api.get_credit_usage = waiting
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(service.refresh, auth)
        assert entered.wait(5)
        second = pool.submit(service.refresh, auth).result(timeout=5)
        assert second['refreshing']
        # An unrelated write succeeds while the HTTP substitute is blocked.
        with app.state.database.session_factory() as db:
            db.get(TelegramUser, user_id).first_name = 'changed'; db.commit()
        release.set()
        assert first.result(timeout=5)['items']['tweets']['status'] == 'fresh'
    assert len(api.calls) == 2


def test_db_failure_and_revocation_prevent_network(client, app, settings):
    user_id, api = setup(client, app, settings)
    with app.state.database.session_factory() as db:
        db.get(TelegramUser, user_id).is_platform_admin = False; db.commit()
    assert client.post('/api/v1/admin/x-usage/refresh').status_code == 403
    assert not api.calls
    with app.state.database.engine.begin() as conn:
        conn.execute(text('DROP TABLE x_usage_cache'))
    assert client.post('/api/v1/admin/x-usage/refresh').status_code == 503
    assert not api.calls


def test_expired_lease_recovery_fences_late_result(client, app, settings):
    user_id, api = setup(client, app, settings)
    now = [datetime(2026,10,16,tzinfo=timezone.utc)]
    service, auth = make_service(app, settings, user_id, api, now)
    with app.state.database.session_factory() as db:
        db.add(XUsageCache(kind='tweets', claim_token='dead', lease_until=now[0]-timedelta(seconds=1),
                           next_attempt_at=now[0]-timedelta(seconds=1)))
        db.commit()
    assert service.snapshot(auth)['items']['tweets']['error_code'] == 'refresh_interrupted'
    assert service.refresh(auth)['items']['tweets']['status'] == 'fresh'


def test_usage_requests_use_budget_and_decimal_transport(app, monkeypatch):
    calls=[]
    @contextmanager
    def open_fake(request, timeout):
        calls.append(request.full_url)
        if 'credits' in request.full_url:
            yield BytesIO(b'{"data":{"total_balance":0.123456789012345678,"prepaid_balance":0,"free_balance":0,"free_grants":[]}}')
        else:
            yield BytesIO(b'{"data":{}}')
    monkeypatch.setattr('apps.x_api.urlopen',open_fake)
    api = XApi('synthetic', budget=XRequestBudget(app.state.database.session_factory))
    assert api.get_credit_usage()['data']['total_balance'] == Decimal('0.123456789012345678')
    api.get_tweet_usage()
    with app.state.database.session_factory() as db:
        assert db.scalar(select(XRequestDay.attempts)) == 2
    assert len(calls) == 2


def test_factory_failure_is_safe_and_clears_claims(client, app, settings):
    user_id, _ = setup(client, app, settings)
    def fail():
        raise RuntimeError('synthetic bearer secret')
    service = XUsageService(app.state.database.session_factory, settings, fail)
    snapshot = service.refresh(lambda db:db.get(TelegramUser,user_id))
    assert all(item['status']=='error' and item['error_code']=='request_failed' and not item['refreshing'] for item in snapshot['items'].values())
    assert 'secret' not in str(snapshot)


def test_disabled_cache_cannot_look_fresh(client, app, settings):
    user_id, api = setup(client, app, settings)
    now=[datetime(2026,10,16,tzinfo=timezone.utc)]
    service,auth=make_service(app,settings,user_id,api,now)
    service.refresh(auth)
    settings.x_usage_enabled=False
    snapshot=service.snapshot(auth)
    assert all(item['status']=='stale' and item['data'] is not None for item in snapshot['items'].values())
    service.refresh(auth)
    assert len(api.calls)==2


def test_bad_schema_after_success_retains_old_good_value(client, app, settings):
    user_id, api=setup(client, app, settings)
    now=[datetime(2026,10,16,tzinfo=timezone.utc)]
    service,auth=make_service(app,settings,user_id,api,now)
    service.refresh(auth); now[0]+=timedelta(minutes=6)
    api.get_tweet_usage=lambda:{'data':{'project_usage':True},'errors':[{'detail':'secret'}]}
    snapshot=service.refresh(auth)
    assert snapshot['items']['tweets']['data']['project_usage']=='42'
    assert snapshot['items']['tweets']['status']=='stale'
    assert snapshot['items']['tweets']['error_code']=='invalid_response'


def test_usage_threshold_configuration_handles_compose_empty_fields():
    from apps.api.app.config import Settings
    value=Settings(_env_file=None,x_usage_tweet_warning_percent='',x_usage_credit_warning_usd='')
    assert value.x_usage_tweet_warning_percent is None and value.x_usage_credit_warning_usd is None
    from pydantic import ValidationError
    for changes in ({'x_usage_tweet_warning_percent':101},{'x_usage_credit_warning_usd':'NaN'},{'x_usage_credit_warning_usd':'-1'}):
        with pytest.raises(ValidationError):Settings(_env_file=None,**changes)


@pytest.mark.parametrize('change', ['expired', 'new_claim'])
def test_second_request_is_not_sent_after_lease_expiry_or_takeover(client, app, settings, change):
    user_id, api=setup(client,app,settings)
    now=[datetime(2026,10,16,tzinfo=timezone.utc)]
    service,auth=make_service(app,settings,user_id,api,now)
    original=api.get_credit_usage
    def first_request():
        result=original()
        if change=='expired':
            now[0]+=timedelta(minutes=6)
        else:
            with app.state.database.session_factory() as db:
                row=db.get(XUsageCache,'tweets');row.claim_token='new-process'
                row.lease_until=now[0]+timedelta(minutes=3);db.commit()
        return result
    api.get_credit_usage=first_request
    snapshot=service.refresh(auth)
    assert api.calls==['credits']
    assert snapshot['items']['tweets']['data'] is None


def test_session_revocation_during_first_request_stops_second_request(client, app, settings):
    from apps.api.app.db.models import WebSession, utc_now
    _,api=setup(client,app,settings)
    original=api.get_credit_usage
    def first_request():
        result=original()
        with app.state.database.session_factory() as db:
            for session in db.scalars(select(WebSession)):
                session.revoked_at=utc_now()
            db.commit()
        return result
    api.get_credit_usage=first_request
    assert client.post('/api/v1/admin/x-usage/refresh').status_code==401
    assert api.calls==['credits']
