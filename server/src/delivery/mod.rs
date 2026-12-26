//! 投递：从队列取任务，核对权限，排版，发到频道，记下回执。

pub mod capture;
mod compose;
mod cooldown;
mod media;
mod task;
mod worker;

pub use compose::{Kind, Message, Payload, plan};
pub use media::{MediaCache, MediaError, MediaStore};
pub use task::{Eligibility, Task, error_text};
pub(crate) use worker::trial;
pub use worker::{Settings, Worker, mark_permission_lost};
