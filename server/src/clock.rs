//! 时间换算。数据文件里只存 UTC 文本，展示时再转成北京时间。

use chrono::{DateTime, Duration, FixedOffset, NaiveDateTime, SecondsFormat, TimeZone, Utc};

pub type Stamp = DateTime<Utc>;

const FORMAT: &str = "%Y-%m-%d %H:%M:%S%.6f";

pub fn now() -> Stamp {
    Utc::now()
}

/// 写入数据文件的文本。位数固定，所以文本顺序就是时间顺序。
pub fn text(stamp: Stamp) -> String {
    stamp.format(FORMAT).to_string()
}

pub fn now_text() -> String {
    text(now())
}

pub fn parse(value: &str) -> Option<Stamp> {
    NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f").ok().map(|naive| naive.and_utc())
}

pub fn seconds(count: i64) -> Duration {
    Duration::seconds(count)
}

pub fn beijing(stamp: Stamp) -> DateTime<FixedOffset> {
    // 中国大陆全年 UTC+8，不实行夏令时，无需附带时区数据库。
    let zone = FixedOffset::east_opt(8 * 3600).expect("固定时差有效");
    zone.from_utc_datetime(&stamp.naive_utc())
}

pub fn beijing_minute(stamp: Stamp) -> String {
    beijing(stamp).format("%Y-%m-%d %H:%M").to_string()
}

/// X 相关接口用过三种时间写法：ISO 8601、推特旧格式、RFC 2822。
pub fn parse_foreign(value: &str) -> Option<Stamp> {
    let value = value.trim();
    DateTime::parse_from_rfc3339(value)
        .or_else(|_| DateTime::parse_from_str(value, "%a %b %d %H:%M:%S %z %Y"))
        .or_else(|_| DateTime::parse_from_rfc2822(value))
        .ok()
        .map(|stamp| stamp.with_timezone(&Utc))
}

pub fn iso(stamp: Stamp) -> String {
    stamp.to_rfc3339_opts(SecondsFormat::Secs, true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn 文本顺序等于时间顺序并可还原() {
        let early = Utc.with_ymd_and_hms(2026, 12, 23, 1, 2, 3).unwrap();
        let late = early + Duration::microseconds(5);
        assert!(text(early) < text(late));
        assert_eq!(parse(&text(late)), Some(late));
        assert_eq!(text(early), "2026-12-23 01:02:03.000000");
        assert_eq!(beijing_minute(early), "2026-12-23 09:02");
    }

    #[test]
    fn 认得三种外部时间写法() {
        let expected = Utc.with_ymd_and_hms(2026, 12, 23, 1, 2, 3).unwrap();
        for value in
            ["2026-12-23T01:02:03Z", "Wed Dec 23 01:02:03 +0000 2026", "Wed, 23 Dec 2026 01:02:03 +0000"]
        {
            assert_eq!(parse_foreign(value), Some(expected), "{value}");
        }
        assert_eq!(parse_foreign("昨天"), None);
    }
}
