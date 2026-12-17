"""Normalize the official X usage schemas without treating unknown values as zero."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re

from apps.x_api import XApiError


def _invalid():
    raise XApiError(None, "invalid_usage_response", "X 官方用量响应格式无效")


def _data(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        _invalid()
    errors = payload.get("errors")
    if errors is not None and not isinstance(errors, list):
        _invalid()
    return payload["data"], bool(errors)


def _count(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,40}", value):
        _invalid()
    return str(int(value))


def _identifier(value):
    if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _invalid()
    return value


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40 or "T" not in value:
        _invalid()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _invalid()
    if parsed.tzinfo is None:
        _invalid()
    try:
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        _invalid()


def parse_tweet_usage(payload):
    data, partial = _data(payload)
    project_id = _identifier(data.get("project_id"))
    usage, cap = _count(data.get("project_usage")), _count(data.get("project_cap"))
    reset = data.get("cap_reset_day")
    if reset is not None and (type(reset) is not int or not 1 <= reset <= 31):
        _invalid()
    daily = data.get("daily_project_usage")
    rows = None
    if daily is not None:
        if not isinstance(daily, dict):
            _invalid()
        daily_project = _identifier(daily.get("project_id"))
        if project_id is not None and daily_project is not None and project_id != daily_project:
            _invalid()
        rows = daily.get("usage")
        if rows is not None:
            if not isinstance(rows, list) or len(rows) > 90:
                _invalid()
            normalized = []
            seen = set()
            for row in rows:
                if not isinstance(row, dict):
                    _invalid()
                stamp = _timestamp(row.get("date"))
                if stamp in seen:
                    _invalid()
                seen.add(stamp)
                count = _count(row.get("usage"))
                partial |= count is None
                normalized.append({"date": stamp, "usage": count})
            rows = sorted(normalized, key=lambda row: row["date"])
    partial |= any(value is None for value in (project_id, usage, cap, reset, rows))
    return {"project_id": project_id, "project_usage": usage, "project_cap": cap,
            "cap_reset_day": reset, "daily_project_usage": rows, "partial": partial}


def _amount(value, *, signed=False):
    if value is None:
        return None
    if type(value) not in (int, float, Decimal):
        _invalid()
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        _invalid()
    if not number.is_finite():
        _invalid()
    if len(number.as_tuple().digits) > 40 or not -18 <= number.as_tuple().exponent <= 20:
        _invalid()
    if abs(number) > Decimal("1e20") or (not signed and number < 0):
        _invalid()
    return format(number, "f")


def parse_credit_usage(payload):
    data, partial = _data(payload)
    total = _amount(data.get("total_balance"))
    prepaid = _amount(data.get("prepaid_balance"), signed=True)
    free = _amount(data.get("free_balance"))
    grants = data.get("free_grants")
    normalized = None
    if grants is not None:
        if not isinstance(grants, list) or len(grants) > 1000:
            _invalid()
        normalized = []
        for grant in grants:
            if not isinstance(grant, dict):
                _invalid()
            amount = _amount(grant.get("amount"))
            expiry = grant.get("expires_at")
            if expiry is not None:
                expiry = _timestamp(expiry)
            partial |= amount is None
            normalized.append({"amount": amount, "expires_at": expiry})
    partial |= any(value is None for value in (total, prepaid, free, normalized))
    return {"currency": "USD", "total_balance": total, "prepaid_balance": prepaid,
            "free_balance": free, "free_grants": normalized, "partial": partial}
