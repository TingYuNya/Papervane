//! 从接口返回的 JSON 里取值。字段缺失或类型不对时给空值，不报错。

use serde_json::Value;

use super::id_number;
use crate::{clock, clock::Stamp};

pub fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

pub fn clean(value: &Value) -> String {
    text(value).replace('\0', "")
}

pub fn array(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

pub fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
    }
}

/// 第一个有内容的字段。都没有时返回空值。
pub fn first<'a>(value: &'a Value, keys: &[&str]) -> &'a Value {
    keys.iter().map(|key| &value[key]).find(|v| truthy(v)).unwrap_or(&Value::Null)
}

pub fn number_id(value: &Value) -> Option<String> {
    let id = match value {
        Value::String(text) => text.trim().to_owned(),
        Value::Number(number) => number.as_u64()?.to_string(),
        _ => return None,
    };
    id_number(&id).map(|_| id)
}

pub fn stamp(value: &Value) -> Option<Stamp> {
    match value {
        Value::Number(number) => {
            let seconds = number.as_f64().filter(|v| (0.0..=4_102_444_800.0).contains(v))?;
            Stamp::from_timestamp(seconds as i64, 0)
        }
        Value::String(text) => clock::parse_foreign(text),
        _ => None,
    }
}
