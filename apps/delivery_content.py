"""One authorization predicate for delivery, preview, log reads and search counts."""
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import object_session

from apps.api.app.db import (
    DeliveryTask,
    WorkspaceSourceStatus,
    WorkspaceXCredential,
    WorkspaceXSource,
    XPost,
    XPostVariant,
)
from apps.post_variants import variant_post


def authorized_variant(*conditions):
    """Correlate on task, never just on the globally shared X post ID."""
    return (
        select(XPostVariant.id)
        .join(XPost, XPost.id == XPostVariant.post_id)
        .join(WorkspaceXSource, WorkspaceXSource.id == XPostVariant.link_id)
        .outerjoin(WorkspaceXCredential, WorkspaceXCredential.workspace_id == XPostVariant.workspace_id)
        .where(
            DeliveryTask.content_verified.is_(True),
            XPostVariant.id == DeliveryTask.variant_id,
            XPostVariant.workspace_id == DeliveryTask.workspace_id,
            XPostVariant.post_id == DeliveryTask.post_id,
            WorkspaceXSource.workspace_id == XPostVariant.workspace_id,
            WorkspaceXSource.x_source_id == XPost.x_source_id,
            WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
            or_(
                and_(XPostVariant.epoch != "", XPostVariant.epoch == WorkspaceXCredential.epoch),
                and_(XPostVariant.epoch == "unbound", WorkspaceXCredential.workspace_id.is_(None)),
            ),
            *conditions,
        ).correlate(DeliveryTask).exists()
    )


def content_matches(term: str):
    return or_(
        and_(
            DeliveryTask.content_verified.is_(True), DeliveryTask.variant_id.is_(None),
            XPost.content_verified.is_(True), XPost.text.icontains(term, autoescape=True),
        ),
        authorized_variant(XPost.content_restricted.is_(False), XPostVariant.text.icontains(term, autoescape=True)),
    )


def visible_post(task: DeliveryTask) -> XPost | None:
    """Return None for unproven legacy or withdrawn content. No fallback across scopes."""
    post = task.post
    if not task.content_verified or post is None:
        return None
    if task.variant_id is None:
        return post if post.content_verified else None
    allowed = task.variant_visible
    if allowed is None:
        db = object_session(task)
        if db is None:
            return None
        allowed = db.scalar(select(authorized_variant()).select_from(DeliveryTask).where(
            DeliveryTask.id == task.id, DeliveryTask.variant_id == task.variant_id,
        ))
    if not allowed or task.variant is None or task.variant.id != task.variant_id:
        return None
    return variant_post(post, task.variant)
