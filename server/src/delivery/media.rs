//! 附件下载与缓存。先存到本地再上传，避免 Telegram 自己抓取时失败。

use std::{
    fs::{self, File},
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, SystemTime},
};

use anyhow::{Context, Result};
use reqwest::{Client, StatusCode, header, redirect::Policy};
use sha2::{Digest, Sha256};

use super::compose::Kind;
use crate::{Fut, source::fxtwitter::media_url, store::new_id, telegram::Upload};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MediaError {
    pub code: &'static str,
    pub retryable: bool,
}

const fn fatal(code: &'static str) -> MediaError {
    MediaError { code, retryable: false }
}

const fn temporary(code: &'static str) -> MediaError {
    MediaError { code, retryable: true }
}

pub trait MediaStore: Send + Sync {
    fn prepare<'a>(&'a self, url: &'a str, kind: Kind) -> Fut<'a, Result<Upload, MediaError>>;
}

pub struct MediaCache {
    client: Client,
    directory: PathBuf,
    ttl: Duration,
    max_bytes: u64,
}

impl MediaCache {
    pub fn new(directory: PathBuf, ttl: Duration, max_bytes: u64, timeout: Duration) -> Result<Self> {
        fs::create_dir_all(&directory).context("无法创建附件缓存目录")?;
        // 媒体域名写死在 `media_url` 里，且要求证书有效，所以不会被引到内网地址。
        let client = Client::builder()
            .user_agent(concat!("Papervane/", env!("CARGO_PKG_VERSION")))
            .connect_timeout(Duration::from_secs(8))
            .timeout(timeout)
            .redirect(Policy::none())
            .pool_max_idle_per_host(1)
            .pool_idle_timeout(Duration::from_secs(20))
            .build()?;
        let cache = Self { client, directory, ttl, max_bytes };
        // 上次中断留下的半截文件。
        for entry in fs::read_dir(&cache.directory)?.flatten() {
            if entry.path().extension().is_some_and(|ext| ext == "part") {
                let _ = fs::remove_file(entry.path());
            }
        }
        Ok(cache)
    }

    async fn fetch(&self, url: &str, kind: Kind) -> Result<Upload, MediaError> {
        let url = media_url(url).ok_or(fatal("media_url_invalid"))?;
        let limit = if kind == Kind::Photo { 10_000_000 } else { 50_000_000 }.min(self.max_bytes);
        let digest = Sha256::digest(format!("{}\0{url}", kind.name()));
        let name: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
        let path = self.directory.join(format!("{name}.media"));
        if let Ok(upload) = open(&path, kind, limit) {
            return Ok(upload);
        }
        let part = Part(self.directory.join(format!("{}.part", new_id())));
        self.download(url.as_str(), limit, &part.0).await?;
        // 先验明格式，再放进缓存。
        open(&part.0, kind, limit)?;
        self.clean(fs::metadata(&part.0).map_or(0, |meta| meta.len()));
        fs::rename(&part.0, &path).map_err(|_| temporary("media_cache_error"))?;
        open(&path, kind, limit)
    }

    async fn download(&self, url: &str, limit: u64, path: &Path) -> Result<(), MediaError> {
        let network = |error: reqwest::Error| {
            temporary(if error.is_timeout() { "media_timeout" } else { "media_network_error" })
        };
        let mut response =
            self.client.get(url).header(header::ACCEPT_ENCODING, "identity").send().await.map_err(network)?;
        let status = response.status();
        if status != StatusCode::OK {
            let retryable = status == StatusCode::TOO_MANY_REQUESTS || status.is_server_error();
            return Err(MediaError { code: "media_http_error", retryable });
        }
        let expected = response.content_length();
        if expected.is_some_and(|size| size == 0 || size > limit) {
            return Err(fatal("media_size_invalid"));
        }
        let disk = |_| temporary("media_cache_error");
        let mut file = File::create_new(path).map_err(disk)?;
        let mut size = 0;
        while let Some(chunk) = response.chunk().await.map_err(network)? {
            size += chunk.len() as u64;
            if size > limit {
                return Err(fatal("media_size_invalid"));
            }
            file.write_all(&chunk).map_err(disk)?;
        }
        if size == 0 || expected.is_some_and(|expected| expected != size) {
            return Err(temporary("media_length_invalid"));
        }
        Ok(())
    }

    /// 删掉过期的，再从最旧的删起，直到放得下新文件。正在上传的文件已经打开，删除不影响它。
    fn clean(&self, incoming: u64) {
        let Ok(entries) = fs::read_dir(&self.directory) else { return };
        let mut files: Vec<(SystemTime, u64, PathBuf)> = entries
            .flatten()
            .filter(|entry| entry.path().extension().is_some_and(|ext| ext == "media"))
            .filter_map(|entry| {
                let meta = entry.metadata().ok()?;
                Some((meta.modified().ok()?, meta.len(), entry.path()))
            })
            .collect();
        files.sort();
        let mut total = incoming + files.iter().map(|(_, size, _)| size).sum::<u64>();
        for (modified, size, path) in files {
            let expired = modified.elapsed().is_ok_and(|age| age > self.ttl);
            if (expired || total > self.max_bytes) && fs::remove_file(path).is_ok() {
                total -= size;
            }
        }
    }
}

impl MediaStore for MediaCache {
    fn prepare<'a>(&'a self, url: &'a str, kind: Kind) -> Fut<'a, Result<Upload, MediaError>> {
        Box::pin(self.fetch(url, kind))
    }
}

/// 下载中的临时文件。无论成功、失败还是被打断，离开作用域就清掉。
struct Part(PathBuf);

impl Drop for Part {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn open(path: &Path, kind: Kind, limit: u64) -> Result<Upload, MediaError> {
    let failed = |_| temporary("media_cache_error");
    let mut file = File::open(path).map_err(failed)?;
    let size = file.metadata().map_err(failed)?.len();
    if size == 0 || size > limit {
        return Err(fatal("media_size_invalid"));
    }
    let mut head = Vec::new();
    Read::by_ref(&mut file).take(4096).read_to_end(&mut head).map_err(failed)?;
    let (mime, extension) = sniff(&head, kind).ok_or(fatal("media_type_invalid"))?;
    Ok(Upload { field: String::new(), file: Arc::new(file), name: format!("media.{extension}"), mime, size })
}

/// 看文件头判断真实格式，不信扩展名。
fn sniff(head: &[u8], kind: Kind) -> Option<(&'static str, &'static str)> {
    if kind == Kind::Photo {
        return if head.starts_with(b"\xff\xd8\xff") {
            Some(("image/jpeg", "jpg"))
        } else if head.starts_with(b"\x89PNG\r\n\x1a\n") {
            Some(("image/png", "png"))
        } else {
            None
        };
    }
    if kind == Kind::Animation && (head.starts_with(b"GIF87a") || head.starts_with(b"GIF89a")) {
        return Some(("image/gif", "gif"));
    }
    if head.get(4..8)? != b"ftyp" {
        return None;
    }
    // HEIC、AVIF 图片与 MP4 用同一种容器，要看品牌标记区分。
    let length = u32::from_be_bytes(head.get(..4)?.try_into().ok()?) as usize;
    let brands = head.get(8..length)?.as_chunks::<4>().0;
    let has = |names: &[&[u8; 4]]| brands.iter().any(|brand| names.contains(&brand));
    let video = has(&[
        b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ",
        b"MSNV",
    ]);
    let image = has(&[b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"]);
    (video && !image).then_some(("video/mp4", "mp4"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 按文件头识别格式() {
        let mp4 = b"\0\0\0\x18ftypmp42\0\0\0\0isommp42....";
        let heic = b"\0\0\0\x18ftypheic\0\0\0\0mif1isom....";
        assert_eq!(sniff(mp4, Kind::Video), Some(("video/mp4", "mp4")));
        assert_eq!(sniff(heic, Kind::Video), None);
        assert_eq!(sniff(b"GIF89a", Kind::Animation), Some(("image/gif", "gif")));
        assert_eq!(sniff(b"GIF89a", Kind::Video), None);
        assert_eq!(sniff(b"<html>", Kind::Photo), None);
        assert_eq!(sniff(b"\0\0\0\xffftyp", Kind::Video), None);
    }

    #[tokio::test]
    async fn 命中缓存不联网且清理按容量进行() {
        crate::install_tls();
        let dir = std::env::temp_dir().join(format!("papervane-{}", new_id()));
        let cache =
            MediaCache::new(dir.clone(), Duration::from_secs(60), 30, Duration::from_secs(1)).unwrap();
        let url = "https://pbs.twimg.com/media/a.jpg";
        let digest = Sha256::digest(format!("photo\0{url}"));
        let name: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
        fs::write(dir.join(format!("{name}.media")), b"\xff\xd8\xff12345").unwrap();
        assert_eq!(cache.fetch(url, Kind::Photo).await.unwrap().size, 8);
        assert_eq!(
            cache.fetch("https://evil.example/a.jpg", Kind::Photo).await.unwrap_err().code,
            "media_url_invalid"
        );
        cache.clean(25);
        assert_eq!(fs::read_dir(&dir).unwrap().count(), 0);
        fs::remove_dir_all(dir).unwrap();
    }
}
