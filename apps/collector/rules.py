from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from apps.api.app.auth.service import formal_workspace
from apps.api.app.db import (
    Subscription,
    SubscriptionStatus,
    Workspace,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XSource,
    XSourceStatus,
)
from apps.route_limits import limited_ids
from apps.runtime_guard import deadline, log_skip, run_bounded
from apps.x_api import XApi, XApiError, XStreamRule

RULE_TAG_PREFIX = "relaydesk:x-source:"


@dataclass(frozen=True)
class StreamRuleSyncResult:
    desired: int
    created: int
    deleted: int
    adopted: int


def stream_rule_tag(source_id: str, workspace_id: str | None = None) -> str:
    prefix = f"relaydesk:workspace:{workspace_id}:x-source:" if workspace_id else RULE_TAG_PREFIX
    return f"{prefix}{source_id}"


def stream_rule_value(username: str) -> str:
    return f"from:{username}"


def source_id_from_tag(tag: str | None, workspace_id: str | None = None) -> str | None:
    prefix = f"relaydesk:workspace:{workspace_id}:x-source:" if workspace_id else RULE_TAG_PREFIX
    if not isinstance(tag, str) or not tag.startswith(prefix):
        return None
    source_id = tag.removeprefix(prefix)
    return source_id if re.fullmatch(r"[A-Za-z0-9_-]{1,36}", source_id) else None


class StreamRuleSynchronizer:
    def __init__(
        self, api: XApi, workspace_id: str | None = None, *,
        accept: Callable[[Session], bool] | None = None,
        timeout_seconds: float = 75,
        logger: logging.Logger | None = None,
    ) -> None:
        self._api = api
        self._workspace_id = workspace_id
        self._accept = accept
        self._timeout = timeout_seconds
        self._logger = logger or logging.getLogger("x-collector")

    def _desired(self, db: Session) -> dict[str, tuple[str, str]]:
        # Include the link identity so a re-follow cannot inherit old results.
        key = WorkspaceXSource.id if self._workspace_id else XSource.id
        rows = db.execute(
            select(XSource.id, XSource.username, key, Subscription.id).select_from(XSource)
            .join(Subscription, Subscription.x_source_id == XSource.id)
            .join(WorkspaceXSource, and_(
                WorkspaceXSource.workspace_id == Subscription.workspace_id,
                WorkspaceXSource.x_source_id == Subscription.x_source_id,
            ))
            .where(
                XSource.status == XSourceStatus.active,
                XSource.x_user_id.is_not(None),
                ~XSource.x_user_id.like("rss:%"),
                *([Subscription.workspace_id == self._workspace_id] if self._workspace_id else []),
                Subscription.status == SubscriptionStatus.active,
                Subscription.workspace_id.in_(select(Workspace.id).where(formal_workspace())),
                WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            ).distinct().order_by(XSource.id)
        ).all()
        limited = limited_ids(db, (row[3] for row in rows))
        return {source_id: (username, link_id) for source_id, username, link_id, rule in rows
                if rule not in limited and re.fullmatch(r"[A-Za-z0-9_]{1,15}", username)}

    def _current(self, db, snapshot, *, writing=False):
        try:
            if (self._accept is None or self._accept(db)) and snapshot == self._desired(db):
                return True
            log_skip(self._logger, "collector.rules", "stale_snapshot")
            return False
        finally:
            if not writing:
                db.rollback()

    def _add_rules(self, db, desired, missing) -> list[XStreamRule]:
        if not missing or not self._current(db, desired):
            return []
        try:
            with deadline(self._timeout):
                return self._api.add_stream_rules(missing)
        except XApiError as exc:
            if exc.status_code != 400:
                raise
        # A batch rejection may still include successful additions. Check
        # remote state before retrying individual rules to avoid duplicates.
        existing = run_bounded(self._api.list_stream_rules, self._timeout)
        recovered = {(rule.tag, rule.value): rule for rule in existing}
        added = []
        for item in missing:
            key = item["tag"], item["value"]
            if key in recovered:
                added.append(recovered[key])
                continue
            if len(missing) > 1:
                if not self._current(db, desired):
                    break
                try:
                    with deadline(self._timeout):
                        added.extend(self._api.add_stream_rules([item]))
                    continue
                except XApiError as exc:
                    if exc.status_code != 400:
                        raise
            log_skip(self._logger, "collector.rules", "rule_rejected",
                     source_id=source_id_from_tag(item["tag"], self._workspace_id))
        return added

    def sync(self, db: Session) -> StreamRuleSyncResult:
        if self._accept is not None and not self._accept(db):
            db.rollback()
            return StreamRuleSyncResult(0, 0, 0, 0)
        desired = self._desired(db)
        db.rollback()
        existing_rules = run_bounded(self._api.list_stream_rules, self._timeout)
        kept: dict[str, XStreamRule] = {}
        delete_ids: list[str] = []
        for rule in existing_rules:
            source_id = source_id_from_tag(rule.tag, self._workspace_id)
            if source_id is None:
                continue
            if (source_id in desired and source_id not in kept
                    and rule.value == stream_rule_value(desired[source_id][0])):
                kept[source_id] = rule
            elif source_id not in kept or rule.id != kept[source_id].id:
                delete_ids.append(rule.id)

        if delete_ids:
            if not self._current(db, desired):
                return StreamRuleSyncResult(0, 0, 0, 0)
            with deadline(self._timeout):
                self._api.delete_stream_rules(delete_ids)

        missing = [{"value": stream_rule_value(username), "tag": stream_rule_tag(source_id, self._workspace_id)}
                   for source_id, (username, _) in desired.items() if source_id not in kept]
        created = self._add_rules(db, desired, missing)
        if not self._current(db, desired, writing=True):
            db.rollback()
            return StreamRuleSyncResult(0, 0, len(delete_ids), 0)
        created_by_tag = {(rule.tag, rule.value): rule for rule in created}
        adopted = 0
        active = 0
        for source_id, (username, key) in desired.items():
            rule = kept.get(source_id) or created_by_tag.get(
                (stream_rule_tag(source_id, self._workspace_id), stream_rule_value(username))
            )
            state = db.get(WorkspaceXSource if self._workspace_id else XSource, key, populate_existing=True)
            if state is None:
                continue
            if rule is None:
                state.stream_rule_id = None
                log_skip(self._logger, "collector.rules", "rule_missing", source_id=source_id)
                continue
            if state.stream_rule_id != rule.id and source_id in kept:
                adopted += 1
            state.stream_rule_id = rule.id
            active += 1

        if self._workspace_id:
            stale = db.scalars(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == self._workspace_id,
                WorkspaceXSource.x_source_id.notin_(list(desired))))
        else:
            stale = db.scalars(select(XSource).where(XSource.id.notin_(list(desired))))
        for state in stale:
            state.stream_rule_id = None

        db.commit()
        return StreamRuleSyncResult(
            desired=active,
            created=len(created),
            deleted=len(delete_ids),
            adopted=adopted,
        )
