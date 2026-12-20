from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Protocol

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError, TimeoutError as RedisTimeoutError
from redis.retry import Retry

from apps.runtime_guard import log_skip

LOGGER = logging.getLogger("delivery-queue")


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


_ENTRY_SCRIPT = """
local function entry_task(id)
  if not id or not string.match(id, '^%d+%-%d+$') then return nil end
  local entries = redis.pcall('XRANGE', KEYS[1], id, id, 'COUNT', 1)
  if entries.err then
    if string.find(entries.err, 'Invalid stream ID', 1, true) then return nil end
    error(entries.err)
  end
  if #entries == 0 then return nil end
  local fields = entries[1][2]
  for n = #fields - 1, 1, -2 do
    if fields[n] == 'task_id' then return fields[n+1] end
  end
end
"""

# The stream and the hash can be evicted or restored independently. Verify
# both the hash and the database hint before creating another stream entry.
_ENQUEUE_SCRIPT = _ENTRY_SCRIPT + """
local existing = redis.call('HGET', KEYS[2], ARGV[1])
if entry_task(existing) == ARGV[1] then
  return existing
end
if ARGV[2] ~= existing and entry_task(ARGV[2]) == ARGV[1] then
  redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
  return ARGV[2]
end
local message_id = redis.call('XADD', KEYS[1], '*', 'task_id', ARGV[1])
redis.call('HSET', KEYS[2], ARGV[1], message_id)
return message_id
"""

_ACK_SCRIPT = _ENTRY_SCRIPT + """
local task = entry_task(ARGV[2])
if task and task ~= ARGV[3] then
  if ARGV[4] ~= 'invalid' or (#task <= 36 and string.match(task, '^[A-Za-z0-9_-]+$')) then return 0 end
end
local existing = redis.call('HGET', KEYS[2], ARGV[3])
local acknowledged = redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
if acknowledged == 0 then return 0 end
if existing == ARGV[2] then
  redis.call('HDEL', KEYS[2], ARGV[3])
end
redis.call('XDEL', KEYS[1], ARGV[2])
return acknowledged
"""


class RedisDeliveryQueue:
    def __init__(self, redis_url: str, *, stream_name: str) -> None:
        self._client = Redis.from_url(
            redis_url, decode_responses=True, socket_connect_timeout=2,
            socket_timeout=2, retry=Retry(NoBackoff(), 0),
        )
        self._stream_name = stream_name
        self._dedupe_key = f"{stream_name}:dedupe"
        self._enqueue_script = self._client.register_script(_ENQUEUE_SCRIPT)

    def enqueue(self, task_id: str) -> str:
        return self.reconcile(task_id, None)

    def reconcile(self, task_id: str, expected_id: str | None) -> str:
        try:
            message_id = self._enqueue_script(
                keys=[self._stream_name, self._dedupe_key], args=[task_id, expected_id or ""],
            )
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
        self._client = Redis.from_url(
            redis_url, decode_responses=True, encoding_errors="replace",
            socket_connect_timeout=2, socket_timeout=max((block_ms or 0) / 1000 + 10, 15),
            retry=Retry(NoBackoff(), 0),
        )
        self._stream_name = stream_name
        self._dedupe_key = f"{stream_name}:dedupe"
        self._group_name = group_name
        self._consumer_name = consumer_name
        self._claim_cursor = "0-0"
        self._ack_script = self._client.register_script(_ACK_SCRIPT)

    def ensure_group(self) -> None:
        try:
            self._client.xgroup_create(self._stream_name, self._group_name, id="0-0", mkstream=True)
            self._claim_cursor = "0-0"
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
                block=block_ms or None,  # BLOCK 0 waits forever in Redis.
            )
        except RedisTimeoutError:
            log_skip(LOGGER, "queue.read", "timeout")
            return []
        except ResponseError as exc:
            if "NOGROUP" in str(exc):
                self.ensure_group()
                return []
            raise DeliveryQueueError("Redis 投递队列读取失败") from exc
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
                start_id=self._claim_cursor,
                count=count,
            )
        except ResponseError as exc:
            if "NOGROUP" in str(exc):
                self.ensure_group()
                return []
            raise DeliveryQueueError("Redis 投递队列恢复失败") from exc
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递队列恢复失败") from exc
        if not isinstance(response, (list, tuple)) or len(response) < 2:
            return []
        self._claim_cursor = response[0] or "0-0"
        return self._parse_entries(response[1], reclaimed=True)

    def ack(self, message: DeliveryQueueMessage) -> None:
        self._ack(message, invalid=False)

    def _ack(self, message: DeliveryQueueMessage, *, invalid: bool) -> None:
        try:
            self._ack_script(
                keys=[self._stream_name, self._dedupe_key],
                args=[self._group_name, message.message_id, message.task_id, "invalid" if invalid else ""],
            )
        except RedisError as exc:
            raise DeliveryQueueError("Redis 投递任务确认失败") from exc

    def close(self) -> None:
        self._client.close()

    def _parse_messages(self, response: object, *, reclaimed: bool) -> list[DeliveryQueueMessage]:
        if isinstance(response, dict):
            # Redis RESP3 may wrap a stream's entries in an additional list.
            entries = response.get(self._stream_name)
            if (isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], list)
                    and entries[0] and isinstance(entries[0][0], (list, tuple))):
                entries = entries[0]
            return self._parse_entries(entries, reclaimed=reclaimed)
        if not isinstance(response, (list, tuple)):
            return []
        messages: list[DeliveryQueueMessage] = []
        for stream in response:
            if not isinstance(stream, (list, tuple)) or len(stream) != 2:
                continue
            messages.extend(self._parse_entries(stream[1], reclaimed=reclaimed))
        return messages

    def _parse_entries(self, entries: object, *, reclaimed: bool) -> list[DeliveryQueueMessage]:
        if not isinstance(entries, (list, tuple)):
            return []
        messages: list[DeliveryQueueMessage] = []
        for entry in entries:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            message_id = str(entry[0])
            task_id = entry[1].get("task_id") if isinstance(entry[1], dict) else None
            if isinstance(task_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", task_id):
                messages.append(DeliveryQueueMessage(message_id=message_id, task_id=task_id, reclaimed=reclaimed))
                continue
            log_skip(LOGGER, "queue.read", "invalid_entry")
            try:
                self._ack(DeliveryQueueMessage(message_id, ""), invalid=True)
            except DeliveryQueueError:
                log_skip(LOGGER, "queue.ack", "deferred")
        return messages
