from apps.delivery_queue import RedisDeliveryQueueConsumer


def test_consumer_socket_timeout_exceeds_block_timeout(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeRedis:
        def register_script(self, _script):
            return lambda **_kwargs: None

    def fake_from_url(redis_url: str, **kwargs):
        captured['url'] = redis_url
        captured.update(kwargs)
        return FakeRedis()

    monkeypatch.setattr('apps.delivery_queue.Redis.from_url', fake_from_url)

    RedisDeliveryQueueConsumer(
        'redis://localhost:6379/0',
        stream_name='tasks',
        group_name='workers',
        consumer_name='worker-1',
        block_ms=5000,
    )

    assert captured['decode_responses'] is True
    assert captured['socket_timeout'] == 15


def test_consumer_treats_blocking_read_timeout_as_empty_poll(monkeypatch) -> None:
    from redis.exceptions import TimeoutError as RedisTimeoutError

    class FakeRedis:
        def register_script(self, _script):
            return lambda **_kwargs: None

        def xreadgroup(self, *_args, **_kwargs):
            raise RedisTimeoutError("Timeout reading from socket")

    monkeypatch.setattr('apps.delivery_queue.Redis.from_url', lambda *_args, **_kwargs: FakeRedis())
    consumer = RedisDeliveryQueueConsumer(
        'redis://localhost:6379/0',
        stream_name='tasks',
        group_name='workers',
        consumer_name='worker-1',
        block_ms=5000,
    )

    assert consumer.read_new(count=1, block_ms=5000) == []
