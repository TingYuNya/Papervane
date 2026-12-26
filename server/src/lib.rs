//! Papervane 后端。
//!
//! 一个进程包办全部工作，各模块只通过数据文件和一只「有新活了」的铃铛协作：
//!
//! ```text
//!   source（读 X）→ collector（去重入库、按规则排任务）→ store（单个数据文件）
//!                                                      ↓
//!   bot（私聊管理）→ store ←─────────────── delivery（逐条发到频道）
//!   web（网页接口，可关闭）↗
//! ```

pub mod alerts;
pub mod app;
pub mod bot;
pub mod clock;
pub mod collector;
pub mod config;
pub mod delivery;
pub mod demo;
pub mod logging;
pub mod manage;
pub mod patrol;
pub mod preferences;
pub mod rules;
pub mod source;
pub mod store;
pub mod telegram;
pub mod translation;
pub mod web;

use std::{future::Future, pin::Pin};

/// 可以放进 trait 对象的异步返回值。真实网络与模拟环境都实现同一组接口。
pub type Fut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// 选定加密库，全进程一次即可，重复调用无害。
///
/// ring 不带抗量子算法，所以上游标了弃用提示。换成默认库要多装 cmake 并明显增大安装包，
/// Telegram 与 X 的普通 HTTPS 用 ring 足够。
#[allow(deprecated)]
pub fn install_tls() {
    let _ = rustls::crypto::ring::default_provider().install_default();
}
