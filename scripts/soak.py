"""Long-running offline replay. Uses a private SQLite file, never a real destination."""

from __future__ import annotations

import argparse
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import func, select

from apps.api.app.db import (
    Base, ChannelStatus, Database, DeliveryTask, DeliveryTaskStatus, Subscription, SubscriptionStatus,
    TelegramChannel, TelegramUser, Workspace, WorkspaceXSource, XSource, XSourceStatus,
)
from apps.collector.posts import PostIngestor
from apps.delivery_queue import DeliveryQueueMessage
from apps.worker.service import DeliveryWorkerService
from scripts.sample_posts import PreviewMedia, PreviewTelegram, examples


class Receipts:
    def __init__(self):
        self.count = 0

    def ack(self, _message):
        self.count += 1


class Transport(PreviewTelegram):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def call(self, method, **params):
        self.calls += 1
        return super().call(method, **params)


def initialize(database):
    Base.metadata.create_all(database.engine)
    with database.session_factory.begin() as db:
        space = Workspace(name="模拟空间")
        source = XSource(username="sky_notes_demo", display_name="星空笔记", x_user_id="70001",
                         status=XSourceStatus.active)
        # This exercises throughput. Account pacing is exercised with a fake clock.
        operator = TelegramUser(telegram_id=88008, first_name="模拟管理员", is_platform_admin=True)
        db.add_all([space, source, operator])
        db.flush()
        db.add(WorkspaceXSource(workspace_id=space.id, x_source_id=source.id))
        for i in range(2):
            channel = TelegramChannel(workspace=space, telegram_chat_id=-9901 - i, title="模拟频道",
                                      status=ChannelStatus.active, bot_can_post=True)
            db.add(Subscription(workspace=space, source=source, channel=channel, include_replies=True,
                                created_by_user_id=operator.id,
                                include_reposts=True, status=SubscriptionStatus.active))
        return source.id


def replay(database: Database, *, seconds: int, interval: float, rounds: int | None) -> None:
    source = initialize(database)
    api = Transport()
    receipts = Receipts()
    ingest = PostIngestor()
    worker = DeliveryWorkerService(database.session_factory, receipts, api, media_cache=PreviewMedia())
    index = 0
    max_gap = 0.0
    started = last = time.monotonic()
    templates = examples()
    while True:
        current = time.monotonic()
        max_gap = max(max_gap, current - last)
        last = current
        post_id = str(9900000 + index)
        _, template = templates[index % len(templates)]
        event = replace(template, data={**template.data, "id": post_id})
        with database.session_factory() as db:
            if index % 60 == 0:
                malformed = replace(event, data={"id": post_id, "author_id": "70001"})
                if ingest.persist(db, malformed, source_id=source).post_id is not None:
                    raise RuntimeError("invalid post accepted")
            result = ingest.persist(db, event, source_id=source)
        if len(result.delivery_task_ids) != 2:
            raise RuntimeError("unexpected number of queued tasks")
        before = api.calls
        for i, task_id in enumerate(result.delivery_task_ids):
            message = DeliveryQueueMessage(f"{index + 1}-{i}", task_id)
            if worker.process_message(message) != DeliveryTaskStatus.sent:
                raise RuntimeError("offline delivery did not finish")
            sent = api.calls
            worker.process_message(replace(message, reclaimed=True))
            if api.calls != sent:
                raise RuntimeError("reclaimed task sent twice")
        with database.session_factory() as db:
            delivered = db.scalars(select(DeliveryTask).where(
                DeliveryTask.id.in_(result.delivery_task_ids)
            )).all()
            if len(delivered) != 2 or sum(len(row.receipt_parts or []) for row in delivered) != api.calls - before:
                raise RuntimeError("missing receipt batch")
            for row in delivered:
                if not row.receipt_parts or not all(part["complete"] for part in row.receipt_parts):
                    raise RuntimeError("incomplete receipt")
                ids = [mid for part in row.receipt_parts for mid in part["message_ids"]]
                if not ids or None in ids or ids[0] != row.telegram_message_id or len(ids) != len(set(ids)):
                    raise RuntimeError("receipt identifiers diverged")
            duplicate = ingest.persist(db, event, source_id=source)
            if duplicate.created or duplicate.delivery_task_ids:
                raise RuntimeError("duplicate source event was requeued")
        index += 1
        elapsed = time.monotonic() - started
        finished = index >= rounds if rounds is not None else elapsed >= seconds
        if index % 10 == 0 or index == 1 or finished:
            with database.session_factory() as db:
                count = db.scalar(select(func.count(DeliveryTask.id)).where(
                    DeliveryTask.status == DeliveryTaskStatus.sent))
                if count != index * 2 or receipts.count != index * 4:
                    raise RuntimeError("database or queue acknowledgements diverged")
            print(f"elapsed_s={elapsed:.2f} rounds={index} sent={count} calls={api.calls} "
                  f"max_gap_s={max_gap:.2f} complete={int(finished)}", flush=True)
        if finished:
            return
        if index % 60 == 0:
            database.engine.dispose()
            worker = DeliveryWorkerService(database.session_factory, receipts, api, media_cache=PreviewMedia())
        if rounds is None:
            time.sleep(max(0.0, min(interval - (time.monotonic() - last), seconds - elapsed)))


def main():
    parser = argparse.ArgumentParser(description="隔离环境持续回放，不连接真实服务")
    parser.add_argument("--seconds", type=int, default=86400)
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--rounds", type=int, help="快速回放指定轮数，不计入真实持续时长")
    args = parser.parse_args()
    if args.seconds < 1 or not 0.1 <= args.interval <= 3600 or (args.rounds is not None and args.rounds < 1):
        parser.error("请输入正数，间隔需在 0.1 到 3600 秒之间")
    with TemporaryDirectory(prefix="papervane-soak-") as tmp:
        database = Database(f"sqlite:///{(Path(tmp) / 'offline.sqlite').as_posix()}")
        try:
            replay(database, seconds=args.seconds, interval=args.interval, rounds=args.rounds)
        finally:
            database.dispose()


if __name__ == "__main__":
    main()
