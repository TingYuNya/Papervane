"""Passive credential observations. Recording failures never change network results."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from threading import BoundedSemaphore

from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db.models import ProviderCredentialState, WorkspaceXCredential

_OBSERVATION_SLOTS = BoundedSemaphore(2)
STALE_SECONDS = 900
AUTH_CODES = {'x_authentication_rejected': 'x', 'telegram_authentication_rejected': 'telegram'}


def fingerprint(provider, token):
    return sha256((provider + '\0' + token).encode()).hexdigest()


@dataclass(frozen=True)
class ObservationTicket:
    provider: str
    fingerprint: str
    sequence: int


def begin_observation(observer):
    try:
        return observer.begin() if observer is not None else None
    except Exception:
        return None


def finish_observation(observer, ticket, status=None, *, success=False):
    if observer is None or ticket is None:
        return
    try:
        observer.finish(ticket, status, success=success)
    except Exception:
        pass


class CredentialObserver:
    def __init__(self, session_factory, provider, token, *, clock=None, credential_fingerprint=None):
        self.session_factory = session_factory
        source = session_factory.kw['bind']
        connect_args = ({'timeout': 0, 'check_same_thread': False} if source.dialect.name == 'sqlite'
                        else {'connect_timeout': 2, 'options': '-c statement_timeout=500 -c lock_timeout=100'})
        # No idle connections or main-pool checkout; each observation closes its connection.
        memory = source.dialect.name == 'sqlite' and (source.url.database in (None, '', ':memory:') or source.url.query.get('mode') == 'memory')
        self.engine = None if memory else create_engine(source.url, poolclass=NullPool, connect_args=connect_args)
        self.provider = provider
        # Workspace credentials use the HMAC already stored with the encrypted token.
        self.fingerprint = credential_fingerprint or fingerprint(provider, token)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @contextmanager
    def _transaction(self):
        if self.engine is None or not _OBSERVATION_SLOTS.acquire(blocking=False):
            raise RuntimeError('credential observation busy')
        try:
            with self.engine.connect() as connection, self.session_factory(bind=connection) as db:
                try:
                    if connection.dialect.name == 'sqlite':
                        db.execute(text('BEGIN IMMEDIATE'))
                    yield db
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
        finally:
            _OBSERVATION_SLOTS.release()

    def begin(self):
        try:
            with self._transaction() as db:
                insert = sqlite_insert if db.bind.dialect.name == 'sqlite' else pg_insert
                db.execute(insert(ProviderCredentialState).values(provider=self.provider,
                    credential_fingerprint=self.fingerprint, request_sequence=0,
                    success_sequence=0, rejected_sequence=0, finished_sequence=0)
                    .on_conflict_do_nothing(index_elements=['provider', 'credential_fingerprint']))
                row = db.scalar(select(ProviderCredentialState).where(
                    ProviderCredentialState.provider == self.provider,
                    ProviderCredentialState.credential_fingerprint == self.fingerprint).with_for_update())
                row.request_sequence += 1
                ticket = ObservationTicket(self.provider, self.fingerprint, row.request_sequence)
            return ticket
        except Exception:
            return None

    def finish(self, ticket, status=None, *, success=False):
        if ticket is None:
            return
        try:
            with self._transaction() as db:
                row = db.scalar(select(ProviderCredentialState).where(
                    ProviderCredentialState.provider == ticket.provider,
                    ProviderCredentialState.credential_fingerprint == ticket.fingerprint).with_for_update())
                if row is None:
                    return
                now = self.clock()
                status = status if type(status) is int and 100 <= status <= 599 else None
                result = ('success' if success else 'authentication_rejected' if status == 401
                          else 'access_denied' if status == 403 else 'rate_limited' if status == 429 else 'unavailable')
                if success and ticket.sequence > row.success_sequence:
                    row.success_sequence, row.last_success_at = ticket.sequence, now
                if status == 401 and ticket.sequence > row.rejected_sequence:
                    row.rejected_sequence, row.rejected_at = ticket.sequence, now
                if ticket.sequence >= row.finished_sequence:
                    row.finished_sequence = ticket.sequence
                    row.last_result, row.http_status, row.observed_at = result, status, now
        except Exception:
            pass


def _status(row):
    if row and row.rejected_sequence > row.success_sequence:
        return 'authentication_rejected'
    if row and row.last_result == 'success':
        return 'healthy'
    return 'unknown'


def workspace_x_credential_status(db, workspace_id):
    """Internal only. The first field must never appear in a response or log."""
    current = db.scalar(select(WorkspaceXCredential.token_fingerprint).where(
        WorkspaceXCredential.workspace_id == workspace_id))
    if not current:
        return None, 'not_configured'
    return current, _status(db.get(ProviderCredentialState, ('x', current), populate_existing=True))


def credential_snapshot(db, settings, *, now=None):
    now = now or datetime.now(timezone.utc)
    items = []
    for provider, token in [('x', settings.x_api_bearer_token), ('telegram', settings.telegram_bot_token)]:
        row = db.get(ProviderCredentialState, (provider, fingerprint(provider, token))) if token else None
        observed = normalized_utc(row.observed_at) if row and row.observed_at else None
        status = _status(row) if token else 'not_configured'
        items.append(dict(provider=provider, status=status,
            last_result=row.last_result if row else None, http_status=row.http_status if row else None,
            observed_at=observed, last_success_at=normalized_utc(row.last_success_at) if row and row.last_success_at else None,
            rejected_at=normalized_utc(row.rejected_at) if row and row.rejected_at else None,
            observation_status='never' if observed is None else 'fresh' if 0 <= (now - observed).total_seconds() < STALE_SECONDS else 'stale'))
    return dict(items=items, observation='passive', stale_after_seconds=STALE_SECONDS)
