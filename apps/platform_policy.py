"""Persistent platform limits; reservations commit before any X network operation."""
from datetime import datetime, timezone

from sqlalchemy import func, select, text, update

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db.models import PlatformPolicy, Subscription, SubscriptionStatus, XRequestDay


class PolicyUnavailable(RuntimeError):
    pass


class RequestLimitReached(RuntimeError):
    pass


def lock_policy(db):
    if db.bind.dialect.name == 'postgresql':
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
    result = db.execute(update(PlatformPolicy).where(PlatformPolicy.id == 1).values(version=PlatformPolicy.version))
    if result.rowcount != 1:
        raise PolicyUnavailable('platform_policy_missing')
    return db.get(PlatformPolicy, 1, populate_existing=True)


def active_count(db):
    return db.scalar(select(func.count()).select_from(Subscription).where(Subscription.status == SubscriptionStatus.active))


def policy_snapshot(db, policy, *, now=None):
    day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    row = db.get(XRequestDay, day)
    attempts = row.attempts if row else 0
    return dict(version=policy.version, active_subscription_limit=policy.active_subscription_limit,
                x_daily_request_limit=policy.x_daily_request_limit, active_subscriptions=active_count(db),
                updated_at=normalized_utc(policy.updated_at) if policy.updated_at else None, x_requests=dict(date=day, attempts=attempts,
                remaining=max(0, policy.x_daily_request_limit-attempts) if policy.x_daily_request_limit else None, status='ok'))


class XRequestBudget:
    def __init__(self, session_factory, *, clock=None):
        self.session_factory = session_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def reserve(self):
        try:
            with self.session_factory() as db:
                policy = lock_policy(db)
                day = self.clock().astimezone(timezone.utc).date().isoformat()
                row = db.get(XRequestDay, day)
                attempts = row.attempts if row else 0
                if policy.x_daily_request_limit and attempts >= policy.x_daily_request_limit:
                    raise RequestLimitReached('local_request_limit')
                if row:
                    row.attempts += 1
                else:
                    db.add(XRequestDay(day=day, attempts=1))
                db.commit()
        except RequestLimitReached:
            raise
        except Exception as exc:
            raise PolicyUnavailable('local_budget_unavailable') from exc

    def check_stream(self):
        try:
            with self.session_factory() as db:
                policy = db.get(PlatformPolicy, 1)
                if policy is None:
                    raise PolicyUnavailable('platform_policy_missing')
                day = self.clock().astimezone(timezone.utc).date().isoformat()
                row = db.get(XRequestDay, day)
                if policy.x_daily_request_limit and row and row.attempts >= policy.x_daily_request_limit:
                    raise RequestLimitReached('local_request_limit')
        except (RequestLimitReached, PolicyUnavailable):
            raise
        except Exception as exc:
            raise PolicyUnavailable('local_budget_unavailable') from exc
