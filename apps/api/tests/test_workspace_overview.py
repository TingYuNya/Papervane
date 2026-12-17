from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from apps.api.app.api import overview
from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, Workspace
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login


@pytest.mark.parametrize(('now', 'zone', 'start', 'end'), [
    ('2026-10-16T16:00:00+00:00', 'Asia/Shanghai', '2026-10-16T16:00:00+00:00', '2026-10-17T16:00:00+00:00'),
    ('2026-03-08T15:00:00+00:00', 'America/New_York', '2026-03-08T05:00:00+00:00', '2026-03-09T04:00:00+00:00'),
])
def test_overview_day_actual_sent_and_safe_shared_observations(client, app, settings, monkeypatch, now, zone, start, end):
    workspace, _, _, _ = seed_history(client, app, settings, 4)
    clock = datetime.fromisoformat(now)
    monkeypatch.setattr(overview, 'utc_now', lambda: clock)
    monkeypatch.setattr(app.state.telemetry, 'snapshot', lambda: dict(observed_at=now,
        collector=dict(availability='fresh', instances=[{'stream_status': 'stale', 'phase': 'running', 'instance_id': 'secret-instance'}]),
        worker=dict(availability='never_observed', instances=[]), queue={'all_workspaces': 1000}, x_requests={'secret': True}))
    with app.state.database.session_factory() as db:
        db.get(Workspace, workspace).timezone = zone
        tasks = list(db.scalars(select(DeliveryTask).order_by(DeliveryTask.id)))
        tasks[0].sent_at = datetime.fromisoformat(start)
        tasks[1].sent_at = datetime.fromisoformat(end)
        tasks[2].sent_at = None
        tasks[3].status = DeliveryTaskStatus.uncertain
        db.commit()
    response = client.get(f'/api/v1/workspaces/{workspace}/overview')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert datetime.fromisoformat(data['day_start'].replace('Z', '+00:00')) == datetime.fromisoformat(start)
    assert datetime.fromisoformat(data['day_end'].replace('Z', '+00:00')) == datetime.fromisoformat(end)
    assert data['sent_today'] == 1 and data['sent_without_time'] == 1
    assert data['delivery_counts']['sent'] == 3 and data['delivery_counts']['uncertain'] == 1
    assert len(data['recent_deliveries']) == 4
    assert [item['status'] for item in data['attention_deliveries']] == ['uncertain']
    assert data['services']['collector'] == 'disconnected'
    assert 'secret' not in response.text and 'all_workspaces' not in response.text
    sent = client.get(f'/api/v1/workspaces/{workspace}/deliveries/page', params={'status': 'sent', 'sent_day': data['day']}).json()
    assert len(sent['items']) == 1
    assert sent['items'][0]['id'] == f'{0:036d}'


def test_overview_scope_limits_and_unavailable_is_not_healthy(client, app, settings, monkeypatch):
    workspace, _, _, _ = seed_history(client, app, settings, 8)
    monkeypatch.setattr(app.state.telemetry, 'snapshot', lambda: dict(observed_at=datetime.now(timezone.utc).isoformat(),
        collector=dict(availability='unavailable', instances=[]), worker=dict(availability='unavailable', instances=[])))
    path = f'/api/v1/workspaces/{workspace}/overview'
    data = client.get(path).json()
    assert len(data['recent_deliveries']) == 5
    assert data['services']['worker'] == 'unavailable'
    other = login(client, settings, 88003)['current_workspace']['id']
    assert client.get(path).status_code == 404
    assert client.get(f'/api/v1/workspaces/{other}/overview').json()['recent_deliveries'] == []


def test_delivery_deep_filters_remain_scoped_and_paginate(client, app, settings):
    workspace, channel, source, _ = seed_history(client, app, settings, 4)
    path = f'/api/v1/workspaces/{workspace}/deliveries/page'
    params = dict(channel_id=channel['id'], source_id=source['id'], limit=2)
    first = client.get(path, params=params).json()
    assert len(first['items']) == 2
    second = client.get(path, params={**params, 'cursor': first['next_cursor']}).json()
    assert len(second['items']) == 2
    target = first['items'][0]['id']
    assert [row['id'] for row in client.get(path, params={'delivery_id': target}).json()['items']] == [target]
    assert client.get(path, params={'channel_id': 'missing'}).json()['items'] == []
    assert client.get(path, params={'source_id': 'missing'}).json()['items'] == []
    assert client.get(path, params={'delivery_id': 'x' * 37}).status_code == 422
    other = login(client, settings, 88004)['current_workspace']['id']
    assert client.get(f'/api/v1/workspaces/{other}/deliveries/page', params={'delivery_id': target}).json()['items'] == []


@pytest.mark.parametrize('change,expected',[('membership',404),('session',401)])
def test_overview_revalidates_access_after_external_observation(client,app,settings,monkeypatch,change,expected):
    from sqlalchemy import delete,update
    from apps.api.app.db import WorkspaceMember,WebSession
    workspace,_,_,_=seed_history(client,app,settings,1)
    def delayed_snapshot():
        with app.state.database.session_factory() as db:
            if change == 'membership':
                db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace))
            else:
                db.execute(update(WebSession).values(revoked_at=datetime.now(timezone.utc)))
            db.commit()
        return dict(observed_at=datetime.now(timezone.utc).isoformat(),
            collector=dict(availability='unavailable',instances=[]),worker=dict(availability='unavailable',instances=[]))
    monkeypatch.setattr(app.state.telemetry,'snapshot',delayed_snapshot)
    response=client.get(f'/api/v1/workspaces/{workspace}/overview')
    assert response.status_code == expected
    assert 'recent_deliveries' not in response.text
