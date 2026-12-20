"""Remove cached test content when a post or its collecting authorization is withdrawn."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.app.db import DeliveryTask, TestDelivery, XPost
from apps.api.app.db.models import XPostVariant, utc_now
from apps.post_content import post_permalink


def redact_test_snapshots(db: Session, post_id: str) -> None:
    related = select(DeliveryTask.id).where(DeliveryTask.post_id == post_id)
    snapshots = db.scalars(
        select(TestDelivery).where(TestDelivery.source_delivery_id.in_(related))
        .order_by(TestDelivery.id).with_for_update()
    ).all()
    if not snapshots:
        return
    post_url = post_permalink("", db.scalar(select(XPost.x_post_id).where(XPost.id == post_id)) or "")
    _redact(db, snapshots, post_url, "此帖的公开访问状态已变化，请在 X 查看原帖。")


def revoke_credential_snapshots(db: Session, workspace_id: str, epoch: str) -> None:
    related = select(DeliveryTask.id).join(XPostVariant, XPostVariant.id == DeliveryTask.variant_id).where(
        DeliveryTask.workspace_id == workspace_id, XPostVariant.workspace_id == workspace_id,
        XPostVariant.epoch == epoch,
    )
    snapshots = db.scalars(
        select(TestDelivery).where(TestDelivery.workspace_id == workspace_id,
                                   TestDelivery.source_delivery_id.in_(related))
        .order_by(TestDelivery.id).with_for_update()
    )
    _redact(db, snapshots, "", "采集授权已变更，请重新选择样本。")


def _redact(db: Session, snapshots, post_url: str, note: str) -> None:
    for record in snapshots:
        data = record.snapshot if isinstance(record.snapshot, dict) else {}
        if data.get("snapshot_redacted"):
            continue
        record.snapshot = {
            "source_delivery_id": record.source_delivery_id,
            "channel_title": record.channel.title, "chat_id": record.channel.telegram_chat_id,
            "post_url": post_url, "template_layout": "auto", "include_images": False,
            "post_text": note, "text_chunks": [note], "media": [], "snapshot_redacted": True,
        }
        if record.status == "prepared":
            record.status = "expired"
            record.error_code = "test_delivery_revoked"
            record.finished_at = utc_now()
    db.flush()
