from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from apps.api.app.main import create_app


def test_live_health_only_reports_process_liveness(client) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive", "service": "api"}


def test_ready_health_checks_database(client) -> None:
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "service": "api", "checks": {"database": "ready"}}


def test_ready_returns_503_when_database_is_unavailable(client, app, monkeypatch) -> None:
    def fail_connection() -> None:
        raise OperationalError("SELECT 1", {}, RuntimeError("database down"))

    monkeypatch.setattr(app.state.database, "check_connection", fail_connection)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["detail"]["checks"] == {"database": "unavailable"}


def test_public_system_status_is_minimal(client) -> None:
    response = client.get("/api/v1/system/status")
    assert response.status_code == 200
    assert response.json() == {
        "service": "api",
        "status": "available",
        "mode": "authenticated_dashboard",
        "external_delivery": "available",
        "x_collector_provider": "fxtwitter",
        "x_credentials_required": False,
    }


def test_global_x_token_alone_does_not_enable_workspace_delivery(settings) -> None:
    configured = settings.model_copy(update={"x_collector_provider": "x_api", "x_api_bearer_token": "configured-x-token"})
    app = create_app(configured)
    with TestClient(app) as client:
        response = client.get("/api/v1/system/status")

    assert response.status_code == 200
    assert response.json()["external_delivery"] == "configuration_pending"
    assert response.json()["x_credentials_required"] is True


def test_cors_allows_credentials_only_for_explicit_origin(client) -> None:
    response = client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "POST" in response.headers["access-control-allow-methods"]

    blocked = client.options(
        "/api/v1/auth/me",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert blocked.status_code == 400
    assert "access-control-allow-origin" not in blocked.headers
