"""Current failure streak among known delivery outcomes, with unknown outcomes breaking it."""
from sqlalchemy import case, func, select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus


def channel_failure_streaks(*, workspace_id=None, channel_id=None):
    outcomes = select(DeliveryTask.channel_id, DeliveryTask.status, DeliveryTask.updated_at,
        func.sum(case((DeliveryTask.status != DeliveryTaskStatus.failed, 1), else_=0)).over(
            partition_by=DeliveryTask.channel_id,
            order_by=(DeliveryTask.updated_at.desc(), DeliveryTask.id.desc()),
            rows=(None, 0)).label('barriers')).where(DeliveryTask.status.in_(
                [DeliveryTaskStatus.sent, DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain]))
    if workspace_id is not None:
        outcomes = outcomes.where(DeliveryTask.workspace_id == workspace_id)
    if channel_id is not None:
        outcomes = outcomes.where(DeliveryTask.channel_id == channel_id)
    outcomes = outcomes.subquery()
    return select(outcomes.c.channel_id, func.count().label('count'),
        func.min(outcomes.c.updated_at).label('since')).where(
            outcomes.c.status == DeliveryTaskStatus.failed, outcomes.c.barriers == 0).group_by(outcomes.c.channel_id)
