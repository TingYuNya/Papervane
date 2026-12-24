//! 网页静态文件。没装前端时，除接口外一律 404。

use std::path::{Component, Path, PathBuf};

use axum::{
    extract::State,
    http::{HeaderMap, Method, StatusCode, Uri, header},
    response::{IntoResponse, Response},
};

use super::{App, Failure};

/// 只允许加载本站和 Telegram 官方脚本，只允许 Telegram 网页版内嵌。
const POLICY: &str = "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; \
    img-src 'self' data: blob: https://pbs.twimg.com https://t.me https://*.telegram.org; \
    media-src 'self' https://video.twimg.com; object-src 'none'; base-uri 'none'; form-action 'self'; \
    frame-ancestors 'self' https://web.telegram.org";

pub async fn serve(State(web): App, method: Method, uri: Uri, headers: HeaderMap) -> Response {
    let missing = || Failure(StatusCode::NOT_FOUND, "没有这个地址".into()).into_response();
    let path = uri.path();
    let Some(directory) = &web.config.directory else { return missing() };
    if !matches!(method, Method::GET | Method::HEAD) || path.starts_with("/api/") {
        return missing();
    }
    let Some(relative) = safe(path) else { return missing() };
    // 页面内的地址都由首页处理，带扩展名的才是真正的文件。
    let page = relative.extension().is_none();
    let file = if page { PathBuf::from("index.html") } else { relative };
    // 构建时已经压好一份，直接发送，不占用运行时的内存和算力。
    let accepts = headers.get(header::ACCEPT_ENCODING).and_then(|value| value.to_str().ok());
    let mut packed = None;
    if accepts.is_some_and(|value| value.contains("gzip")) {
        let mut name = directory.join(&file).into_os_string();
        name.push(".gz");
        packed = tokio::fs::read(name).await.ok();
    }
    let compressed = packed.is_some();
    let body = match packed {
        Some(body) => body,
        None => match tokio::fs::read(directory.join(&file)).await {
            Ok(body) => body,
            Err(_) => return missing(),
        },
    };
    // 打包工具给 assets 里的文件名加了内容指纹，可以永久缓存。
    let cache = if file.starts_with("assets") { "public, max-age=31536000, immutable" } else { "no-cache" };
    let mut response =
        ([(header::CONTENT_TYPE, mime(&file)), (header::CACHE_CONTROL, cache)], body).into_response();
    response.headers_mut().insert(header::VARY, header::HeaderValue::from_static("accept-encoding"));
    if compressed {
        response.headers_mut().insert(header::CONTENT_ENCODING, header::HeaderValue::from_static("gzip"));
    }
    if page {
        response
            .headers_mut()
            .insert(header::CONTENT_SECURITY_POLICY, header::HeaderValue::from_static(POLICY));
    }
    response
}

/// 转成目录内的相对路径。含上级目录、隐藏文件或转义字符的一律拒绝。
fn safe(path: &str) -> Option<PathBuf> {
    let relative = Path::new(path.trim_start_matches('/'));
    let plain = |part: Component| match part {
        Component::Normal(name) => name.to_str().is_some_and(|name| !name.starts_with('.')),
        _ => false,
    };
    let allowed = !path.contains(['%', '\\', ':', '\0']) && relative.components().all(plain);
    allowed.then(|| relative.to_owned())
}

fn mime(path: &Path) -> &'static str {
    match path.extension().and_then(|extension| extension.to_str()) {
        Some("html") => "text/html; charset=utf-8",
        Some("js") => "text/javascript; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("svg") => "image/svg+xml",
        Some("png") => "image/png",
        Some("webp") => "image/webp",
        Some("ico") => "image/x-icon",
        Some("woff2") => "font/woff2",
        Some("json" | "webmanifest") => "application/json",
        Some("txt" | "md") => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 不能读到目录外面() {
        for bad in ["/../.env", "/a/../../x", "/.env", "/a/.git/config", "/%2e%2e/x", "/c:\\x", "/a\\..\\x"] {
            assert_eq!(safe(bad), None, "{bad}");
        }
        assert_eq!(safe("/assets/a.js"), Some("assets/a.js".into()));
        assert_eq!(safe("/"), Some("".into()));
    }
}
