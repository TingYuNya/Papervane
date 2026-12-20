"""Exercise the demo's real routes with an isolated directory and fake send transport."""

import socket

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, TelegramChannel, XPost
from scripts.demo_runtime import prevent_outbound, preview_app
from scripts.sample_posts import PreviewMedia, PreviewTelegram


def test_preview_login_authorization_and_album_without_external_service(tmp_path, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("unexpected network call")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("preview")
    base = "http://127.0.0.1:40922"
    app = preview_app(tmp_path, dist, 40922)
    assert isinstance(app.state.test_delivery_api, PreviewTelegram)
    assert isinstance(app.state.test_media_cache, PreviewMedia)
    with TestClient(app, base_url=base, headers={"Origin": base}) as client:
        assert client.get("/rules").text == "preview"
        assert client.get("/api/unrecognized").status_code == 404
        assert client.get("/", headers={"Host": "example.org"}).status_code == 400
        assert client.post("/api/v1/auth/demo", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 404
        login = client.post("/api/v1/auth/demo").json()
        workspace = login["current_workspace"]["id"]
        path = f"/api/v1/workspaces/{workspace}"
        assert client.put(f"{path}/x-credential", json={}).status_code == 403
        assert client.get(f"{path}/x-credential").status_code == 200
        with app.state.database.session_factory() as db:
            channels = list(db.scalars(select(TelegramChannel.id)))
            results = list(db.execute(select(DeliveryTask.id, DeliveryTask.status, XPost.text)
                                      .join(XPost, DeliveryTask.post_id == XPost.id).order_by(DeliveryTask.created_at)))
        assert len(channels) == 2 and len(results) == 12
        assert results[-2].status == DeliveryTaskStatus.skipped and results[-1].status == DeliveryTaskStatus.sent
        album = next(r for r in results if "十二张模拟照片" in r.text)
        assert all(client.get(f"{path}/channels/{ch}/details").json()["can_manage"] for ch in channels)
        test_path = f"{path}/test-deliveries"
        preview = client.post(test_path, json={"channel_id": channels[0], "source_delivery_id": album.id}).json()
        assert preview["status"] == "prepared" and len(preview["media"]) == 12
        assert len(preview["messages"]) >= 2
        send = f"{test_path}/{preview['id']}/send"
        assert client.post(send, json={"confirmed": False}).status_code == 422
        assert client.post(send, json={"confirmed": True}).json()["status"] == "sent"
        assert client.get(f"{test_path}/{preview['id']}").json()["can_send"] is False


@pytest.mark.parametrize("event", ["socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"])
def test_preview_process_rejects_outbound_io(event):
    with pytest.raises(PermissionError):
        prevent_outbound(event, ())
    prevent_outbound("socket.bind", ())
