from decimal import Decimal

import pytest

from apps.x_api import XApiError
from apps.x_usage import parse_credit_usage, parse_tweet_usage


def tweets(**changes):
    return {"data": {"project_id": "123", "project_usage": "42", "project_cap": "100",
                     "cap_reset_day": 15, "daily_project_usage": {"project_id": "123", "usage": [
                         {"date": "2026-10-16T00:00:00Z", "usage": "12"}]}, **changes}}


def test_current_official_schema_keeps_large_counts_exact_and_unknown_distinct():
    value = parse_tweet_usage(tweets(project_usage="900719925474099312345"))
    assert value["project_usage"] == "900719925474099312345"
    assert value["daily_project_usage"][0]["usage"] == "12"
    assert not value["partial"]
    assert parse_tweet_usage(tweets(project_cap=None))["project_cap"] is None
    assert parse_tweet_usage(tweets(project_cap="0"))["project_cap"] == "0"
    partial = tweets(daily_project_usage={"usage": [{"date": "2026-10-16T00:00:00Z", "usage": None}]})
    partial["errors"] = [{"detail": "must never reach the UI"}]
    parsed = parse_tweet_usage(partial)
    assert parsed["partial"] and parsed["daily_project_usage"][0]["usage"] is None
    assert "errors" not in parsed


@pytest.mark.parametrize("changes", [
    {"project_usage": True}, {"project_usage": 42}, {"project_usage": "-1"},
    {"project_cap": "NaN"}, {"cap_reset_day": True}, {"cap_reset_day": 32},
    {"daily_project_usage": [{"date": "2026-10-16", "tweets_consumed": 12}]},
    {"daily_project_usage": {"project_id": "456", "usage": []}},
    {"daily_project_usage": {"usage": [{"date": "2026-10-16", "usage": "2"}]}},
    {"daily_project_usage": {"usage": [{"date": "2026-10-16T00:00:00", "usage": "2"}]}},
])
def test_malformed_or_legacy_conflicting_schema_is_not_displayed_as_usage(changes):
    with pytest.raises(XApiError, match="invalid_usage_response"):
        parse_tweet_usage(tweets(**changes))


def test_credit_balances_preserve_negative_prepaid_and_unknown_expiry():
    result = parse_credit_usage({"data": {"total_balance": Decimal("2.31"), "prepaid_balance": Decimal("-0.12"),
        "free_balance": Decimal("2.43"), "free_grants": [{"amount": Decimal("2.43")}]}})
    assert result == {"currency": "USD", "total_balance": "2.31", "prepaid_balance": "-0.12",
        "free_balance": "2.43", "free_grants": [{"amount": "2.43", "expires_at": None}], "partial": False}
    assert parse_credit_usage({"data": {}})["total_balance"] is None
    assert parse_credit_usage({"data": {}})["partial"]


@pytest.mark.parametrize("value", [True, "1.25", float("nan"), float("inf"), -1, 10**21])
def test_credit_invalid_balance_is_not_coerced_or_rendered(value):
    with pytest.raises(XApiError):
        parse_credit_usage({"data": {"total_balance": value}})


@pytest.mark.parametrize("payload", [{}, {"data": None}, {"errors": [{"detail": "secret"}]}, {"data": {}, "errors": "bad"}])
def test_error_only_response_is_unknown_not_zero(payload):
    with pytest.raises(XApiError) as error:
        parse_tweet_usage(payload)
    assert "secret" not in str(error.value)


def test_project_id_is_not_assumed_numeric_and_dates_normalize_to_utc():
    value = parse_tweet_usage(tweets(project_id='project:alpha', daily_project_usage={
        'project_id':'project:alpha','usage':[{'date':'2026-10-16T08:00:00+08:00','usage':'1'}]}))
    assert value['project_id'] == 'project:alpha'
    assert value['daily_project_usage'][0]['date'] == '2026-10-16T00:00:00+00:00'
    with pytest.raises(XApiError):
        parse_tweet_usage(tweets(daily_project_usage={'usage':[
            {'date':'2026-10-16T08:00:00+08:00','usage':'1'}, {'date':'2026-10-16T00:00:00Z','usage':'1'}]}))


@pytest.mark.parametrize('value', [Decimal('1e-99999999'), Decimal('1e99999999'), Decimal('0.1234567890123456789')])
def test_extreme_decimal_exponents_are_rejected_without_expanding(value):
    with pytest.raises(XApiError):
        parse_credit_usage({'data':{'total_balance':value}})
