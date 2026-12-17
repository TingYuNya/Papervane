from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from apps.api.app.db import (
    Subscription,
    SubscriptionStatus,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XSource,
    XSourceStatus,
)
from apps.x_api import XApi, XStreamRule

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
    if not tag or not tag.startswith(prefix):
        return None
    source_id = tag.removeprefix(prefix)
    return source_id or None


class StreamRuleSynchronizer:
    def __init__(self, api: XApi, workspace_id: str | None = None) -> None:
        self._api = api
        self._workspace_id = workspace_id

    def sync(self, db: Session) -> StreamRuleSyncResult:
        desired_sources = list(
            db.scalars(
                select(XSource)
                .join(Subscription, Subscription.x_source_id == XSource.id)
                .join(
                    WorkspaceXSource,
                    and_(
                        WorkspaceXSource.workspace_id == Subscription.workspace_id,
                        WorkspaceXSource.x_source_id == Subscription.x_source_id,
                    ),
                )
                .where(
                    XSource.status == XSourceStatus.active,
                    *([Subscription.workspace_id == self._workspace_id] if self._workspace_id else []),
                    Subscription.status == SubscriptionStatus.active,
                    WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                )
                .distinct()
                .order_by(XSource.id)
            )
        )
        for source in desired_sources:
            db.expunge(source)
        db.rollback()
        desired_by_id = {source.id: source for source in desired_sources}
        existing_rules = self._api.list_stream_rules()
        managed_by_source: dict[str, list[XStreamRule]] = {}
        for rule in existing_rules:
            source_id = source_id_from_tag(rule.tag, self._workspace_id)
            if source_id is not None:
                managed_by_source.setdefault(source_id, []).append(rule)

        kept_rules: dict[str, XStreamRule] = {}
        delete_ids: list[str] = []
        for source_id, rules in managed_by_source.items():
            source = desired_by_id.get(source_id)
            expected_value = stream_rule_value(source.username) if source is not None else None
            matching = [rule for rule in rules if rule.value == expected_value and rule.tag == stream_rule_tag(source_id, self._workspace_id)]
            if matching:
                kept_rules[source_id] = matching[0]
                delete_ids.extend(rule.id for rule in rules if rule.id != matching[0].id)
            else:
                delete_ids.extend(rule.id for rule in rules)

        if delete_ids:
            self._api.delete_stream_rules(delete_ids)

        missing_sources = [source for source in desired_sources if source.id not in kept_rules]
        created_rules = self._api.add_stream_rules(
            [
                {"value": stream_rule_value(source.username), "tag": stream_rule_tag(source.id, self._workspace_id)}
                for source in missing_sources
            ]
        )
        created_by_tag = {rule.tag: rule for rule in created_rules}
        if len(created_by_tag) != len(missing_sources):
            raise RuntimeError("X API 未返回全部新增流规则")

        adopted = 0
        for source in desired_sources:
            rule = kept_rules.get(source.id) or created_by_tag.get(stream_rule_tag(source.id, self._workspace_id))
            if rule is None:
                raise RuntimeError(f"X 来源 {source.id} 缺少流规则")
            current = db.get(XSource, source.id)
            if self._workspace_id:
                state = db.scalar(select(WorkspaceXSource).where(
                    WorkspaceXSource.workspace_id == self._workspace_id,
                    WorkspaceXSource.x_source_id == source.id))
            else:
                state = current
            if state is not None and current is not None and current.username == source.username:
                if state.stream_rule_id != rule.id and source.id in kept_rules:
                    adopted += 1
                state.stream_rule_id = rule.id

        if self._workspace_id:
            stale = db.scalars(select(WorkspaceXSource).where(
                WorkspaceXSource.workspace_id == self._workspace_id,
                WorkspaceXSource.x_source_id.notin_(list(desired_by_id))))
        else:
            stale = db.scalars(select(XSource).where(XSource.id.notin_(list(desired_by_id))))
        for state in stale:
            state.stream_rule_id = None

        db.commit()
        return StreamRuleSyncResult(
            desired=len(desired_sources),
            created=len(created_rules),
            deleted=len(delete_ids),
            adopted=adopted,
        )
