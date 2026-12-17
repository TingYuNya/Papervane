from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.app.api.resources import XSourceCreate
from apps.api.app.config import Settings
from apps.api.app.db import DeliveryTask, DeliveryTaskStatus
from apps.delivery_stats import channel_failure_streaks
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login


@pytest.mark.parametrize('value', ['@OpenAI', 'OpenAI', 'https://x.com/OpenAI',
    'https://www.x.com/OpenAI/?s=21', 'https://twitter.com/OpenAI#profile', 'x.com/OpenAI', 'www.twitter.com/OpenAI'])
def test_source_username_accepts_only_profile_identity(value):
    assert XSourceCreate(username=value).username == 'openai'


@pytest.mark.parametrize('value', ['https://x.com/OpenAI/status/123', 'https://x.com.evil.test/OpenAI',
    'https://x.com@evil.test/OpenAI', 'https://user:password@x.com/OpenAI', 'https://x.com:8443/OpenAI',
    'https://evil.test/OpenAI', 'http://x.com/OpenAI', 'https://x.com/', 'https://x.com/OpenAI/followers'])
def test_source_rejects_non_profile_url(value):
    with pytest.raises(ValidationError):
        XSourceCreate(username=value)


def test_channel_connection_public_configuration_and_membership(client, app, settings, monkeypatch):
    account = login(client, settings, 89111)
    path = f"/api/v1/workspaces/{account['current_workspace']['id']}/channel-connection"
    monkeypatch.setattr(app.state.settings, 'telegram_bot_username', None)
    assert client.get(path).json() == {'bot_url': None}
    monkeypatch.setattr(app.state.settings, 'telegram_bot_username', 'RelayDeskTestBot')
    response = client.get(path)
    assert response.json() == {'bot_url': 'https://t.me/RelayDeskTestBot'}
    assert response.headers['cache-control'] == 'no-store'
    assert 'token' not in response.text
    login(client, settings, 89112)
    assert client.get(path).status_code == 404
    client.cookies.clear()
    assert client.get(path).status_code == 401


def test_bot_username_configuration_is_a_public_name():
    assert Settings(_env_file=None, telegram_bot_username=' @RelayDeskTestBot ').telegram_bot_username == 'RelayDeskTestBot'
    assert Settings(_env_file=None, telegram_bot_username='').telegram_bot_username is None
    for value in ['https://t.me/TestBot', 'token:secret', 'bot/name', 'a?b']:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, telegram_bot_username=value)


def test_failure_streak_is_exact_scoped_and_unknown_breaks_it(client, app, settings):
    workspace, channel, _, _ = seed_history(client, app, settings, 10)
    stamp = datetime(2026, 10, 16, tzinfo=timezone.utc)
    with app.state.database.session_factory() as db:
        tasks = list(db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)))
        for index, task in enumerate(tasks):
            task.updated_at = stamp + timedelta(seconds=index)
            task.status = DeliveryTaskStatus.failed if index >= 4 else DeliveryTaskStatus.sent
        tasks[8].status = DeliveryTaskStatus.skipped
        tasks[9].status = DeliveryTaskStatus.queued
        db.commit()
        rows = db.execute(channel_failure_streaks(workspace_id=workspace)).all()
        assert len(rows) == 1 and rows[0]._mapping['count'] == 4
        assert db.execute(channel_failure_streaks(workspace_id='other')).all() == []
    base = f'/api/v1/workspaces/{workspace}/channels'
    assert client.get(base).json()[0]['consecutive_failures'] == 4
    assert client.get(base + f"/{channel['id']}/details").json()['consecutive_failures'] == 4
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, f'{7:036d}').status = DeliveryTaskStatus.uncertain
        db.commit()
    assert client.get(base).json()[0]['consecutive_failures'] == 0
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, f'{7:036d}').status = DeliveryTaskStatus.skipped
        # Equal timestamps use the same deterministic ID order as the delivery history.
        for task in db.scalars(select(DeliveryTask)):
            task.updated_at = stamp
        db.commit()
    assert client.get(base).json()[0]['consecutive_failures'] == 3
