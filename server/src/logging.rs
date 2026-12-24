//! 极简日志：输出到标准错误，交给系统的日志服务保管。
//!
//! 只记录代号和内部编号。帖子正文、令牌、网址一律不进日志。

use log::{LevelFilter, Log, Metadata, Record};

struct Stderr;

impl Log for Stderr {
    fn enabled(&self, metadata: &Metadata) -> bool {
        // 第三方库的日志可能带网址，机器人令牌就在网址里，所以全部忽略。
        metadata.target().starts_with("papervane")
    }

    fn log(&self, record: &Record) {
        if self.enabled(record.metadata()) {
            let time = crate::clock::beijing(crate::clock::now()).format("%m-%d %H:%M:%S");
            let level = match record.level() {
                log::Level::Error => "错误",
                log::Level::Warn => "注意",
                _ => "信息",
            };
            eprintln!("{time} [{level}] {}", record.args());
        }
    }

    fn flush(&self) {}
}

pub fn init() {
    if log::set_logger(&Stderr).is_ok() {
        log::set_max_level(LevelFilter::Info);
    }
}
