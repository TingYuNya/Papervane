"""Fictional public-feed fixtures used by the local preview and acceptance tests."""

from __future__ import annotations

import io
from itertools import count
from datetime import datetime, timedelta, timezone

from apps.bot.telegram_api import TelegramUpload
from apps.x_api import XPostEnvelope


def examples(now: datetime | None = None) -> list[tuple[str, XPostEnvelope]]:
    current = now or datetime.now(timezone.utc)
    examples: list[tuple[str, XPostEnvelope]] = []

    def add(label, text, *, includes=None, **extra):
        post = {
            "id": str(800001 + len(examples)),
            "author_id": "70001",
            "created_at": (current - timedelta(minutes=18 - len(examples))).isoformat(),
            "text": text,
            **extra,
        }
        examples.append((label, XPostEnvelope(data=post, includes=includes or {})))

    parent = {"id": "60001", "author_id": "70002", "text": "没有望远镜，可以看见流星吗？"}
    origin = {"tweets": [parent], "users": [{"id": "70002", "username": "night_demo"}]}
    add("原创", "今晚 20:30 一起看星星。请带好外套，尽量避开路灯。")
    add("回复", "可以。流星划过的范围很大，用肉眼观察更合适。",
        referenced_tweets=[{"type": "replied_to", "id": parent["id"]}], includes=origin)
    add("引用", "这是今晚收到最多的问题。", referenced_tweets=[{"type": "quoted", "id": parent["id"]}],
        includes=origin)
    add("转帖", "", referenced_tweets=[{"type": "retweeted", "id": parent["id"]}], includes=origin)
    add("投票", "下次观测，你最想看什么？", attachments={"poll_ids": ["91"]},
        includes={"polls": [{"id": "91", "voting_status": "closed", "options": [
            {"position": 1, "label": "月面环形山", "votes": 24},
            {"position": 2, "label": "土星环", "votes": 36},
            {"position": 3, "label": "星团", "votes": 12},
        ]}]})
    add("文章", "新手观星手册已整理完毕。", article={
        "title": "如何准备第一次观星",
        "plain_text": "提前选好安全的观测位置，确认天气。到达后关掉白光手电，给眼睛留出适应黑暗的时间。",
    })
    add("长文", "简短预告", note_tweet={"text": "星空观测日志 🌙\n\n" + "\n".join(
        f"第 {i:02} 次记录 · 夜色渐深，云层散去。我们轮流把眼睛从目镜旁移开，在纸上标注星点的位置。"
        for i in range(1, 107))})
    media = [{"media_key": f"3_{n}", "type": "photo", "alt_text": f"模拟星空相片 {n}",
              "url": f"https://pbs.twimg.com/media/PapervaneDemo{n}.jpg"} for n in range(1, 13)]
    add("多图", "十二张模拟照片会依序分批。仅用来演示相册排版，不下载真实图片。",
        attachments={"media_keys": [m["media_key"] for m in media]}, includes={"media": media})
    mixed = [media[0], {"media_key": "7_13", "type": "video", "variants": [
        {"content_type": "video/mp4", "url": "https://video.twimg.com/ext_tw_video/demo.mp4", "bit_rate": 1024}
    ]}, {"media_key": "16_14", "type": "animated_gif", "variants": [
        {"content_type": "video/mp4", "url": "https://video.twimg.com/tweet_video/demo.mp4"}
    ]}]
    add("混合媒体", "照片、视频和动图放在同一条帖子里。", attachments={"media_keys": [m["media_key"] for m in mixed]},
        includes={"media": mixed})
    add("仅有链接", "观测活动的公开链接 https://example.org/sky", entities={
        "urls": [{"url": "https://example.org/sky", "expanded_url": "https://example.org/sky"}]})
    add("异常跳过", "这条模拟任务在发送前超时，之后的消息仍会继续。")
    add("正常下一条", "下一条已成功处理。下次观测见！")
    return examples


class PreviewTelegram:
    """The only supported transport is an in-memory acknowledgement."""

    def __init__(self) -> None:
        self.ids = count(1)

    def call(self, method, **params):
        if method not in {"sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendMediaGroup"}:
            raise ValueError("unsupported preview operation")
        size = len(params["media"]) if method == "sendMediaGroup" else 1
        receipts = [{"message_id": next(self.ids), "chat": {"id": params["chat_id"]}} for _ in range(size)]
        return receipts if method == "sendMediaGroup" else receipts[0]


class PreviewMedia:
    download_timeout_seconds = 5

    @staticmethod
    def prepare(url, media_type, *, deadline):
        # No network or local file is consulted. This stand-in never leaves the process.
        return TelegramUpload(io.BytesIO(b"preview"), "preview.bin", "application/octet-stream", 7)
