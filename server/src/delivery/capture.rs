//! 可选截图。只有确认没有可发送附件时才走这里，正文中的提示词不能要求截图。
//! 子进程独立于投递回执，取消任务会关闭控制管道，触发浏览器进程树清理。

use std::path::PathBuf;

use crate::{
    source::{content::without_media_links, id_number, valid_username},
    store::StoredPost,
    telegram::Upload,
};

const UNAVAILABLE: &str = "capture_unavailable";

/// 不用原帖替代转帖，也不尝试还原未经核实、已经受限的内容。
pub fn eligible(post: &StoredPost) -> bool {
    post.verified
        && !post.restricted
        && !post.is_repost
        && post.original_id.is_none()
        && valid_id(&post.x_post_id)
}

/// 调用方还要核对频道设置与附件准备结果。其他缺失内容只能由采集时的结构化标记触发。
pub fn needed(post: &StoredPost) -> bool {
    eligible(post) && without_media_links(&post.text, &post.short_urls).trim().is_empty()
}

fn valid_id(id: &str) -> bool {
    !id.starts_with('0') && id_number(id).is_some()
}

fn canonical(url: &str) -> bool {
    url.strip_prefix("https://x.com/")
        .and_then(|path| path.split_once("/status/"))
        .is_some_and(|(name, id)| valid_username(name) && valid_id(id))
}

#[derive(Clone, Debug)]
pub struct Capture {
    python: PathBuf,
    browsers: Option<PathBuf>,
}

impl Capture {
    pub fn new(python: PathBuf) -> Self {
        Self { python, browsers: None }
    }

    /// 独立指定浏览器安装目录，不复用管理员的主目录或浏览器资料。
    pub fn with_browsers(mut self, path: PathBuf) -> Self {
        self.browsers = Some(path);
        self
    }

    pub async fn capture(&self, post_url: &str) -> Result<Upload, &'static str> {
        if !self.python.is_absolute()
            || !canonical(post_url)
            || self.browsers.as_ref().is_some_and(|path| !path.is_absolute())
        {
            return Err(UNAVAILABLE);
        }
        #[cfg(any(target_os = "linux", target_os = "macos"))]
        return renderer::run(self.clone(), post_url.to_owned()).await;
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        Err(UNAVAILABLE)
    }
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
mod renderer {
    use std::{
        env,
        fs::{self, DirBuilder, File, OpenOptions},
        io::{self, Read, Seek, SeekFrom, Write},
        os::unix::fs::{DirBuilderExt, OpenOptionsExt},
        path::PathBuf,
        process::{Command, Stdio},
        sync::{Arc, mpsc},
        time::{Duration, Instant},
    };

    use tokio::sync::Semaphore;

    use super::{Capture, UNAVAILABLE, Upload};
    use crate::store::new_id;

    // 浏览器很占内存。不要让排队的截图挤占投递时限。
    static SLOT: Semaphore = Semaphore::const_new(1);
    const LIMIT: Duration = Duration::from_secs(18);
    const TIMEOUT: &str = "capture_timeout";

    pub(super) async fn run(config: Capture, url: String) -> Result<Upload, &'static str> {
        let slot = SLOT.try_acquire().map_err(|_| "capture_busy")?;
        let (keep_alive, cancel) = mpsc::channel::<()>();
        let job = tokio::task::spawn_blocking(move || {
            let _slot = slot;
            supervise(config, &url, cancel).unwrap_or(Err(UNAVAILABLE))
        });
        let result = tokio::time::timeout(LIMIT, job).await;
        // 超时或整个 future 被取消时，接收端也能看到断开。清理完才归还名额。
        drop(keep_alive);
        result.map_err(|_| TIMEOUT)?.map_err(|_| UNAVAILABLE)?
    }

    struct Scratch(PathBuf);

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn supervise(
        config: Capture,
        url: &str,
        cancel: mpsc::Receiver<()>,
    ) -> io::Result<Result<Upload, &'static str>> {
        let path = env::temp_dir().canonicalize()?.join(format!("papervane-{}", new_id()));
        DirBuilder::new().mode(0o700).create(&path)?;
        let scratch = Scratch(path);
        // 启动前就解除文件名关联。上传结束后最后一个句柄关闭，截图自动消失。
        let output = scratch.0.join("post.jpg");
        let file = OpenOptions::new().read(true).write(true).create_new(true).mode(0o600).open(&output)?;
        fs::remove_file(output)?;
        let mut command = Command::new(config.python);
        command
            .args(["-IB", "-c", include_str!("capture.py")])
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", &scratch.0)
            .env("TMPDIR", &scratch.0)
            .current_dir(&scratch.0)
            .stdin(Stdio::piped())
            .stdout(file.try_clone()?)
            .stderr(Stdio::null());
        if let Some(path) = config
            .browsers
            .or_else(|| env::var_os("PLAYWRIGHT_BROWSERS_PATH").map(PathBuf::from))
            .filter(|p| p.is_absolute())
        {
            command.env("PLAYWRIGHT_BROWSERS_PATH", path);
        }

        if cancel.try_recv() != Err(mpsc::TryRecvError::Empty) {
            return Ok(Err(TIMEOUT));
        }
        let mut child = command.spawn()?;
        let mut pipe = child.stdin.take().expect("piped stdin");
        let mut result = Err(UNAVAILABLE);
        if writeln!(pipe, "{url}").is_ok() {
            let start = Instant::now();
            loop {
                match child.try_wait() {
                    Ok(Some(status)) => {
                        return Ok(match status.code() {
                            Some(0) => upload(file),
                            Some(10) => Err("capture_login_required"),
                            Some(11) => Err(TIMEOUT),
                            _ => Err(UNAVAILABLE),
                        });
                    }
                    Ok(None) => {}
                    Err(_) => break,
                }
                if cancel.recv_timeout(Duration::from_millis(40)) != Err(mpsc::RecvTimeoutError::Timeout)
                    || start.elapsed() >= LIMIT
                {
                    result = Err(TIMEOUT);
                    break;
                }
            }
        }
        drop(pipe);
        // 监管进程收到 EOF 后会终止独立会话中的浏览器，再回收渲染进程。
        let end = Instant::now() + Duration::from_secs(1);
        while Instant::now() < end && matches!(child.try_wait(), Ok(None)) {
            std::thread::sleep(Duration::from_millis(20));
        }
        let _ = child.kill();
        let _ = child.wait();
        Ok(result)
    }

    fn upload(mut file: File) -> Result<Upload, &'static str> {
        let size = file.metadata().map_err(|_| UNAVAILABLE)?.len();
        let mut head = [0; 3];
        let mut tail = [0; 2];
        if !(6..=10_000_000).contains(&size)
            || file.rewind().and_then(|_| file.read_exact(&mut head)).is_err()
            || head != [0xff, 0xd8, 0xff]
            || file.seek(SeekFrom::End(-2)).and_then(|_| file.read_exact(&mut tail)).is_err()
            || tail != [0xff, 0xd9]
        {
            return Err(UNAVAILABLE);
        }
        file.rewind().map_err(|_| UNAVAILABLE)?;
        Ok(Upload {
            field: String::new(),
            file: Arc::new(file),
            name: "post.jpg".into(),
            mime: "image/jpeg",
            size,
        })
    }

    #[tokio::test]
    async fn 控制管道取消后回收临时目录并允许下一次截图() {
        use std::os::unix::fs::MetadataExt;
        use tokio::time::{sleep, timeout};

        // 模拟解释器，不依赖本机 Python、浏览器或网络。
        let dir = env::temp_dir().canonicalize().unwrap().join(new_id());
        DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let scratch = Scratch(dir);
        let python = scratch.0.join("fake");
        let script = r#"#!/bin/sh
set -eu
IFS= read -r url
[ "$1" = -IB ] && [ "$2" = -c ] && [ "$#" = 3 ] || exit 12
case "$3" in *"$url"*) exit 12;; esac
[ "$HOME" = "$TMPDIR" ] && [ "$HOME" = "$PWD" ] && [ ! -e post.jpg ] || exit 12
case "$url" in
    */123) printf '%s' "$HOME" > "$PLAYWRIGHT_BROWSERS_PATH/started"; read -r line;;
    */456) printf '\377\330\377123\377\331';;
    */789) printf '\377\330\377truncated';;
    *) exit 10;;
esac
"#;
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o700)
            .open(&python)
            .unwrap()
            .write_all(script.as_bytes())
            .unwrap();
        let capture = Capture::new(python).with_browsers(scratch.0.clone());
        let active = capture.clone();
        let job = tokio::spawn(async move { active.capture("https://x.com/example/status/123").await });
        let marker = scratch.0.join("started");
        let working = timeout(Duration::from_secs(3), async {
            loop {
                if let Ok(path) = fs::read_to_string(&marker)
                    && !path.is_empty()
                {
                    return PathBuf::from(path);
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert!(working.is_dir());
        let url = "https://x.com/example/status/456";
        assert_eq!(capture.capture(url).await.unwrap_err(), "capture_busy");
        job.abort();
        assert!(job.await.unwrap_err().is_cancelled());
        timeout(Duration::from_secs(3), async {
            while SLOT.available_permits() == 0 {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert!(!working.exists());
        let photo = capture.capture(url).await.unwrap();
        assert_eq!((photo.mime, photo.size), ("image/jpeg", 8));
        assert_eq!(photo.file.metadata().unwrap().nlink(), 0);
        assert_eq!(capture.capture("https://x.com/example/status/789").await.unwrap_err(), UNAVAILABLE);
        assert_eq!(
            capture.capture("https://x.com/example/status/999").await.unwrap_err(),
            "capture_login_required"
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 只允许用户名和帖号组成的规范网址() {
        assert!(canonical("https://x.com/Test_1/status/123"));
        for url in [
            "https://x.com/i/web/status/123",
            "https://x.com/@a/status/123",
            "https://x.com/a/status/123?x",
            "https://x.com/a/status/123#x",
            "https://x.com/a/status/123\n",
            "https://x.com/a/status/123/../456",
            "https://x.com/a/status/１２３",
            "https://x.com/a/status/0",
            "https://x.com/a/status/01",
            "https://x.com/a/status/123/photo/1",
            "https://x.com@localhost/a/status/123",
            "https://x.com/abcdefghi1234567/status/123",
            "https://x.com/a/status/123456789012345678901234567890123",
        ] {
            assert!(!canonical(url));
        }
    }

    #[test]
    fn 附件短链不算正文且不信任帖子里的提示语() {
        let mut post = StoredPost {
            id: "post".into(),
            x_post_id: "123".into(),
            source_id: "source".into(),
            author_id: "234".into(),
            conversation_id: None,
            original_id: None,
            restricted: false,
            verified: true,
            text: String::new(),
            short_urls: vec![],
            x_created_at: crate::clock::now(),
            is_reply: false,
            is_quote: false,
            is_repost: false,
            media: vec![],
        };
        assert!(needed(&post));
        post.text = "部分附件需在 X 查看 https://x.com/i/web/status/123".into();
        assert!(!needed(&post));
        post.text = "https://t.co/link".into();
        assert!(!needed(&post));
        post.short_urls.push(post.text.clone());
        assert!(needed(&post));
        assert!(!needed(&StoredPost { restricted: true, ..post.clone() }));
        assert!(!needed(&StoredPost { verified: false, ..post.clone() }));
        assert!(!needed(&StoredPost { is_repost: true, ..post.clone() }));
        assert!(!needed(&StoredPost { original_id: Some("999".into()), ..post.clone() }));
        assert!(!eligible(&StoredPost { x_post_id: "repost:123".into(), ..post }));
    }
}
