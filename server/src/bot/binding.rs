//! 绑定频道：用 Telegram 自带的频道选择器，再核实本人和机器人的发布权限。

use anyhow::Result;
use rand::Rng;
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};

use super::{Bot, Session, gate, keyboard, ui::Action};
use crate::{
    clock,
    delivery::mark_permission_lost,
    rules::refuse,
    store::{
        Channel, Followed, Role, Sender, audit, exists, find, list, new_id, user_by_telegram, workspaces,
    },
};

const REQUEST_TTL_SECONDS: i64 = 600;

impl Bot {
    pub(super) async fn ask_channel(&self, sender: &Sender, session: &Session) -> Result<()> {
        session.must_manage()?;
        self.cancel_binding(sender.id)?;
        let request_id = rand::rng().random_range(1..2_000_000_000);
        let now = clock::now();
        self.store.write(|db| {
            db.execute(
                "INSERT INTO channel_binding_requests
                 (id, request_id, workspace_id, requested_by_user_id, expires_at, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![
                    new_id(),
                    request_id,
                    session.space.id,
                    session.user.id,
                    clock::text(now + clock::seconds(REQUEST_TTL_SECONDS)),
                    clock::text(now),
                ],
            )?;
            Ok(())
        })?;
        // 记住当前空间，绑定后继续在这里操作。
        if let Some(view) = self.views().get_mut(&sender.id) {
            view.space_id = session.space.id.clone();
        }
        let rights = json!({
            "is_anonymous": false, "can_manage_chat": true, "can_delete_messages": false,
            "can_manage_video_chats": false, "can_restrict_members": false, "can_promote_members": false,
            "can_change_info": false, "can_invite_users": false, "can_post_stories": false,
            "can_edit_stories": false, "can_delete_stories": false, "can_post_messages": true,
        });
        let pick = json!({"text": "📡 选择频道", "request_chat": {
            "request_id": request_id, "chat_is_channel": true, "request_title": true, "request_username": true,
            "user_administrator_rights": rights, "bot_administrator_rights": rights,
        }});
        let markup = json!({"keyboard": [[pick], [{"text": "返回首页"}]], "resize_keyboard": true});
        let text = "点下方「选择频道」，挑一个你管理的频道。\n机器人会被设为管理员，只需要「发布消息」权限。";
        self.send(sender.id, json!({"text": text, "reply_markup": markup})).await?;
        Ok(())
    }

    /// 离开绑定流程后，之前的选择器不再有效。
    pub(super) fn cancel_binding(&self, telegram_id: i64) -> Result<()> {
        self.store.write(|db| {
            db.execute(
                "UPDATE channel_binding_requests SET expires_at = ?2 WHERE completed_at IS NULL AND expires_at > ?2
                 AND requested_by_user_id = (SELECT id FROM telegram_users WHERE telegram_id = ?1)",
                params![telegram_id, clock::now_text()],
            )?;
            Ok(())
        })
    }

    pub(super) async fn channel_picked(&self, sender: &Sender, shared: &Value) -> Result<()> {
        let expired = "这次选择已失效，请到「频道」重新点「绑定频道」。";
        let (Some(request_id), Some(chat_id)) =
            (shared["request_id"].as_i64(), shared["chat_id"].as_i64().filter(|id| *id < 0))
        else {
            return self.notice(sender.id, expired).await;
        };
        let workspace = self.store.read(|db| {
            let sql = "SELECT b.workspace_id FROM channel_binding_requests b
                       JOIN telegram_users u ON u.id = b.requested_by_user_id
                       WHERE b.request_id = ?1 AND u.telegram_id = ?2 AND b.completed_at IS NULL AND b.expires_at > ?3";
            find(db, sql, params![request_id, sender.id, clock::now_text()], |row| row.get::<_, String>(0))
        })?;
        let Some(workspace) = workspace else { return self.notice(sender.id, expired).await };

        if let Err(problem) = gate::publisher(self.telegram.as_ref(), chat_id, sender.id, self.me.id).await {
            self.cancel_binding(sender.id)?;
            return self.notice(sender.id, problem).await;
        }
        let chat = self.telegram.call("getChat", json!({"chat_id": chat_id}), Vec::new()).await;
        let chat = match chat {
            Ok(chat) if chat["type"] == "channel" && chat["id"] == chat_id => chat,
            _ => {
                self.cancel_binding(sender.id)?;
                return self
                    .notice(sender.id, "没能读到频道资料，请重新绑定。只支持频道，不支持群聊。")
                    .await;
            }
        };

        let bound = self.save_channel(sender, &workspace, request_id, chat_id, &chat);
        let channel_id = match bound {
            Ok(id) => id,
            Err(error) => {
                self.cancel_binding(sender.id)?;
                let text = match error.downcast_ref::<crate::rules::Refused>() {
                    Some(refused) => refused.0.clone(),
                    None => super::UNCONFIRMED.to_owned(),
                };
                return self.notice(sender.id, &text).await;
            }
        };
        self.send(
            sender.id,
            json!({"text": "✅ 频道已绑定。确认规则前不会发帖。", "reply_markup": keyboard()}),
        )
        .await?;
        // 顺着往下走：有可用账号就建规则，没有就先加账号。
        let ready = self.store.read(|db| Ok(Followed::all(db, &workspace)?.iter().any(Followed::ready)))?;
        let next = if ready {
            Action::NewRule { source: None, channel: Some(channel_id), page: 0 }
        } else {
            Action::AddSource { channel: Some(channel_id) }
        };
        self.run(sender, next, None, None).await
    }

    fn save_channel(
        &self,
        sender: &Sender,
        workspace: &str,
        request_id: i64,
        chat_id: i64,
        chat: &Value,
    ) -> Result<String> {
        self.store.write(|db| {
            // 联网核实期间权限可能变了，落盘前再查一次。
            let user = user_by_telegram(db, sender.id)?;
            let role = match &user {
                Some(user) => workspaces(db, user)?.into_iter().find(|w| w.id == workspace).map(|w| w.role),
                None => None,
            };
            let Some(user) = user.filter(|_| role.is_some_and(Role::manages)) else {
                return refuse("你已没有这个空间的管理权限。");
            };
            let now = clock::now_text();
            let used = db.execute(
                "UPDATE channel_binding_requests SET completed_at = ?2
                 WHERE request_id = ?1 AND completed_at IS NULL AND expires_at > ?2",
                params![request_id, now],
            )?;
            if used != 1 {
                return refuse("这次选择已处理过，请重新绑定。");
            }
            let taken = "SELECT 1 FROM telegram_channels WHERE telegram_chat_id = ?1 AND workspace_id != ?2
                         AND status IN ('active', 'permission_lost')";
            if exists(db, taken, params![chat_id, workspace])? {
                return refuse("该频道已绑定到其他空间，请先在那边解除绑定。");
            }
            let title: String = chat["title"].as_str().unwrap_or("Telegram 频道").chars().take(255).collect();
            let username = chat["username"].as_str().map(str::to_lowercase);
            let id: String = db.query_row(
                "INSERT INTO telegram_channels (id, workspace_id, telegram_chat_id, title, username, bot_can_post,
                    status, last_permission_checked_at, created_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 1, 'active', ?6, ?6, ?6)
                 ON CONFLICT (workspace_id, telegram_chat_id) DO UPDATE SET title = excluded.title,
                    username = excluded.username, bot_can_post = 1, status = 'active', permission_lost_at = NULL,
                    last_permission_checked_at = excluded.last_permission_checked_at, updated_at = excluded.updated_at
                 RETURNING id",
                params![new_id(), workspace, chat_id, title, username, now],
                |row| row.get(0),
            )?;
            db.execute(
                "INSERT INTO channel_authorizations (id, channel_id, telegram_user_id, telegram_role,
                    verification_status, verified_at, last_checked_at)
                 VALUES (?1, ?2, ?3, 'administrator', 'verified', ?4, ?4)
                 ON CONFLICT (channel_id, telegram_user_id) DO UPDATE SET verification_status = 'verified',
                    verified_at = excluded.verified_at, last_checked_at = excluded.last_checked_at",
                params![new_id(), id, user.id, now],
            )?;
            audit(db, "channel.telegram_bound", Some(&user.id), Some(workspace), ("telegram_channel", &id))?;
            Ok(id)
        })
    }

    /// 机器人在频道里的权限变了。丢失时立即停用，恢复后需要管理员重新绑定确认。
    pub(super) async fn rights_changed(&self, event: &Value) -> Result<()> {
        let member = &event["new_chat_member"];
        let (Some(chat_id), "channel") =
            (event["chat"]["id"].as_i64(), event["chat"]["type"].as_str().unwrap_or(""))
        else {
            return Ok(());
        };
        let can_post = member["status"] == "administrator" && member["can_post_messages"] == true;
        if member["user"]["id"] != self.me.id || can_post {
            return Ok(());
        }
        let notices = self.store.write(|db| {
            let sql = "SELECT id FROM telegram_channels WHERE telegram_chat_id = ?1 AND status = 'active'";
            let ids: Vec<String> = list(db, sql, [chat_id], |row| row.get(0))?;
            let mut notices = Vec::new();
            for id in ids {
                notices.extend(mark_permission_lost(db, &id)?);
            }
            Ok(notices)
        })?;
        for (telegram_id, text) in notices {
            let _ = self.notice(telegram_id, &text).await;
        }
        Ok(())
    }

    pub(super) fn disconnect(&self, session: &Session, id: &str, seen: &str) -> Result<(usize, usize)> {
        session.must_manage()?;
        self.store.write(|db| {
            match Channel::get(db, &session.space.id, id)? {
                Some(channel) if channel.updated_at == seen && channel.status != "disabled" => {}
                _ => return refuse("频道状态已变化，请重新打开核对。"),
            }
            let now = clock::now_text();
            db.execute(
                "UPDATE telegram_channels SET status = 'disabled', bot_can_post = 0, disconnected_at = ?2,
                 updated_at = ?2 WHERE id = ?1",
                [id, &now],
            )?;
            db.execute(
                "UPDATE channel_authorizations SET verification_status = 'permission_lost', last_checked_at = ?2
                 WHERE channel_id = ?1",
                [id, &now],
            )?;
            let paused = db.execute(
                "UPDATE subscriptions SET status = 'paused', updated_at = ?2
                 WHERE channel_id = ?1 AND status = 'active'",
                [id, &now],
            )?;
            let skipped = db.execute(
                "UPDATE delivery_tasks SET status = 'skipped', last_error_code = 'channel_disconnected',
                 next_attempt_at = NULL, updated_at = ?2 WHERE channel_id = ?1 AND status = 'queued'",
                [id, &now],
            )?;
            let actor = Some(session.user.id.as_str());
            audit(db, "channel.disconnect", actor, Some(&session.space.id), ("telegram_channel", id))?;
            Ok((paused, skipped))
        })
    }

    /// 会造成发帖的操作，先核实频道权限。
    pub(super) async fn require_publisher(&self, session: &Session, channel_id: &str) -> Result<()> {
        let chat_id: Option<i64> = self.store.read(|db| {
            let sql = "SELECT telegram_chat_id FROM telegram_channels WHERE id = ?1 AND workspace_id = ?2";
            Ok(db.query_row(sql, [channel_id, &session.space.id], |row| row.get(0)).optional()?)
        })?;
        let Some(chat_id) = chat_id else { return refuse("频道已不存在，请重新选择。") };
        let user_id = session.user.telegram_id;
        match gate::publisher(self.telegram.as_ref(), chat_id, user_id, self.me.id).await {
            Ok(()) => Ok(()),
            Err(problem) => refuse(problem),
        }
    }
}
