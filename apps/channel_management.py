"""Shared channel row lock for disconnect, binding and delivery claims."""
from sqlalchemy import update
from apps.api.app.db import TelegramChannel


def lock_channel(db, channel_id):
    db.execute(update(TelegramChannel).where(TelegramChannel.id == channel_id)
               .values(updated_at=TelegramChannel.updated_at))
    return db.get(TelegramChannel, channel_id, populate_existing=True)


def lock_delivery_channel(db, task_id):
    from apps.api.app.db import DeliveryTask
    from sqlalchemy import select
    db.execute(update(TelegramChannel).where(TelegramChannel.id ==
        select(DeliveryTask.channel_id).where(DeliveryTask.id == task_id).scalar_subquery())
        .values(updated_at=TelegramChannel.updated_at))
