-- 数据表与旧版（Python）保持同名同列，只增不改，方便以后搬数据。
-- 时间一律存 UTC 文本，形如 2026-12-23 08:00:00.000000，可直接按文本比较先后。

CREATE TABLE IF NOT EXISTS alert_scan_states (
    id INTEGER NOT NULL,
    last_scan_at DATETIME,
    last_scan_status VARCHAR(16) NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS bot_poll_states (
    service_name VARCHAR(64) NOT NULL,
    next_update_id BIGINT DEFAULT 0 NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (service_name)
);

CREATE TABLE IF NOT EXISTS forward_cooldowns (
    subject VARCHAR(48) NOT NULL,
    reserved_by VARCHAR(80) NOT NULL,
    next_allowed_at DATETIME NOT NULL,
    PRIMARY KEY (subject)
);

CREATE TABLE IF NOT EXISTS operational_alerts (
    id VARCHAR(36) NOT NULL,
    fingerprint VARCHAR(255) NOT NULL,
    code VARCHAR(40) NOT NULL,
    channel_title VARCHAR(255),
    episode INTEGER NOT NULL,
    active BOOLEAN NOT NULL,
    detail JSON NOT NULL,
    resolution VARCHAR(40),
    first_observed_at DATETIME NOT NULL,
    last_observed_at DATETIME NOT NULL,
    resolved_at DATETIME,
    PRIMARY KEY (id),
    UNIQUE (fingerprint)
);

CREATE TABLE IF NOT EXISTS platform_metric_days (
    day VARCHAR(10) NOT NULL,
    metric VARCHAR(40) NOT NULL,
    bucket INTEGER NOT NULL,
    count BIGINT NOT NULL,
    first_observed_at DATETIME NOT NULL,
    last_observed_at DATETIME NOT NULL,
    PRIMARY KEY (day, metric, bucket)
);

CREATE TABLE IF NOT EXISTS platform_policies (
    id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    active_subscription_limit INTEGER NOT NULL,
    x_daily_request_limit INTEGER NOT NULL,
    updated_at DATETIME,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS provider_credential_states (
    provider VARCHAR(16) NOT NULL,
    credential_fingerprint VARCHAR(64) NOT NULL,
    request_sequence BIGINT NOT NULL,
    success_sequence BIGINT NOT NULL,
    rejected_sequence BIGINT NOT NULL,
    finished_sequence BIGINT NOT NULL,
    last_result VARCHAR(32),
    http_status INTEGER,
    observed_at DATETIME,
    last_success_at DATETIME,
    rejected_at DATETIME,
    PRIMARY KEY (provider, credential_fingerprint)
);

CREATE TABLE IF NOT EXISTS public_provider_cooldowns (
    scope VARCHAR(64) NOT NULL,
    until_ms BIGINT NOT NULL,
    strikes INTEGER NOT NULL,
    probe_until_ms BIGINT NOT NULL,
    PRIMARY KEY (scope)
);

CREATE TABLE IF NOT EXISTS telegram_users (
    id VARCHAR(36) NOT NULL,
    telegram_id BIGINT NOT NULL,
    first_name VARCHAR(255) NOT NULL,
    last_name VARCHAR(255),
    username VARCHAR(64),
    language_code VARCHAR(16),
    photo_url TEXT,
    is_platform_admin BOOLEAN DEFAULT 0 NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (telegram_id)
);

CREATE TABLE IF NOT EXISTS x_request_days (
    day VARCHAR(10) NOT NULL,
    attempts BIGINT NOT NULL,
    PRIMARY KEY (day)
);

CREATE TABLE IF NOT EXISTS x_sources (
    id VARCHAR(36) NOT NULL,
    x_user_id VARCHAR(32),
    username VARCHAR(64) NOT NULL,
    display_name VARCHAR(255) NOT NULL,
    profile_image_url TEXT,
    stream_rule_id VARCHAR(64),
    status VARCHAR(32) DEFAULT 'pending_verification' NOT NULL,
    last_seen_post_id VARCHAR(32),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (x_user_id),
    UNIQUE (username)
);

CREATE TABLE IF NOT EXISTS x_usage_cache (
    kind VARCHAR(16) NOT NULL,
    data JSON,
    last_attempt_at DATETIME,
    fetched_at DATETIME,
    next_attempt_at DATETIME,
    claim_token VARCHAR(36),
    lease_until DATETIME,
    error_code VARCHAR(40),
    PRIMARY KEY (kind)
);

CREATE TABLE IF NOT EXISTS alert_notifications (
    id VARCHAR(36) NOT NULL,
    alert_id VARCHAR(36) NOT NULL,
    episode INTEGER NOT NULL,
    phase VARCHAR(16) NOT NULL,
    recipient_user_id VARCHAR(36) NOT NULL,
    status VARCHAR(16) NOT NULL,
    resolution VARCHAR(40),
    created_at DATETIME NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    error_code VARCHAR(40),
    telegram_message_id BIGINT,
    PRIMARY KEY (id),
    CONSTRAINT uq_alert_notification_transition_recipient UNIQUE (alert_id, episode, phase, recipient_user_id),
    FOREIGN KEY(alert_id) REFERENCES operational_alerts (id) ON DELETE CASCADE,
    FOREIGN KEY(recipient_user_id) REFERENCES telegram_users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_alert_notifications_status_created ON alert_notifications (status, created_at);

CREATE TABLE IF NOT EXISTS data_deletion_requests (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    scope_digest VARCHAR(64) NOT NULL,
    expires_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(user_id) REFERENCES telegram_users (id) ON DELETE CASCADE,
    UNIQUE (token_hash)
);

CREATE INDEX IF NOT EXISTS ix_data_deletion_requests_user_id ON data_deletion_requests (user_id);

CREATE TABLE IF NOT EXISTS forward_keys (
    id VARCHAR(36) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    client_request_id VARCHAR(36) NOT NULL,
    parent_key_id VARCHAR(36),
    created_by_user_id VARCHAR(36),
    created_at DATETIME NOT NULL,
    duration_days INTEGER,
    redeem_before DATETIME,
    redeemed_by_user_id VARCHAR(36),
    redeemed_at DATETIME,
    expires_at DATETIME,
    revoked_at DATETIME,
    revoked_by_user_id VARCHAR(36),
    PRIMARY KEY (id),
    UNIQUE (token_hash),
    UNIQUE (client_request_id),
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(redeemed_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(revoked_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_forward_keys_parent_key_id ON forward_keys (parent_key_id);
CREATE INDEX IF NOT EXISTS ix_forward_keys_redeemed_by_user_id ON forward_keys (redeemed_by_user_id);

CREATE TABLE IF NOT EXISTS web_sessions (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    is_demo BOOLEAN DEFAULT 0 NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(user_id) REFERENCES telegram_users (id) ON DELETE CASCADE,
    UNIQUE (token_hash)
);

CREATE INDEX IF NOT EXISTS ix_web_sessions_expires_at ON web_sessions (expires_at);
CREATE INDEX IF NOT EXISTS ix_web_sessions_user_id ON web_sessions (user_id);

CREATE TABLE IF NOT EXISTS workspace_creation_codes (
    id VARCHAR(36) NOT NULL,
    label VARCHAR(80) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    client_request_id VARCHAR(36) NOT NULL,
    created_by_user_id VARCHAR(36),
    max_uses INTEGER NOT NULL,
    used_count INTEGER DEFAULT 0 NOT NULL,
    expires_in_days INTEGER NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_workspace_code_max_uses CHECK (max_uses >= 1 AND max_uses <= 1000),
    CONSTRAINT ck_workspace_code_used_count CHECK (used_count >= 0 AND used_count <= max_uses),
    CONSTRAINT ck_workspace_code_expiry CHECK (expires_in_days >= 1 AND expires_in_days <= 30),
    UNIQUE (token_hash),
    UNIQUE (client_request_id),
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id VARCHAR(36) NOT NULL,
    name VARCHAR(120) NOT NULL,
    timezone VARCHAR(64) DEFAULT 'Asia/Shanghai' NOT NULL,
    template_layout VARCHAR(16) DEFAULT 'auto' NOT NULL,
    personal_owner_user_id VARCHAR(36),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (personal_owner_user_id),
    FOREIGN KEY(personal_owner_user_id) REFERENCES telegram_users (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS x_posts (
    content_verified BOOLEAN DEFAULT 0 NOT NULL,
    id VARCHAR(36) NOT NULL,
    x_post_id VARCHAR(32) NOT NULL,
    x_source_id VARCHAR(36) NOT NULL,
    author_x_user_id VARCHAR(32) NOT NULL,
    conversation_id VARCHAR(32),
    repost_original_id VARCHAR(32),
    content_restricted BOOLEAN DEFAULT 0 NOT NULL,
    capture_required BOOLEAN DEFAULT 0 NOT NULL,
    text TEXT NOT NULL,
    media_short_urls JSON,
    x_created_at DATETIME NOT NULL,
    is_reply BOOLEAN DEFAULT 0 NOT NULL,
    is_quote BOOLEAN DEFAULT 0 NOT NULL,
    is_repost BOOLEAN DEFAULT 0 NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (x_post_id),
    FOREIGN KEY(x_source_id) REFERENCES x_sources (id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS ix_x_posts_source_created ON x_posts (x_source_id, x_created_at);
CREATE INDEX IF NOT EXISTS ix_x_posts_source_repost ON x_posts (x_source_id, repost_original_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    id VARCHAR(36) NOT NULL,
    actor_user_id VARCHAR(36),
    workspace_id VARCHAR(36),
    action VARCHAR(120) NOT NULL,
    target_type VARCHAR(80),
    target_id VARCHAR(120),
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(actor_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_audit_logs_actor_user_id ON audit_logs (actor_user_id);
CREATE INDEX IF NOT EXISTS ix_audit_logs_workspace_created ON audit_logs (workspace_id, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_logs_workspace_id ON audit_logs (workspace_id);

CREATE TABLE IF NOT EXISTS channel_binding_requests (
    id VARCHAR(36) NOT NULL,
    request_id BIGINT NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    requested_by_user_id VARCHAR(36) NOT NULL,
    expires_at DATETIME NOT NULL,
    completed_at DATETIME,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (request_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(requested_by_user_id) REFERENCES telegram_users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_channel_binding_requests_expires_at ON channel_binding_requests (expires_at);
CREATE INDEX IF NOT EXISTS ix_channel_binding_requests_user_expires ON channel_binding_requests (requested_by_user_id, expires_at);

CREATE TABLE IF NOT EXISTS telegram_channels (
    publish_retry_at DATETIME,
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    telegram_chat_id BIGINT NOT NULL,
    username VARCHAR(64),
    title VARCHAR(255) NOT NULL,
    avatar_file_id VARCHAR(512),
    timezone VARCHAR(64) DEFAULT 'Asia/Shanghai' NOT NULL,
    template_layout VARCHAR(16),
    alert_recipient_user_ids JSON,
    disconnected_at DATETIME,
    bot_can_post BOOLEAN DEFAULT 0 NOT NULL,
    status VARCHAR(32) DEFAULT 'pending_verification' NOT NULL,
    last_permission_checked_at DATETIME,
    permission_lost_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_telegram_channel_workspace_chat UNIQUE (workspace_id, telegram_chat_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_telegram_channels_workspace_status ON telegram_channels (workspace_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_telegram_channels_verified_chat_id ON telegram_channels (telegram_chat_id) WHERE status IN ('active', 'permission_lost');

CREATE TABLE IF NOT EXISTS workspace_code_redemptions (
    id VARCHAR(36) NOT NULL,
    code_id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36),
    workspace_id VARCHAR(36),
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_workspace_code_user UNIQUE (code_id, user_id),
    FOREIGN KEY(code_id) REFERENCES workspace_creation_codes (id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_workspace_code_redemptions_code_id ON workspace_code_redemptions (code_id);

CREATE TABLE IF NOT EXISTS workspace_invitations (
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    role VARCHAR(16) NOT NULL,
    token_hash VARCHAR(64) NOT NULL,
    client_request_id VARCHAR(36) NOT NULL,
    created_by_user_id VARCHAR(36),
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    accepted_by_user_id VARCHAR(36),
    accepted_at DATETIME,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_workspace_invitation_request UNIQUE (workspace_id, client_request_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    UNIQUE (token_hash),
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(accepted_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_workspace_invitations_workspace_id ON workspace_invitations (workspace_id);

CREATE TABLE IF NOT EXISTS workspace_members (
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    role VARCHAR(16) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_workspace_member_workspace_user UNIQUE (workspace_id, user_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES telegram_users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_workspace_members_user_workspace ON workspace_members (user_id, workspace_id);

CREATE TABLE IF NOT EXISTS workspace_metric_days (
    workspace_id VARCHAR(36) NOT NULL,
    day VARCHAR(10) NOT NULL,
    metric VARCHAR(40) NOT NULL,
    count BIGINT NOT NULL,
    first_observed_at DATETIME NOT NULL,
    last_observed_at DATETIME NOT NULL,
    PRIMARY KEY (workspace_id, day, metric),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_workspace_metric_days_day ON workspace_metric_days (day);

CREATE TABLE IF NOT EXISTS workspace_x_credentials (
    epoch VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    encrypted_token TEXT NOT NULL,
    token_fingerprint VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (workspace_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    UNIQUE (token_fingerprint)
);

CREATE TABLE IF NOT EXISTS workspace_x_sources (
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    x_source_id VARCHAR(36) NOT NULL,
    stream_rule_id VARCHAR(64),
    last_seen_post_id VARCHAR(32),
    collection_issue VARCHAR(32),
    collection_issue_since DATETIME,
    created_by_user_id VARCHAR(36),
    status VARCHAR(16) DEFAULT 'enabled' NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_workspace_x_source_workspace_source UNIQUE (workspace_id, x_source_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(x_source_id) REFERENCES x_sources (id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_workspace_x_sources_workspace_status ON workspace_x_sources (workspace_id, status);

CREATE TABLE IF NOT EXISTS x_post_media (
    id VARCHAR(36) NOT NULL,
    post_id VARCHAR(36) NOT NULL,
    media_key VARCHAR(64) NOT NULL,
    media_type VARCHAR(24) NOT NULL,
    url TEXT,
    preview_image_url TEXT,
    width INTEGER,
    height INTEGER,
    alt_text TEXT,
    position INTEGER DEFAULT 0 NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_x_post_media_post_key UNIQUE (post_id, media_key),
    FOREIGN KEY(post_id) REFERENCES x_posts (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_x_post_media_post_position ON x_post_media (post_id, position);

CREATE TABLE IF NOT EXISTS x_post_variants (
    id VARCHAR(36) NOT NULL,
    post_id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    link_id VARCHAR(36) NOT NULL,
    epoch VARCHAR(36) NOT NULL,
    text TEXT NOT NULL,
    media_data JSON NOT NULL,
    media_short_urls JSON,
    is_reply BOOLEAN NOT NULL,
    is_quote BOOLEAN NOT NULL,
    capture_required BOOLEAN NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_post_variant_scope UNIQUE (post_id, workspace_id, link_id, epoch),
    FOREIGN KEY(post_id) REFERENCES x_posts (id) ON DELETE CASCADE,
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS channel_authorizations (
    id VARCHAR(36) NOT NULL,
    channel_id VARCHAR(36) NOT NULL,
    telegram_user_id VARCHAR(36) NOT NULL,
    telegram_role VARCHAR(32) NOT NULL,
    verification_status VARCHAR(24) DEFAULT 'verified' NOT NULL,
    verified_at DATETIME NOT NULL,
    last_checked_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_channel_authorization_channel_user UNIQUE (channel_id, telegram_user_id),
    FOREIGN KEY(channel_id) REFERENCES telegram_channels (id) ON DELETE CASCADE,
    FOREIGN KEY(telegram_user_id) REFERENCES telegram_users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_channel_authorizations_channel_status ON channel_authorizations (channel_id, verification_status);

CREATE TABLE IF NOT EXISTS subscriptions (
    activated_at DATETIME,
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    created_by_user_id VARCHAR(36),
    channel_id VARCHAR(36) NOT NULL,
    x_source_id VARCHAR(36) NOT NULL,
    include_originals BOOLEAN DEFAULT 1 NOT NULL,
    include_quotes BOOLEAN DEFAULT 1 NOT NULL,
    include_replies BOOLEAN DEFAULT 0 NOT NULL,
    include_reposts BOOLEAN DEFAULT 0 NOT NULL,
    include_images BOOLEAN DEFAULT 1 NOT NULL,
    require_image BOOLEAN DEFAULT 0 NOT NULL,
    require_video BOOLEAN DEFAULT 0 NOT NULL,
    status VARCHAR(16) DEFAULT 'paused' NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_subscription_channel_source UNIQUE (channel_id, x_source_id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL,
    FOREIGN KEY(channel_id) REFERENCES telegram_channels (id) ON DELETE RESTRICT,
    FOREIGN KEY(x_source_id) REFERENCES x_sources (id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS ix_subscriptions_workspace_status ON subscriptions (workspace_id, status);

CREATE TABLE IF NOT EXISTS delivery_tasks (
    content_verified BOOLEAN DEFAULT 0 NOT NULL,
    variant_id VARCHAR(36),
    receipt_parts JSON,
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    subscription_id VARCHAR(36),
    channel_id VARCHAR(36) NOT NULL,
    post_id VARCHAR(36) NOT NULL,
    template_layout VARCHAR(16) DEFAULT 'auto' NOT NULL,
    include_images BOOLEAN DEFAULT 1 NOT NULL,
    status VARCHAR(16) DEFAULT 'queued' NOT NULL,
    attempt_count INTEGER DEFAULT 0 NOT NULL,
    sent_at DATETIME,
    next_attempt_at DATETIME,
    last_error_code VARCHAR(80),
    telegram_message_id BIGINT,
    previous_telegram_message_id BIGINT,
    reviewed_by_user_id VARCHAR(36),
    review_action VARCHAR(32),
    reviewed_at DATETIME,
    redis_message_id VARCHAR(64),
    enqueued_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_delivery_task_post_channel UNIQUE (post_id, channel_id),
    FOREIGN KEY(variant_id) REFERENCES x_post_variants (id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(subscription_id) REFERENCES subscriptions (id) ON DELETE SET NULL,
    FOREIGN KEY(channel_id) REFERENCES telegram_channels (id) ON DELETE RESTRICT,
    FOREIGN KEY(post_id) REFERENCES x_posts (id) ON DELETE RESTRICT,
    FOREIGN KEY(reviewed_by_user_id) REFERENCES telegram_users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_delivery_tasks_status_next_attempt ON delivery_tasks (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_delivery_tasks_workspace_created ON delivery_tasks (workspace_id, created_at);

CREATE TABLE IF NOT EXISTS test_deliveries (
    receipt_parts JSON,
    id VARCHAR(36) NOT NULL,
    workspace_id VARCHAR(36) NOT NULL,
    created_by_user_id VARCHAR(36) NOT NULL,
    channel_id VARCHAR(36) NOT NULL,
    source_delivery_id VARCHAR(36),
    status VARCHAR(16) NOT NULL,
    snapshot JSON NOT NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    error_code VARCHAR(80),
    telegram_message_id BIGINT,
    PRIMARY KEY (id),
    FOREIGN KEY(workspace_id) REFERENCES workspaces (id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES telegram_users (id) ON DELETE CASCADE,
    FOREIGN KEY(channel_id) REFERENCES telegram_channels (id) ON DELETE RESTRICT,
    FOREIGN KEY(source_delivery_id) REFERENCES delivery_tasks (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_test_deliveries_channel_started ON test_deliveries (channel_id, started_at);
CREATE INDEX IF NOT EXISTS ix_test_deliveries_creator_created ON test_deliveries (workspace_id, created_by_user_id, created_at);
