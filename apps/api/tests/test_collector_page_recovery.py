"""Offline recovery of a public timeline whose older page cannot be read."""
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DeliveryTask,
    WorkspaceXCredential,
    WorkspaceXSource,
    XPost,
    XSource,
)
from apps.api.tests import test_s_collector
from apps.api.tests.test_collector_bootstrap import post
from apps.collector.service import CollectorService
from apps.public_rate_limits import PublicRateLimits
from apps.x_api import XApiError, XPostPage
from apps.x_providers import FallbackXProvider

pipeline_fixture = test_s_collector.pipeline


@pytest.fixture
def timeline(pipeline_fixture):
    factory, workspace, _, source = pipeline_fixture
    with factory() as db:
        db.scalar(select(WorkspaceXSource)).last_seen_post_id = "100"
        db.get(XSource, source["id"]).last_seen_post_id = "100"
        db.commit()

    def page(*ids, **kwargs):
        return XPostPage([post(source, str(i), 12) for i in ids], **kwargs)

    def state():
        with factory() as db:
            link = db.scalar(select(WorkspaceXSource))
            assert db.get(XSource, source["id"]).last_seen_post_id == link.last_seen_post_id
            tasks = sorted(int(i) for i in db.scalars(select(XPost.x_post_id).join(DeliveryTask)))
            return link.last_seen_post_id, link.collection_issue, tasks

    api = Mock(supports_stream=False, supports_pagination=True, manages_rate_limits=False)
    return factory, workspace, api, page, state


def tokens(api):
    return [call.kwargs["pagination_token"] for call in api.fetch_user_posts.call_args_list]


@pytest.mark.parametrize("fallback", [True, False])
def test_independent_head_cannot_finish_or_replace_the_older_scan(timeline, fallback, caplog):
    factory, _, api, page, state = timeline
    api.fetch_user_posts.side_effect = [
        page(103, next_token="old-private"),
        XApiError(503, "http_error", ""),
        page(105, next_token="unrelated-private", is_fallback=fallback),
        page(101, 102),
        page(104, 105),
    ]
    service = CollectorService(factory, api, compensation_max_pages=1)
    service.poll_sources()
    service.poll_sources()
    assert state() == ("100", "source_unavailable", [103])
    assert service.poll_sources() == 1
    assert state() == ("100", "backfill", [103, 105])
    assert service.poll_sources() == 2
    assert state() == ("103", None, [101, 102, 103, 105])
    assert service.poll_sources() == 1
    assert state() == ("105", None, [101, 102, 103, 104, 105])
    assert tokens(api) == [None, "old-private", None, "old-private", None]
    assert [c.kwargs["since_id"] for c in api.fetch_user_posts.call_args_list] == ["100"] * 4 + ["103"]
    assert "old-private" not in caplog.text and "unrelated-private" not in caplog.text


def test_repeated_page_timeouts_restart_from_last_confirmed_position(timeline):
    factory, _, api, page, state = timeline
    api.fetch_user_posts.side_effect = [
        page(103, next_token="expired"), TimeoutError(),
        page(105), TimeoutError(),
        page(105, 104, 103, next_token="fresh"), page(101, 102),
    ]
    service = CollectorService(factory, api)
    service.poll_sources()
    assert state() == ("100", "source_unavailable", [103])
    service.poll_sources()
    assert state() == ("100", "backfill", [103, 105])
    service.poll_sources()
    assert state() == ("100", "source_unavailable", [103, 105])
    service.poll_sources()
    assert tokens(api) == [None, "expired", None, "expired", None, "fresh"]
    assert state() == ("105", None, [101, 102, 103, 104, 105])


@pytest.mark.parametrize("title", ["local_request_limit", "local_budget_unavailable"])
def test_local_budget_halt_never_triggers_an_extra_head(timeline, title):
    factory, _, api, page, state = timeline
    api.manages_rate_limits = True
    api.fetch_user_posts.side_effect = [
        page(103, next_token="older"), XApiError(429, title, ""), page(101, 102),
    ]
    service = CollectorService(factory, api)
    assert not service.run_once().poll_completed
    assert tokens(api) == [None, "older"]
    assert state()[0] == "100"
    assert service.poll_sources() == 2
    assert tokens(api) == [None, "older", "older"]
    assert state() == ("103", None, [101, 102, 103])


def test_managed_rate_limit_still_admits_only_one_head_each_round(timeline):
    factory, _, api, page, state = timeline
    now = [0]
    backup = Mock(provider_name="rss")
    backup.fetch_user_posts.return_value = page(105)
    api.fetch_user_posts.side_effect = [
        page(103, next_token="older"), XApiError(429, "rate_limited", "", retry_after=60),
        page(106, next_token="ignored"),
        page(101, 102),
    ]
    provider = FallbackXProvider(api, backup, rate_limits=PublicRateLimits(factory, clock=lambda: now[0]))
    service = CollectorService(factory, provider)
    service.poll_sources()
    backup.fetch_user_posts.assert_not_called()
    now[0] += 30
    service.poll_sources()
    assert tokens(api) == [None, "older"]
    backup.fetch_user_posts.assert_called_once()
    assert "pagination_token" not in backup.fetch_user_posts.call_args.kwargs
    assert state() == ("100", "rate_limited", [103, 105])
    now[0] += 30
    service.poll_sources()
    assert state() == ("100", "backfill", [103, 105, 106])
    service.poll_sources()
    assert tokens(api) == [None, "older", None, "older"]
    assert state() == ("103", None, [101, 102, 103, 105, 106])


def test_failed_independent_head_does_not_discard_the_previous_chain(timeline):
    factory, _, api, page, state = timeline
    api.fetch_user_posts.side_effect = [
        page(103, next_token="older"), TimeoutError(), XApiError(404, "not_found", ""),
        page(101, 102),
    ]
    service = CollectorService(factory, api)
    service.poll_sources()
    service.poll_sources()
    assert state() == ("100", "source_unavailable", [103])
    service.poll_sources()
    assert tokens(api) == [None, "older", None, "older"]
    assert state() == ("103", None, [101, 102, 103])


def test_direct_primary_respects_retry_after_before_recovering_the_head(timeline):
    factory, _, api, page, state = timeline
    now = [0]
    api.fetch_user_posts.side_effect = [
        page(103, next_token="older"), XApiError(429, "rate_limited", "", retry_after=60),
        page(105), page(101, 102),
    ]
    service = CollectorService(factory, api, clock=lambda: now[0])
    service.poll_sources()
    now[0] = 59
    service.poll_sources()
    assert tokens(api) == [None, "older"]
    assert state() == ("100", "rate_limited", [103])
    now[0] = 60
    service.poll_sources()
    assert state() == ("100", "backfill", [103, 105])
    service.poll_sources()
    assert tokens(api) == [None, "older", None, "older"]
    assert state() == ("103", None, [101, 102, 103, 105])


def test_invalid_token_restarts_without_committing_fallback_or_empty_page(timeline):
    factory, _, api, page, state = timeline
    api.fetch_user_posts.side_effect = [
        page(103, next_token="expired"), XApiError(400, "http_error", ""),
        page(105, is_fallback=True), page(is_fallback=True),
        page(101, 102, 103, 104, 105),
    ]
    service = CollectorService(factory, api)
    service.poll_sources()
    for _ in range(2):
        assert not service.run_once().poll_completed
        assert state() == ("100", "history_gap", [103, 105])
    service.poll_sources()
    assert tokens(api) == [None, "expired", None, None, None]
    assert state() == ("105", None, [101, 102, 103, 104, 105])


def test_changed_public_route_cannot_receive_an_inflight_head(timeline):
    factory, workspace, api, page, state = timeline
    excluded = set()
    api.fetch_user_posts.side_effect = [page(103, next_token="older"), TimeoutError()]
    service = CollectorService(factory, api, excluded_workspaces_provider=lambda db: excluded)
    service.poll_sources()

    def remove_access(*args, **kwargs):
        excluded.add(workspace)
        return page(105)

    api.fetch_user_posts.side_effect = remove_access
    service.poll_sources()
    assert tokens(api) == [None, "older", None]
    assert state() == ("100", "source_unavailable", [103])


@pytest.mark.parametrize("legacy", [False, True])
def test_replaced_credential_with_same_fingerprint_cannot_poll(timeline, legacy):
    factory, workspace, api, _, state = timeline
    with factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace, encrypted_token="fixture",
                                    token_fingerprint="same", epoch="prior"))
        db.commit()
    service = CollectorService(factory, api, workspace_id=workspace,
                               credential_fingerprint="same", credential_epoch=None if legacy else "prior")
    with factory() as db:
        db.get(WorkspaceXCredential, workspace).epoch = "renewed"
        db.commit()
    assert service.poll_sources() == 0
    api.fetch_user_posts.assert_not_called()
    assert state() == ("100", None, [])
