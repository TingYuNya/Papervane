use std::{process::ExitCode, time::Duration};

use anyhow::Result;
use papervane::{app, config::Config, demo};

const USAGE: &str = "\
Papervane：把公开 X 账号的新帖转发到 Telegram 频道

用法：papervane <命令>
  run      启动服务
  check    检查配置和机器人连接，不会发帖
  import <文件>   搬入旧版导出的数据，要先停掉服务
  demo     离线演示全过程，不联网，也不碰真实账号
  demo web [网页目录]   在本机浏览器里试用网页，同样是假数据
  version  显示版本";

fn main() -> ExitCode {
    let command = std::env::args().nth(1).unwrap_or_default();
    match execute(&command) {
        Ok(code) => code,
        Err(error) => {
            eprintln!("出错了：{error:#}");
            ExitCode::FAILURE
        }
    }
}

fn execute(command: &str) -> Result<ExitCode> {
    // 单线程足够应付，也最省内存。只有查域名和读附件会短暂用到辅助线程。
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(4)
        .thread_keep_alive(Duration::from_secs(5))
        .build()?;
    papervane::install_tls();
    match command {
        "run" => {
            papervane::logging::init();
            runtime.block_on(app::run(Config::load()?))?;
        }
        "check" => runtime.block_on(app::check(Config::load()?))?,
        "import" => match std::env::args_os().nth(2) {
            Some(file) => app::import(&Config::load()?, file.as_ref())?,
            None => anyhow::bail!("请写上旧数据文件的位置"),
        },
        "demo" if std::env::args().nth(2).as_deref() == Some("web") => {
            runtime.block_on(demo::browse(std::env::args_os().nth(3).map(Into::into)))?;
        }
        "demo" => runtime.block_on(demo::play())?,
        "version" | "--version" => println!("papervane {}", env!("CARGO_PKG_VERSION")),
        "help" | "--help" | "-h" => println!("{USAGE}"),
        _ => {
            eprintln!("{USAGE}");
            return Ok(ExitCode::from(2));
        }
    }
    Ok(ExitCode::SUCCESS)
}
