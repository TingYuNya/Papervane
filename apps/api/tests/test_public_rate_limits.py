"""Offline public failover, request budget and recovery across independent callers."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from email.utils import format_datetime
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from apps.api.app.db import PlatformPolicy, PublicProviderCooldown, XRequestDay
from apps.api.app.db.session import Database
from apps.api.tests.test_r_public_feeds import FEED, feed, row, stub
from apps.platform_policy import XRequestBudget
from apps.public_rate_limits import PublicRateLimits
from apps.x_api import XApiError
from apps.x_providers import _parse_retry_after, build_public_x_provider


@pytest.fixture
def store(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'cooldowns.sqlite'}")
    for model in (PlatformPolicy, XRequestDay, PublicProviderCooldown):
        model.__table__.create(database.engine)
    with database.session_factory.begin() as db:
        db.add(PlatformPolicy(id=1))
    try:
        yield database.session_factory
    finally:
        database.dispose()


def provider(store, now, **settings):
    config = SimpleNamespace(**{"x_collector_provider": "auto", "x_rss_url_template": FEED, **settings})
    budget = XRequestBudget(store, clock=lambda: datetime.fromtimestamp(now[0], UTC))
    result = build_public_x_provider(config, budget=budget)
    result._limits._clock = lambda: now[0]
    return result


@pytest.mark.parametrize("kind", ["fxtwitter", "rss"])
def test_single_provider_restarts_preserve_delay_and_use_no_backup(monkeypatch, store, kind):
    now = [1000]
    config = {"x_collector_provider": kind, "x_rss_url_template": FEED if kind == "rss" else None}
    calls = stub(monkeypatch, 429, feed(row()) if kind == "rss" else {"results": []})
    for elapsed in (0, 33):
        now[0] = 1000 + elapsed
        source = provider(store, now, **config)
        assert source.provider_name == kind and source.manages_rate_limits
        assert source.supports_pagination == (kind == "fxtwitter")
        with pytest.raises(XApiError) as error:
            source.fetch_user_posts("123", username="alice")
        assert error.value.retry_after == 34 - elapsed
        assert len(calls) == 1
    now[0] += 1
    page = provider(store, now, **config).fetch_user_posts("123", username="alice")
    assert not page.is_fallback and len(calls) == 2
    assert calls[0][0] == calls[1][0]
    with store() as db:
        assert db.scalar(select(XRequestDay.attempts)) == 2
        assert db.scalar(select(PublicProviderCooldown)) is None


def test_restart_honors_primary_cooldown_and_only_charges_real_http(monkeypatch, store):
    now = [1000]
    calls = []

    def response(request, *, timeout):
        host = urlsplit(request.full_url).hostname
        calls.append(host)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 429, "limited", {"Retry-After": "120"}, BytesIO())
        return BytesIO(feed(row()) if host == "feed.example" else b'{"results":[]}')

    monkeypatch.setattr("apps.x_providers.urlopen", response)
    source = provider(store, now)
    for elapsed in (0, 30, 60, 90):
        now[0] = 1000 + elapsed
        if elapsed == 60:
            store.kw["bind"].dispose()
            source = provider(store, now)
        page = source.fetch_user_posts("123", username="Alice", return_page=True)
        assert page.is_fallback and page.primary_retry_after == 120 - elapsed
        assert page[0].data["id"] == "100"
    assert calls == ["api.fxtwitter.com"] + ["feed.example"] * 4
    with store() as db:
        assert db.scalar(select(XRequestDay.attempts)) == 5
        state = db.scalars(select(PublicProviderCooldown)).one()
        assert len(state.scope) == 64 and state.until_ms == 1120000 and state.strikes == 1
    now[0] += 30
    page = source.fetch_user_posts("123", username="alice", return_page=True)
    assert not page.is_fallback and page.primary_retry_after is None
    assert len(calls) == 6 and calls[-1] == "api.fxtwitter.com"
    with store() as db:
        assert db.scalar(select(PublicProviderCooldown)) is None
        assert db.scalar(select(XRequestDay.attempts)) == 6


def test_json_limit_exponential_delays_across_restarts_and_success_resets(monkeypatch, store):
    now = [1000]
    delays = [30, 60, 120, 240, 300, 300]
    pairs = [{"code": 429}, feed(row())]
    calls = stub(monkeypatch, *(pairs * len(delays)), {"results": []}, *pairs)
    for delay in delays:
        source = provider(store, now)
        assert source.fetch_user_posts("123", username="alice").primary_retry_after == delay
        now[0] += delay
    assert not source.fetch_user_posts("123", username="alice").is_fallback
    assert source.fetch_user_posts("123", username="alice").primary_retry_after == 30
    assert len(calls) == len(delays) * 2 + 3


def test_separate_scope_for_accounts_operations_and_endpoints(monkeypatch, store):
    now = [1000]
    calls = stub(monkeypatch, 429, feed(row()), {"results": []}, 429, feed(row()), {"results": []}, feed(row()))
    source = provider(store, now)
    assert source.fetch_user_posts("123", username="alice").is_fallback
    assert not source.fetch_user_posts("456", username="bob").is_fallback
    assert source.lookup_user("Alice").id == "rss:alice"
    other = provider(store, now, fxtwitter_api_base_url="https://fx.example")
    assert not other.fetch_user_posts("123", username="alice").is_fallback
    assert source.fetch_user_posts("rss:alice").is_fallback
    assert len(calls) == 7


def test_earlier_backup_recovers_while_primary_stays_limited(store):
    now = [1000]
    source = provider(store, now)
    source.primary.fetch_user_posts = Mock(side_effect=XApiError(429, "rate_limited", "", 120))
    source.fallback.fetch_user_posts = Mock(side_effect=[XApiError(429, "rate_limited", "", 15), []])
    for remaining in (15, 5):
        now[0] = 1015 - remaining
        with pytest.raises(XApiError) as error:
            source.fetch_user_posts("123", username="alice")
        assert error.value.retry_after == remaining
    now[0] = 1015
    page = source.fetch_user_posts("123", username="alice")
    assert page.is_fallback and page.primary_retry_after == 105 and not page
    assert source.primary.fetch_user_posts.call_count == 1
    assert source.fallback.fetch_user_posts.call_count == 2


def test_local_limit_overrides_fallback_and_never_counts_as_upstream(monkeypatch, store):
    now = [1000]
    with store.begin() as db:
        db.get(PlatformPolicy, 1).x_daily_request_limit = 1
    calls = stub(monkeypatch, 429)
    source = provider(store, now)
    for name in ("alice", "alice", "bob"):
        with pytest.raises(XApiError, match="local_request_limit"):
            source.fetch_user_posts("123", username=name)
    assert len(calls) == 1
    with store() as db:
        assert db.scalars(select(PublicProviderCooldown)).one().strikes == 1
        assert db.scalar(select(XRequestDay.attempts)) == 1


def test_one_recovery_probe_no_database_lock_and_abandoned_lease_expires(store):
    now = [1000]
    started, release = Event(), Event()

    def call(read):
        limits = PublicRateLimits(store, clock=lambda: now[0])
        return limits.call("fx", "timeline", "alice", read)

    def slow():
        started.set()
        assert release.wait(10)
        return "late"

    with pytest.raises(XApiError):
        call(Mock(side_effect=XApiError(429, "rate_limited", "", 1)))
    now[0] += 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        worker = pool.submit(call, slow)
        try:
            assert started.wait(5)
            others = [pool.submit(call, lambda: "duplicate") for _ in range(3)]
            for other in others:
                with pytest.raises(XApiError) as error:
                    other.result(timeout=3)
                assert error.value.retry_after == 90
            now[0] += 90
            with pytest.raises(XApiError):
                call(Mock(side_effect=XApiError(429, "rate_limited", "", 120)))
        finally:
            release.set()
        assert worker.result() == "late"
    with pytest.raises(XApiError) as error:
        call(lambda: "unexpected")
    assert error.value.retry_after == 120
    now[0] += 120
    with pytest.raises(TimeoutError):
        call(Mock(side_effect=TimeoutError()))
    assert call(lambda: "ok") == "ok"


def test_invalid_cooldown_store_does_not_issue_network_requests(monkeypatch, store):
    PublicProviderCooldown.__table__.drop(store.kw["bind"])
    calls = stub(monkeypatch)
    with pytest.raises(XApiError, match="local_budget_unavailable"):
        provider(store, [1000]).lookup_user("alice")
    assert not calls


def test_retry_headers_choose_longer_valid_delay_and_cap_at_one_day(monkeypatch):
    monkeypatch.setattr("apps.x_providers.time.time", lambda: 1000.25)
    headers = {"Retry-After": "30", "x-rate-limit-reset": "1060", "x-rate-limit-remaining": "0"}
    assert _parse_retry_after(headers, 429) == 60
    headers["x-rate-limit-remaining"] = "1"
    assert _parse_retry_after(headers, 429) == 30
    assert _parse_retry_after({"Retry-After": "99999999"}, 429) == 86400
    assert _parse_retry_after({"Retry-After": "bad", "x-rate-limit-reset": "123"}, 429) is None
    future = format_datetime(datetime(2099, 1, 1, tzinfo=UTC))
    assert _parse_retry_after({"Retry-After": future}, 429) == 86400
