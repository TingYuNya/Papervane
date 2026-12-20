from collections.abc import Iterator
from pathlib import Path
import os

import pytest
from fastapi.testclient import TestClient

from apps.api.app.config import Settings
from apps.api.app.config import get_settings

# Test collection imports the ASGI app; isolate its module-level Settings too.
Settings.model_config["env_file"] = None
for key in list(os.environ):
    if key.lower() in Settings.model_fields:
        os.environ.pop(key)
get_settings.cache_clear()

from apps.api.app.db import Base
from apps.api.app.main import create_app


@pytest.fixture(autouse=True)
def offline_capture(monkeypatch, request):
    # The browser-specific tests provide their own isolated transport.
    if request.path.name == "test_post_capture.py":
        return
    from apps.worker import post_capture

    def unavailable(_url):
        raise post_capture.CaptureUnavailable("capture_unavailable")

    monkeypatch.setattr(post_capture, "capture_post", unavailable)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        app_env="development",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        cors_origins="http://localhost:5173",
        session_cookie_secure=False,
        session_cookie_samesite="lax",
        demo_auth_enabled=True,
        telegram_bot_token="test-bot-token-not-a-real-secret",
        telegram_init_data_max_age_seconds=3600,
        x_api_bearer_token="",
    )


@pytest.fixture
def app(settings: Settings):
    application = create_app(settings)
    Base.metadata.create_all(application.state.database.engine)
    from sqlalchemy.orm import Session
    from apps.api.app.db import PlatformPolicy
    with Session(application.state.database.engine) as db:
        db.add(PlatformPolicy(id=1))
        db.commit()
    yield application
    application.state.database.dispose()


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost:5173"}) as test_client:
        yield test_client
