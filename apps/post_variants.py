"""Content observed under one workspace's X authorization, never a public fallback."""
from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from apps.api.app.db.models import XPost, XPostMedia, XPostVariant, new_uuid

_MEDIA_FIELDS = (
    "id", "media_key", "media_type", "url", "preview_image_url", "width", "height", "alt_text", "position",
)


def variant_post(post: XPost, variant: XPostVariant) -> XPost:
    """Project an authorized variant without mutating the ORM identity map or source.posts."""
    if post.id != variant.post_id:
        raise ValueError("post_variant_mismatch")
    if post.content_restricted:
        # A restriction has already replaced the shared row with a safe notice.
        return post
    view = XPost(
        id=post.id, x_post_id=post.x_post_id, x_source_id=post.x_source_id,
        author_x_user_id=post.author_x_user_id, repost_original_id=post.repost_original_id,
        x_created_at=post.x_created_at, created_at=post.created_at, is_repost=post.is_repost,
        is_reply=variant.is_reply, is_quote=variant.is_quote, capture_required=variant.capture_required,
        content_restricted=False, text=variant.text, media_short_urls=list(variant.media_short_urls or []),
    )
    set_committed_value(view, "source", post.source)
    view.media = [XPostMedia(post_id=post.id, **{k: item[k] for k in _MEDIA_FIELDS}) for item in variant.media_data]
    return view


def load_variant(db: Session, post: XPost, workspace_id: str, link_id: str, epoch: str) -> XPostVariant:
    # The caller holds the identity row lock for the entire enrichment transaction.
    key = {"post_id": post.id, "workspace_id": workspace_id, "link_id": link_id, "epoch": epoch}
    variant = db.scalar(select(XPostVariant).filter_by(**key).execution_options(populate_existing=True))
    if variant is None:
        variant = XPostVariant(**key, text="", media_short_urls=[], media_data=[],
                               is_reply=False, is_quote=False, capture_required=False)
        db.add(variant)
    return variant


def save_variant(variant: XPostVariant, view: XPost) -> None:
    variant.text = view.text
    variant.media_short_urls = list(view.media_short_urls or [])
    variant.is_reply = view.is_reply
    variant.is_quote = view.is_quote
    variant.capture_required = view.capture_required
    media = []
    for row in view.media:
        if not row.id:
            row.id = new_uuid()
        media.append({k: getattr(row, k) for k in _MEDIA_FIELDS})
    variant.media_data = media


def redact_variants(db: Session, post_id: str) -> None:
    db.execute(update(XPostVariant).where(XPostVariant.post_id == post_id).values(
        text="", media_short_urls=[], media_data=[], is_reply=False, is_quote=False, capture_required=False,
    ))
