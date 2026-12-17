import json
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.api.tests.test_x_integration import JsonResponse
from apps.x_api import XApi, XApiError


def test_initial_timeline_keeps_start_time_on_every_page(monkeypatch):
    replies = iter([
        {'data': [{'id': '2111833015030800733'}], 'meta': {'next_token': 'older'}},
        {'data': [{'id': '2111833015030800732'}], 'meta': {}},
    ])
    urls = []

    def open_request(request, timeout):
        urls.append(request.full_url)
        return JsonResponse(json.dumps(next(replies)).encode())

    monkeypatch.setattr('apps.x_api.urlopen', open_request)
    result = XApi('synthetic').fetch_user_posts('123', start_time='2026-10-18T13:09:07Z')
    assert len(result) == 2
    for url in urls:
        query = parse_qs(urlsplit(url).query)
        assert query['start_time'] == ['2026-10-18T13:09:07Z']
        assert 'since_id' not in query
    assert parse_qs(urlsplit(urls[1]).query)['pagination_token'] == ['older']


@pytest.mark.parametrize('boundary', [{}, {'since_id': '1', 'start_time': '2026-10-18T13:09:07Z'}])
def test_timeline_never_requests_unbounded_or_ambiguous_history(monkeypatch, boundary):
    monkeypatch.setattr('apps.x_api.urlopen', lambda *a, **kw: pytest.fail('No request should be made'))
    with pytest.raises(ValueError):
        XApi('synthetic').fetch_user_posts('123', **boundary)


def test_initial_timeline_page_limit_does_not_return_partial_history(monkeypatch):
    response = JsonResponse(json.dumps({'data': [{'id': '2'}], 'meta': {'next_token': 'more'}}).encode())
    monkeypatch.setattr('apps.x_api.urlopen', lambda *a, **kw: response)
    with pytest.raises(XApiError) as error:
        XApi('synthetic').fetch_user_posts('123', start_time='2026-10-18T13:09:07Z', max_pages=1)
    assert error.value.title == 'compensation_page_limit'


@pytest.mark.parametrize('reset,retry,expected', [
    ('1900000900', None, 900), ('1900000900', '60', 900),
    ('1900000060', '900', 900), ('1900000000', None, None),
    ('1899999999', '60', 60), ('9' * 5000, None, None),
    ('１２３', None, None), ('not-a-time', None, None),
    ('1901000000', None, 86400),
])
def test_rate_reset_and_retry_after_are_bounded_and_sanitized(monkeypatch, reset, retry, expected):
    monkeypatch.setattr('apps.x_api.time.time', lambda: 1900000000.25)
    headers = {'x-rate-limit-reset': reset}
    if retry is not None:
        headers['Retry-After'] = retry
    error = XApi._http_error(HTTPError('https://api.x.com', 429, 'private', headers, BytesIO(b'private')))
    assert error.retry_after == expected
    assert error.title == 'rate_limited'
    assert 'private' not in str(error)


def test_connection_limit_does_not_wait_for_unexhausted_request_window(monkeypatch):
    monkeypatch.setattr('apps.x_api.time.time', lambda: 1900000000)
    error = XApi._http_error(HTTPError('https://api.x.com', 429, 'private', {
        'x-rate-limit-reset': '1900000900', 'x-rate-limit-remaining': '39994',
    }, BytesIO(b'private')))
    assert error.retry_after is None
