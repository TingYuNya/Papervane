"""Shared five-minute usage cache; network calls never hold a database transaction."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db.models import XUsageCache
from apps.x_api import XApiError
from apps.x_usage import parse_credit_usage, parse_tweet_usage

KINDS = ("credits", "tweets")
CACHE_SECONDS = 300
LEASE_SECONDS = 180


class XUsageService:
    def __init__(self, session_factory, settings, api_factory, *, clock=None):
        self.session_factory = session_factory
        self.settings = settings
        self.api_factory = api_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def configuration_status(self):
        if not self.settings.x_usage_enabled:
            return "disabled"
        return "ready" if self.settings.x_api_bearer_token else "missing_token"

    @staticmethod
    def _authorize(db, authenticate):
        user = authenticate(db)
        if not user.is_platform_admin:
            raise HTTPException(403, "当前账号没有平台运营权限")
        return user

    def snapshot(self, authenticate):
        with self.session_factory() as db:
            self._authorize(db, authenticate)
            rows = {row.kind: row for row in db.scalars(select(XUsageCache).where(XUsageCache.kind.in_(KINDS)))}
            return self._snapshot(rows)

    def _snapshot(self, rows):
        now = self.clock()
        items = {}
        for kind in KINDS:
            row = rows.get(kind)
            fetched = normalized_utc(row.fetched_at) if row and row.fetched_at else None
            refreshing = bool(row and row.claim_token and row.lease_until and normalized_utc(row.lease_until) > now)
            data = row.data if row else None
            error = row.error_code if row else None
            if row and row.claim_token and not refreshing:
                error = error or "refresh_interrupted"
            if data is not None:
                if self.configuration_status != "ready" or error or fetched is None or fetched + timedelta(seconds=CACHE_SECONDS) <= now:
                    status = "stale"
                else:
                    status = "partial" if data.get("partial") else "fresh"
            else:
                status = "refreshing" if refreshing else "error" if error else "never"
            items[kind] = dict(status=status, data=data, fetched_at=fetched, refreshing=refreshing, error_code=error,
                last_attempt_at=normalized_utc(row.last_attempt_at) if row and row.last_attempt_at else None,
                next_attempt_at=normalized_utc(row.next_attempt_at) if row and row.next_attempt_at else None)
        alerts = []
        tweet_threshold = self.settings.x_usage_tweet_warning_percent
        credit_threshold = self.settings.x_usage_credit_warning_usd
        for kind, threshold in (("tweets", tweet_threshold), ("credits", credit_threshold)):
            if threshold is None:
                continue
            item = items[kind]
            data = item["data"] or {}
            state = "unknown"
            if self.configuration_status == "ready" and item["status"] == "fresh":
                if kind == "tweets" and data.get("project_usage") is not None and data.get("project_cap") is not None and int(data["project_cap"]) > 0:
                    state = "warning" if int(data["project_usage"]) * 100 >= int(data["project_cap"]) * threshold else "ok"
                elif kind == "credits" and data.get("total_balance") is not None:
                    state = "warning" if Decimal(data["total_balance"]) <= credit_threshold else "ok"
            label = "官方项目帖子用量" if kind == "tweets" else "官方 USD 可用余额"
            messages = {"unknown": f"{label}尚无新鲜完整数据，无法判断阈值", "warning": f"{label}已触及配置的预警阈值", "ok": f"{label}未触及配置的预警阈值"}
            alerts.append(dict(code=f"{kind}_threshold", status=state, severity="warning" if state == "warning" else "info", message=messages[state]))
        return dict(enabled=self.settings.x_usage_enabled, configuration_status=self.configuration_status,
            refreshing=any(item["refreshing"] for item in items.values()), cache_seconds=CACHE_SECONDS,
            items=items, alerts=alerts, thresholds=dict(tweet_usage_percent=tweet_threshold,
                credit_balance_usd=str(credit_threshold) if credit_threshold is not None else None))

    def refresh(self, authenticate):
        if self.configuration_status != "ready":
            return self.snapshot(authenticate)
        claims = []
        now = self.clock()
        with self.session_factory() as db:
            dialect = db.bind.dialect.name
            if dialect == "postgresql":
                db.execute(text("SET LOCAL lock_timeout = '5s'"))
                insert = pg_insert
            elif dialect == "sqlite":
                insert = sqlite_insert
            else:
                raise HTTPException(503, "当前数据库不支持用量采样")
            for kind in KINDS:
                db.execute(insert(XUsageCache).values(kind=kind).on_conflict_do_nothing(index_elements=["kind"]))
                db.execute(update(XUsageCache).where(XUsageCache.kind == kind).values(kind=XUsageCache.kind))
            # Authenticate after the cache lock; sessions and platform rights may have changed while waiting.
            self._authorize(db, authenticate)
            for kind in KINDS:
                row = db.get(XUsageCache, kind, populate_existing=True)
                if row.next_attempt_at and normalized_utc(row.next_attempt_at) > now:
                    continue
                if row.lease_until and normalized_utc(row.lease_until) > now:
                    continue
                token = str(uuid4())
                row.claim_token, row.last_attempt_at = token, now
                row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
                row.next_attempt_at = now + timedelta(seconds=CACHE_SECONDS)
                claims.append((kind, token))
            db.commit()
        if claims:
            api = None
            for kind, token in claims:
                with self.session_factory() as db:
                    if db.bind.dialect.name == "postgresql":
                        db.execute(text("SET LOCAL lock_timeout = '5s'"))
                    current = db.execute(update(XUsageCache).where(XUsageCache.kind == kind,
                        XUsageCache.claim_token == token)
                        .values(kind=XUsageCache.kind))
                    if current.rowcount != 1:
                        continue
                    row = db.get(XUsageCache, kind, populate_existing=True)
                    if row.lease_until is None or normalized_utc(row.lease_until) <= self.clock():
                        continue
                    self._authorize(db, authenticate)
                    db.commit()
                data, error, retry = None, None, CACHE_SECONDS
                try:
                    if api is None:
                        api = self.api_factory()
                    data = parse_tweet_usage(api.get_tweet_usage()) if kind == "tweets" else parse_credit_usage(api.get_credit_usage())
                except XApiError as exc:
                    if exc.title in {"local_request_limit", "local_budget_unavailable"}:
                        error = exc.title
                    elif exc.status_code == 429:
                        error = "rate_limited"
                        retry = max(CACHE_SECONDS, min(exc.retry_after or CACHE_SECONDS, 86400))
                    elif exc.status_code in {401, 403}:
                        error = "access_denied"
                    elif exc.title in {"invalid_usage_response", "invalid_response"}:
                        error = "invalid_response"
                    else:
                        error = "request_failed"
                except Exception:
                    error = "request_failed"
                finished = self.clock()
                with self.session_factory() as db:
                    values = dict(claim_token=None, lease_until=None, error_code=error,
                                  next_attempt_at=finished + timedelta(seconds=retry))
                    if data is not None:
                        values.update(data=data, fetched_at=finished)
                    db.execute(update(XUsageCache).where(XUsageCache.kind == kind, XUsageCache.claim_token == token).values(**values))
                    db.commit()
        return self.snapshot(authenticate)
