from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from redis import Redis
from redis.exceptions import RedisError, ResponseError, TimeoutError as RedisTimeoutError


@dataclass(frozen=True)
class DeliveryQueueError(RuntimeError):
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class DeliveryQueueMessage:
    message_id: str
    task_id: str
    reclaimed: bool = False


class DeliveryQueue(Protocol):
    def enqueue(self, task_id: str) -> str: ...


class DeliveryQueueConsumer(Protocol):
    def ensure_group(self) -> None: ...

    def read_new(self, *, count: int, block_ms: int) -> list[DeliveryQueueMessage]: ...

    def reclaim_stale(self, *, min_idle_ms: int, count: int) -> list[DeliveryQueueMessage]: ...

    def ack(self, message: DeliveryQueueMessage) -> None: ...


_ENQUEUE_SCRIPT = """
local existing = redis.call('HGET', KEYS[2], ARGV[1])
if existing then
  return existing
end
local message_id = redis.call('XADD', KEYS[1], '*', 'task_id', ARGV[1])
redis.call('HSET', KEYS[2], ARGV[1], message_id)
return message_id
"""

_ACK_SCRIPT = """
local acknowledged = redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
local existing = redis.call('HGET', KEYS[2], ARGV[3])
if existing == ARGV[2] then
  redis.call('HDEL', KEYS[2], ARGV[3])
end
redis.call('XDEL', KEYS[1], ARGV[2])
return acknowledged
"""


class RedisDeliveryQueue:
    def __init__(self, redis_url: str, *, stream_name: str) -> None:
        self._client = Redis.from_url(redis_url, decode_responses=True)
        self._stream_name = stream_name
        self._dedupe_key = f"{stream_name}:dedupe"
        self._enqueue_script = self._client.register_script(_ENQUEUE_SCRIPT)

    def enqueue(self, task_id: str) -> str:
        try:
            message_id = self._enqueue_script(keys=[self._stream_name, self._dedupe_key], args=[task_id])
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递队列不可用") from exc
        return str(message_id)

    def close(self) -> None:
        self._client.close()


class RedisDeliveryQueueConsumer:
    def __init__(
        self,
        redis_url: str,
        *,
        stream_name: str,
        group_name: str,
        consumer_name: str,
        block_ms: int | None = None,
    ) -> None:
        redis_options: dict[str, object] = {"decode_responses": True}
        if block_ms is not None:
            redis_options["socket_timeout"] = max(block_ms / 1000 + 10, 15)
        self._client = Redis.from_url(redis_url, **redis_options)
        self._stream_name = stream_name
        self._dedupe_key = f"{stream_name}:dedupe"
        self._group_name = group_name
        self._consumer_name = consumer_name
        self._ack_script = self._client.register_script(_ACK_SCRIPT)

    def ensure_group(self) -> None:
        try:
            self._client.xgroup_create(self._stream_name, self._group_name, id="0-0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise DeliveryQueueError("Redis Consumer Group 初始化失败") from exc
        except RedisError as exc:
            raise DeliveryQueueError("Redis Consumer Group 初始化失败") from exc

    def read_new(self, *, count: int, block_ms: int) -> list[DeliveryQueueMessage]:
        try:
            response = self._client.xreadgroup(
                self._group_name,
                self._consumer_name,
                {self._stream_name: ">"},
                count=count,
                block=block_ms,
            )
        except RedisTimeoutError:
            return []
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递队列读取失败") from exc
        return self._parse_messages(response, reclaimed=False)

    def reclaim_stale(self, *, min_idle_ms: int, count: int) -> list[DeliveryQueueMessage]:
        try:
            response = self._client.xautoclaim(
                self._stream_name,
                self._group_name,
                self._consumer_name,
                min_idle_ms,
                start_id="0-0",
                count=count,
            )
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递队列恢复失败") from exc
        entries = response[1] if isinstance(response, (list, tuple)) and len(response) >= 2 else []
        return self._parse_entries(entries, reclaimed=True)

    def ack(self, message: DeliveryQueueMessage) -> None:
        try:
            self._ack_script(
                keys=[self._stream_name, self._dedupe_key],
                args=[self._group_name, message.message_id, message.task_id],
            )
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递任务确认失败") from exc

    def close(self) -> None:
        self._client.close()

    def _parse_messages(self, response: object, *, reclaimed: bool) -> list[DeliveryQueueMessage]:
        if not isinstance(response, (list, tuple)):
            return []
        messages: list[DeliveryQueueMessage] = []
        for stream in response:
            if not isinstance(stream, (list, tuple)) or len(stream) != 2:
                continue
            messages.extend(self._parse_entries(stream[1], reclaimed=reclaimed))
        return messages

    @staticmethod
    def _parse_entries(entries: object, *, reclaimed: bool) -> list[DeliveryQueueMessage]:
        if not isinstance(entries, (list, tuple)):
            return []
        messages: list[DeliveryQueueMessage] = []
        for entry in entries:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2 or not isinstance(entry[1], dict):
                continue
            message_id = str(entry[0])
            task_id = entry[1].get("task_id")
            if isinstance(task_id, str) and task_id:
                messages.append(DeliveryQueueMessage(message_id=message_id, task_id=task_id, reclaimed=reclaimed))
        return messages
