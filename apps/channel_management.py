"""Shared channel row lock for disconnect, binding and delivery claims."""
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from apps.api.app.db import DeliveryTask, TelegramChannel, TestDelivery


def trial_query(workspace_id, post_id, channel_id):
    # A trial can use a sample from a different channel for the same post.
    sample = aliased(DeliveryTask)
    return select(TestDelivery.id).join(sample, sample.id == TestDelivery.source_delivery_id).where(
        sample.workspace_id == workspace_id, sample.post_id == post_id,
        TestDelivery.workspace_id == workspace_id, TestDelivery.channel_id == channel_id,
    )


def pending_test_query(workspace_id, post_id, channel_id, *, exclude_id=None):
    query = trial_query(workspace_id, post_id, channel_id).where(TestDelivery.status.in_(("sending", "uncertain")))
    return query.where(TestDelivery.id != exclude_id) if exclude_id is not None else query


def pending_test_review(db, workspace_id, post_id, channel_id, *, exclude_id=None) -> bool:
    query = pending_test_query(workspace_id, post_id, channel_id, exclude_id=exclude_id)
    return db.scalar(query.limit(1)) is not None


def lock_channel(db, channel_id):
    db.execute(update(TelegramChannel).where(TelegramChannel.id == channel_id)
               .values(updated_at=TelegramChannel.updated_at))
    return db.get(TelegramChannel, channel_id, populate_existing=True)


def lock_delivery_channel(db, task_id, *, workspace_id=None):
    channel = select(DeliveryTask.channel_id).where(DeliveryTask.id == task_id)
    if workspace_id is not None:
        channel = channel.where(DeliveryTask.workspace_id == workspace_id)
    db.execute(update(TelegramChannel).where(TelegramChannel.id ==
        channel.scalar_subquery())
        .values(updated_at=TelegramChannel.updated_at))
