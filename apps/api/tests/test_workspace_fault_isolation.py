from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import select

from apps.api.app.db import OperationalAlert, ProviderCredentialState, Workspace, WorkspaceXCredential
from apps.api.tests.test_alert_notifications import scenario  # noqa: F401
from apps.api.tests.test_workspace_resources import login


def test_workspace_auth_alerts_isolate_rotation_and_resolution(request):
    s = request.getfixturevalue("scenario")
    s.service.credential_settings = SimpleNamespace(x_collector_provider="auto")
    with s.database.session_factory() as db:
        for w in ("a", "b"):
            db.add(Workspace(id=w, name=w))
            db.flush()
            db.add(WorkspaceXCredential(workspace_id=w, encrypted_token="unused", token_fingerprint=w * 64))
            db.add(ProviderCredentialState(provider="x", credential_fingerprint=w * 64,
                                           rejected_sequence=1, last_result="authentication_rejected"))
        db.commit()
    s.evaluation["items"] = [
        {"code": "x_authentication_rejected", "workspace_id": w, "since": s.now[0].isoformat()}
        for w in ("a", "b")
    ]
    s.service.run_once()
    s.service.run_once()
    assert len(s.calls) == 4
    with s.database.session_factory() as db:
        alerts = db.scalars(select(OperationalAlert)).all()
        assert len(alerts) == 2 and all(a.active for a in alerts)
        db.get(WorkspaceXCredential, "a").token_fingerprint = "c" * 64
        row = db.get(ProviderCredentialState, ("x", "b" * 64))
        row.success_sequence, row.last_result = 2, "success"
        db.commit()
    s.evaluation["items"] = []
    s.service.run_once()
    with s.database.session_factory() as db:
        resolutions = {a.detail["workspace_id"]: a.resolution for a in db.scalars(select(OperationalAlert))}
        assert resolutions == {"a": "not_required", "b": "condition_cleared"}
    assert len(s.calls) == 6  # Only current, healthy credentials get a recovery notice.
    assert not any(w * 64 in str(s.calls) for w in ("a", "b", "c"))


def test_overview_does_not_use_another_workspaces_healthy_stream(client, app, settings):
    identity = login(client, settings, 71191)
    space = identity["current_workspace"]["id"]
    settings.x_collector_provider = "auto"
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=space, encrypted_token="unused", token_fingerprint="a" * 64))
        db.commit()
    observed = datetime.now(timezone.utc).isoformat()
    instances = [
        {"workspace_id": "other", "stream_status": "connected", "phase": "streaming"},
        {"workspace_id": space, "stream_status": "connected", "phase": "stopped"},
        {"phase": "idle", "collector_mode": "polling", "last_heartbeat_at": observed},
    ]
    app.state.telemetry.snapshot = lambda: {
        "observed_at": observed, "collector": {"availability": "fresh", "instances": instances},
        "worker": {"availability": "fresh", "instances": []},
    }
    response = client.get(f"/api/v1/workspaces/{space}/overview")
    assert response.status_code == 200
    assert response.json()["services"]["collector"] == "disconnected"
    assert "other" not in response.text
    instances[1]["phase"] = "streaming"
    assert client.get(f"/api/v1/workspaces/{space}/overview").json()["services"]["collector"] == "connected"
