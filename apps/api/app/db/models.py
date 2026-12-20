from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, Enum, JSON, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy import and_, exists, or_
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, column_property, mapped_column, object_session, query_expression, relationship

from .base import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class WorkspaceRole(str, enum.Enum):
    owner = "owner"
    admin = "admin"
    operator = "operator"
    viewer = "viewer"


class ChannelStatus(str, enum.Enum):
    pending_verification = "pending_verification"
    active = "active"
    permission_lost = "permission_lost"
    disabled = "disabled"


class XSourceStatus(str, enum.Enum):
    pending_verification = "pending_verification"
    active = "active"
    invalid = "invalid"
    disabled = "disabled"


class WorkspaceSourceStatus(str, enum.Enum):
    enabled = "enabled"
    disabled = "disabled"


class SubscriptionStatus(str, enum.Enum):
    paused = "paused"
    active = "active"


class ChannelVerificationStatus(str, enum.Enum):
    verified = "verified"
    permission_lost = "permission_lost"


class DeliveryTaskStatus(str, enum.Enum):
    queued = "queued"
    processing = "processing"
    sent = "sent"
    failed = "failed"
    skipped = "skipped"
    uncertain = "uncertain"


class ForwardKey(Base):
    __tablename__ = "forward_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client_request_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    parent_key_id: Mapped[str | None] = mapped_column(String(36), index=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    duration_days: Mapped[int | None] = mapped_column(Integer)
    redeem_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redeemed_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"), index=True)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))


class ForwardCooldown(Base):
    __tablename__ = "forward_cooldowns"

    subject: Mapped[str] = mapped_column(String(48), primary_key=True)
    reserved_by: Mapped[str] = mapped_column(String(80), nullable=False)
    next_allowed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def active_admin_grant(user_id, now):
    return and_(
        ForwardKey.redeemed_by_user_id == user_id, ForwardKey.redeemed_at.is_not(None),
        ForwardKey.revoked_at.is_(None),
        or_(ForwardKey.expires_at.is_(None), ForwardKey.expires_at > now),
    )


class TelegramUser(Base):
    __tablename__ = "telegram_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    first_name: Mapped[str] = mapped_column(String(255), nullable=False)
    last_name: Mapped[str | None] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(64))
    language_code: Mapped[str | None] = mapped_column(String(16))
    photo_url: Mapped[str | None] = mapped_column(Text)
    native_platform_admin: Mapped[bool] = mapped_column("is_platform_admin", Boolean, nullable=False, default=False, server_default="false")
    # Fetch an inexpensive negative hint in the identity query. Positive results
    # are always rechecked against current revocation and expiry, never trusted.
    _has_grant = column_property(exists().where(
        ForwardKey.redeemed_by_user_id == id, ForwardKey.revoked_at.is_(None)
    ).correlate_except(ForwardKey))

    @hybrid_property
    def is_platform_admin(self) -> bool:
        if self.native_platform_admin:
            return True
        session = object_session(self)
        if not self.id or self.telegram_id <= 0 or session is None or not self._has_grant:
            return False
        return bool(session.scalar(exists().where(active_admin_grant(self.id, utc_now())).select()))

    @is_platform_admin.inplace.setter
    def _set_native_admin(self, value: bool) -> None:
        self.native_platform_admin = value

    @is_platform_admin.inplace.expression
    @classmethod
    def _admin_expression(cls):
        return or_(cls.native_platform_admin, and_(cls.telegram_id > 0, exists().where(
            active_admin_grant(cls.id, utc_now())).correlate_except(ForwardKey)))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    memberships: Mapped[list[WorkspaceMember]] = relationship(back_populates="user", cascade="all, delete-orphan")
    sessions: Mapped[list[WebSession]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai")
    template_layout: Mapped[str] = mapped_column(String(16), nullable=False, default="auto", server_default="auto")
    personal_owner_user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    memberships: Mapped[list[WorkspaceMember]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    channels: Mapped[list[TelegramChannel]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    source_links: Mapped[list[WorkspaceXSource]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    subscriptions: Mapped[list[Subscription]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    delivery_tasks: Mapped[list[DeliveryTask]] = relationship(back_populates="workspace")
    x_credential: Mapped[WorkspaceXCredential | None] = relationship(back_populates="workspace", cascade="all, delete-orphan", uselist=False)


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_member_workspace_user"),
        Index("ix_workspace_members_user_workspace", "user_id", "workspace_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[WorkspaceRole] = mapped_column(
        Enum(WorkspaceRole, name="workspace_role", native_enum=False, length=16), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    workspace: Mapped[Workspace] = relationship(back_populates="memberships")
    user: Mapped[TelegramUser] = relationship(back_populates="memberships")


class WorkspaceInvitation(Base):
    __tablename__ = "workspace_invitations"
    __table_args__ = (UniqueConstraint("workspace_id", "client_request_id", name="uq_workspace_invitation_request"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    client_request_id: Mapped[str] = mapped_column(String(36), nullable=False, default=new_uuid)
    created_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class WorkspaceCreationCode(Base):
    __tablename__ = "workspace_creation_codes"
    __table_args__ = (
        CheckConstraint("max_uses >= 1 AND max_uses <= 1000", name="ck_workspace_code_max_uses"),
        CheckConstraint("used_count >= 0 AND used_count <= max_uses", name="ck_workspace_code_used_count"),
        CheckConstraint("expires_in_days >= 1 AND expires_in_days <= 30", name="ck_workspace_code_expiry"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    label: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    client_request_id: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False)
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    expires_in_days: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class WorkspaceCodeRedemption(Base):
    __tablename__ = "workspace_code_redemptions"
    __table_args__ = (UniqueConstraint("code_id", "user_id", name="uq_workspace_code_user"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    code_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspace_creation_codes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    workspace_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class WebSession(Base):
    __tablename__ = "web_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    user: Mapped[TelegramUser] = relationship(back_populates="sessions")


class TelegramChannel(Base):
    __tablename__ = "telegram_channels"
    publish_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("workspace_id", "telegram_chat_id", name="uq_telegram_channel_workspace_chat"),
        Index("ix_telegram_channels_workspace_status", "workspace_id", "status"),
        Index(
            "uq_telegram_channels_verified_chat_id",
            "telegram_chat_id",
            unique=True,
            postgresql_where=text("status IN ('active', 'permission_lost')"),
            sqlite_where=text("status IN ('active', 'permission_lost')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    avatar_file_id: Mapped[str | None] = mapped_column(String(512))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai")
    template_layout: Mapped[str | None] = mapped_column(String(16), nullable=True)
    alert_recipient_user_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bot_can_post: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    status: Mapped[ChannelStatus] = mapped_column(
        Enum(ChannelStatus, name="channel_status", native_enum=False, length=32),
        nullable=False,
        default=ChannelStatus.pending_verification,
        server_default=ChannelStatus.pending_verification.value,
    )
    last_permission_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    permission_lost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    @property
    def avatar_url(self) -> str | None:
        return f"/api/v1/workspaces/{self.workspace_id}/channels/{self.id}/avatar" if self.avatar_file_id else None

    workspace: Mapped[Workspace] = relationship(back_populates="channels")
    subscriptions: Mapped[list[Subscription]] = relationship(back_populates="channel")
    delivery_tasks: Mapped[list[DeliveryTask]] = relationship(back_populates="channel")
    authorizations: Mapped[list[ChannelAuthorization]] = relationship(
        back_populates="channel", cascade="all, delete-orphan"
    )


class ChannelAuthorization(Base):
    __tablename__ = "channel_authorizations"
    __table_args__ = (
        UniqueConstraint("channel_id", "telegram_user_id", name="uq_channel_authorization_channel_user"),
        Index("ix_channel_authorizations_channel_status", "channel_id", "verification_status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("telegram_channels.id", ondelete="CASCADE"), nullable=False
    )
    telegram_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False
    )
    telegram_role: Mapped[str] = mapped_column(String(32), nullable=False)
    verification_status: Mapped[ChannelVerificationStatus] = mapped_column(
        Enum(ChannelVerificationStatus, name="channel_verification_status", native_enum=False, length=24),
        nullable=False,
        default=ChannelVerificationStatus.verified,
        server_default=ChannelVerificationStatus.verified.value,
    )
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    channel: Mapped[TelegramChannel] = relationship(back_populates="authorizations")


class ChannelBindingRequest(Base):
    __tablename__ = "channel_binding_requests"
    __table_args__ = (Index("ix_channel_binding_requests_user_expires", "requested_by_user_id", "expires_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    request_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    requested_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class BotPollState(Base):
    __tablename__ = "bot_poll_states"

    service_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_update_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class XSource(Base):
    __tablename__ = "x_sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    x_user_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    profile_image_url: Mapped[str | None] = mapped_column(Text)
    stream_rule_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[XSourceStatus] = mapped_column(
        Enum(XSourceStatus, name="x_source_status", native_enum=False, length=32),
        nullable=False,
        default=XSourceStatus.pending_verification,
        server_default=XSourceStatus.pending_verification.value,
    )
    last_seen_post_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    workspace_links: Mapped[list[WorkspaceXSource]] = relationship(back_populates="source", cascade="all, delete-orphan")
    subscriptions: Mapped[list[Subscription]] = relationship(back_populates="source")
    posts: Mapped[list[XPost]] = relationship(back_populates="source")


class WorkspaceXSource(Base):
    __tablename__ = "workspace_x_sources"
    __table_args__ = (
        UniqueConstraint("workspace_id", "x_source_id", name="uq_workspace_x_source_workspace_source"),
        Index("ix_workspace_x_sources_workspace_status", "workspace_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    x_source_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_sources.id", ondelete="CASCADE"), nullable=False)
    stream_rule_id: Mapped[str | None] = mapped_column(String(64))
    last_seen_post_id: Mapped[str | None] = mapped_column(String(32))
    collection_issue: Mapped[str | None] = mapped_column(String(32))
    collection_issue_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    status: Mapped[WorkspaceSourceStatus] = mapped_column(
        Enum(WorkspaceSourceStatus, name="workspace_source_status", native_enum=False, length=16),
        nullable=False,
        default=WorkspaceSourceStatus.enabled,
        server_default=WorkspaceSourceStatus.enabled.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    workspace: Mapped[Workspace] = relationship(back_populates="source_links")
    source: Mapped[XSource] = relationship(back_populates="workspace_links")


class WorkspaceXCredential(Base):
    __tablename__ = "workspace_x_credentials"
    epoch: Mapped[str] = mapped_column(String(36), nullable=False, default=new_uuid)

    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    encrypted_token: Mapped[str] = mapped_column(Text, nullable=False)
    token_fingerprint: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    workspace: Mapped[Workspace] = relationship(back_populates="x_credential")


class Subscription(Base):
    __tablename__ = "subscriptions"
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("channel_id", "x_source_id", name="uq_subscription_channel_source"),
        Index("ix_subscriptions_workspace_status", "workspace_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"))
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_channels.id", ondelete="RESTRICT"), nullable=False)
    x_source_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_sources.id", ondelete="RESTRICT"), nullable=False)
    include_originals: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    include_quotes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    include_replies: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    include_reposts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    include_images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    require_image: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    require_video: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    status: Mapped[SubscriptionStatus] = mapped_column(
        Enum(SubscriptionStatus, name="subscription_status", native_enum=False, length=16),
        nullable=False,
        default=SubscriptionStatus.paused,
        server_default=SubscriptionStatus.paused.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    workspace: Mapped[Workspace] = relationship(back_populates="subscriptions")
    channel: Mapped[TelegramChannel] = relationship(back_populates="subscriptions")
    source: Mapped[XSource] = relationship(back_populates="subscriptions")
    delivery_tasks: Mapped[list[DeliveryTask]] = relationship(back_populates="subscription")


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    actor_user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="SET NULL"), index=True)
    workspace_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="SET NULL"), index=True)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(80))
    target_id: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class XPost(Base):
    __tablename__ = "x_posts"
    content_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("false"))
    __table_args__ = (
        Index("ix_x_posts_source_created", "x_source_id", "x_created_at"),
        Index("ix_x_posts_source_repost", "x_source_id", "repost_original_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    x_post_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    x_source_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_sources.id", ondelete="RESTRICT"), nullable=False)
    author_x_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(String(32))
    repost_original_id: Mapped[str | None] = mapped_column(String(32))
    content_restricted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    capture_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    media_short_urls: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    x_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_quote: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_repost: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    source: Mapped[XSource] = relationship(back_populates="posts")
    media: Mapped[list[XPostMedia]] = relationship(back_populates="post", cascade="all, delete-orphan")
    delivery_tasks: Mapped[list[DeliveryTask]] = relationship(back_populates="post")


class XPostMedia(Base):
    __tablename__ = "x_post_media"
    __table_args__ = (
        UniqueConstraint("post_id", "media_key", name="uq_x_post_media_post_key"),
        Index("ix_x_post_media_post_position", "post_id", "position"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_posts.id", ondelete="CASCADE"), nullable=False)
    media_key: Mapped[str] = mapped_column(String(64), nullable=False)
    media_type: Mapped[str] = mapped_column(String(24), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    preview_image_url: Mapped[str | None] = mapped_column(Text)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    alt_text: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    post: Mapped[XPost] = relationship(back_populates="media")


class XPostVariant(Base):
    """Content visible only to the subscription and credential which collected it."""
    __tablename__ = "x_post_variants"
    __table_args__ = (
        UniqueConstraint("post_id", "workspace_id", "link_id", "epoch", name="uq_post_variant_scope"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_posts.id", ondelete="CASCADE"), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    link_id: Mapped[str] = mapped_column(String(36), nullable=False)
    epoch: Mapped[str] = mapped_column(String(36), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    media_data: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    media_short_urls: Mapped[list[str] | None] = mapped_column(JSON)
    is_reply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_quote: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    capture_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class DeliveryTask(Base):
    __tablename__ = "delivery_tasks"
    content_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("false"))
    variant_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("x_post_variants.id"))
    variant: Mapped[XPostVariant | None] = relationship()
    variant_visible: Mapped[bool | None] = query_expression()
    receipt_parts: Mapped[list[dict] | None] = mapped_column(JSON)
    # Computed by delivery views only. No persisted or cached permissions.
    source_enabled: Mapped[bool] = query_expression()
    trial_pending: Mapped[bool] = query_expression()
    latest_sent_trial: Mapped[str | None] = query_expression()
    __table_args__ = (
        UniqueConstraint("post_id", "channel_id", name="uq_delivery_task_post_channel"),
        Index("ix_delivery_tasks_status_next_attempt", "status", "next_attempt_at"),
        Index("ix_delivery_tasks_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    subscription_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("subscriptions.id", ondelete="SET NULL"))
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_channels.id", ondelete="RESTRICT"), nullable=False)
    post_id: Mapped[str] = mapped_column(String(36), ForeignKey("x_posts.id", ondelete="RESTRICT"), nullable=False)
    template_layout: Mapped[str] = mapped_column(String(16), nullable=False, default="auto", server_default="auto")
    include_images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    status: Mapped[DeliveryTaskStatus] = mapped_column(
        Enum(DeliveryTaskStatus, name="delivery_task_status", native_enum=False, length=16),
        nullable=False,
        default=DeliveryTaskStatus.queued,
        server_default=DeliveryTaskStatus.queued.value,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(80))
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    previous_telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    reviewed_by_user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("telegram_users.id", ondelete="SET NULL")
    )
    review_action: Mapped[str | None] = mapped_column(String(32))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redis_message_id: Mapped[str | None] = mapped_column(String(64))
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    workspace: Mapped[Workspace] = relationship(back_populates="delivery_tasks")
    subscription: Mapped[Subscription | None] = relationship(back_populates="delivery_tasks")
    channel: Mapped[TelegramChannel] = relationship(back_populates="delivery_tasks")
    post: Mapped[XPost] = relationship(back_populates="delivery_tasks")


class TestDelivery(Base):
    __tablename__ = "test_deliveries"
    receipt_parts: Mapped[list[dict] | None] = mapped_column(JSON)
    __test__ = False
    __table_args__ = (
        Index("ix_test_deliveries_creator_created", "workspace_id", "created_by_user_id", "created_at"),
        Index("ix_test_deliveries_channel_started", "channel_id", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    created_by_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_channels.id", ondelete="RESTRICT"), nullable=False)
    source_delivery_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("delivery_tasks.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="prepared")
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)

    channel: Mapped[TelegramChannel] = relationship()


class AlertScanState(Base):
    __tablename__ = "alert_scan_states"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_scan_status: Mapped[str] = mapped_column(String(16), nullable=False, default="never")


class OperationalAlert(Base):
    __tablename__ = "operational_alerts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    fingerprint: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    channel_title: Mapped[str | None] = mapped_column(String(255))
    episode: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False)
    resolution: Mapped[str | None] = mapped_column(String(40))
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AlertNotification(Base):
    __tablename__ = "alert_notifications"
    __table_args__ = (UniqueConstraint("alert_id", "episode", "phase", "recipient_user_id", name="uq_alert_notification_transition_recipient"),
                     Index("ix_alert_notifications_status_created", "status", "created_at"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    alert_id: Mapped[str] = mapped_column(String(36), ForeignKey("operational_alerts.id", ondelete="CASCADE"), nullable=False)
    episode: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    resolution: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)


class DataDeletionRequest(Base):
    __tablename__ = "data_deletion_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    scope_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class PlatformPolicy(Base):
    __tablename__ = "platform_policies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    active_subscription_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    x_daily_request_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class XRequestDay(Base):
    __tablename__ = "x_request_days"
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    attempts: Mapped[int] = mapped_column(BigInteger, nullable=False)


class XUsageCache(Base):
    __tablename__ = "x_usage_cache"
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    data: Mapped[dict | None] = mapped_column(JSON)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))


class ProviderCredentialState(Base):
    __tablename__ = "provider_credential_states"
    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    credential_fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    success_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    rejected_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    finished_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_result: Mapped[str | None] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(Integer)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlatformMetricDay(Base):
    __tablename__ = "platform_metric_days"
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    metric: Mapped[str] = mapped_column(String(40), primary_key=True)
    bucket: Mapped[int] = mapped_column(Integer, primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkspaceMetricDay(Base):
    __tablename__ = "workspace_metric_days"
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    metric: Mapped[str] = mapped_column(String(40), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (Index("ix_workspace_metric_days_day", "day"),)
