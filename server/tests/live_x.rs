//! 联网核对 X 公开接口的返回格式。只读，默认不跑：
//! `cargo test --test live_x -- --ignored`

use papervane::source::{PostSource, Query, SourceError, content, fxtwitter::FxTwitter};

#[tokio::test]
#[ignore = "需要联网"]
async fn 公开接口仍能读懂() {
    papervane::install_tls();
    let source = FxTwitter::new("https://api.fxtwitter.com").unwrap();
    let user = source.lookup("nasa").await.unwrap();
    assert_eq!(user.username, "nasa");
    let mut query = Query {
        user_id: user.id,
        username: user.username,
        since_id: None,
        start: Some(papervane::clock::now() - chrono::Duration::days(30)),
        cursor: None,
    };
    let (mut posts, mut media) = (0, 0);
    for _ in 0..2 {
        let page = source.timeline(&query).await.unwrap();
        for post in &page.posts {
            let content = content::normalize(post);
            assert!(post.created_at.is_some(), "{} 缺时间", post.id);
            assert!(!content.text.is_empty() || !content.media.is_empty(), "{} 是空的", post.id);
            media += content.media.len();
        }
        posts += page.posts.len();
        println!("本页 {} 条，截断 {}，有下一页 {}", page.posts.len(), page.truncated, page.next.is_some());
        query.cursor = page.next;
        if query.cursor.is_none() {
            break;
        }
    }
    println!("共 {posts} 条，附件 {media} 个");
    assert!(posts > 0 && media > 0);
}

#[tokio::test]
#[ignore = "需要联网"]
async fn 真实账号不会被误判为不存在() {
    papervane::install_tls();
    let source = FxTwitter::new("https://api.fxtwitter.com").unwrap();
    for name in ["github", "BBCWorld", "Reuters", "NASA"] {
        let user = source.lookup(name).await.unwrap();
        let query = Query {
            user_id: user.id,
            username: user.username,
            since_id: None,
            start: Some(papervane::clock::now() - chrono::Duration::days(3)),
            cursor: None,
        };
        let result = source.timeline(&query).await;
        println!("{name}：{:?}", result.as_ref().map(|page| page.posts.len()));
        assert_ne!(result.err(), Some(SourceError::NotFound), "{name}");
    }
    let nobody = source.lookup("zzq_nobody_93x").await;
    assert_eq!(nobody.unwrap_err(), SourceError::NotFound);
}
