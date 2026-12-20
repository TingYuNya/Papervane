"""Cross-check the API, delivery worker, trial snapshots and audit display on one post."""
import pytest

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, WorkspaceXCredential
from apps.api.tests.test_delivery_worker import (
    FakeDeliveryApi,
    FakeMediaCache,
    build_worker,
)
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.bot.records import _receipts
from apps.collector.posts import PostIngestor
from apps.delivery_queue import DeliveryQueueMessage


class ScopedCache(FakeMediaCache):
    def __init__(self):
        super().__init__()
        self.scopes = []

    def prepare(self, url, media_type, *, deadline=None, scope=None):
        self.scopes.append(scope)
        return super().prepare(url, media_type, deadline=deadline)


@pytest.fixture
def sample(client, app, settings):
    ws, channel, source, _ = activate_pipeline(client, app, settings, telegram_id=49608)
    base = f"/api/v1/workspaces/{ws}"
    with app.state.database.session_factory() as db:
        grant = WorkspaceXCredential(workspace_id=ws, encrypted_token="fixture", token_fingerprint="scope-one")
        db.add(grant)
        db.commit()
        private = envelope(source["id"])
        private.data["text"] = "confidential-only"
        private.includes["media"][1]["alt_text"] = "nonpublic caption"
        result = PostIngestor().persist(db, private, source_id=source["id"], workspace_id=ws,
                                       credential_fingerprint=grant.token_fingerprint, credential_epoch=grant.epoch)
        task_id, = result.delivery_task_ids
        public = envelope(source["id"])
        public.data["text"] = "public-only" * 3
        public.data.pop("attachments")
        PostIngestor().persist(db, public, source_id=source["id"], exclude_workspace_ids={ws})
        task = db.get(DeliveryTask, task_id)
        assert task.variant_id and task.post.text.startswith("public-only")
        return base, ws, channel["id"], source["id"], task_id, task.variant_id


def revoke(app, workspace):
    with app.state.database.session_factory() as db:
        db.get(WorkspaceXCredential, workspace).epoch = "new-grant"
        db.commit()


def test_variant_reads_match_search_and_disappear_on_rotation(client, app, sample):
    base, workspace, channel, source, task, _ = sample
    log = base + "/deliveries/log"
    history = base + "/deliveries/" + task
    draft = {"channel_id": channel, "x_source_id": source, "sample_delivery_id": task}
    trial = {"channel_id": channel, "source_delivery_id": task}
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, task).status = DeliveryTaskStatus.sent
        db.commit()
    app.state.test_delivery_api = FakeDeliveryApi()
    assert not client.get(log, params={"search": "public-only"}).json()["items"]
    match = client.get(log, params={"search": "confidential-only"}).json()
    assert match["counts"]["sent"] == 1 and match["items"][0]["media"][1]["alt_text"] == "nonpublic caption"
    assert client.post(base + "/subscriptions/preview", json=draft).json()["post_text"] == "confidential-only"
    prepared = client.post(base + "/test-deliveries", json=trial).json()
    assert prepared["post_text"] == "confidential-only" and prepared["can_send"]
    revoke(app, workspace)
    result = client.get(log, params={"search": "confidential-only"}).json()
    assert not result["items"] and sum(result["counts"].values()) == 0
    for url in (history, log, base + "/test-deliveries/" + prepared["id"]):
        response = client.get(url)
        assert response.status_code == 200
        for forbidden in ("confidential-only", "nonpublic caption", "public-only", "pbs.twimg.com"):
            assert forbidden not in response.text
    assert not client.get(history).json()["content_available"]
    assert client.post(base + "/subscriptions/preview", json=draft).status_code == 409
    assert client.post(base + "/test-deliveries", json=trial).status_code == 409


@pytest.mark.parametrize("rotate", ["before", "during", "never"])
def test_authorized_worker_uses_scoped_media_and_rechecks_before_send(client, app, sample, rotate):
    base, workspace, _, _, task_id, variant_id = sample
    api, cache = FakeDeliveryApi(), ScopedCache()
    worker, _ = build_worker(app, api, media_cache=cache)
    if rotate == "before":
        revoke(app, workspace)
    elif rotate == "during":
        prepare = cache.prepare

        def rotate_first(*args, **kwargs):
            if not cache.scopes:
                revoke(app, workspace)
            return prepare(*args, **kwargs)

        cache.prepare = rotate_first
    message = DeliveryQueueMessage("17-0", task_id)
    status = worker.process_message(message)
    if rotate != "never":
        assert status == DeliveryTaskStatus.skipped and not api.calls
        assert bool(cache.scopes) == (rotate == "during")
        return
    assert status == DeliveryTaskStatus.sent and cache.scopes == [variant_id, variant_id]
    assert "confidential-only" in str(api.calls) and "public-only" not in str(api.calls)
    item = client.get(base + "/deliveries/" + task_id).json()
    assert item["receipt_parts"][0]["message_ids"] == [101, 102]
    assert "2/2" in _receipts(item)[1]
    assert worker.process_message(message) == DeliveryTaskStatus.sent and len(api.calls) == 1


def test_review_display_does_not_mistake_partial_album_for_success():
    record = {"receipt_parts": [{"expected": 3, "message_ids": [None, 15, None], "complete": False}]}
    lines = _receipts(record)
    assert "⚠" in lines[1] and "1/3" in lines[1] and "#15" in lines[1]
    assert not _receipts({})
