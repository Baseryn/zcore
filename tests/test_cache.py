import asyncio
import contextlib
import datetime
import gc
import threading
import time
import uuid
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

import zcore.cache.base as base_module
from zcore.cache.base import BaseCache, _ensure_eviction_task, close_cache, init_cache
from zcore.cache.ttllru_cache import TTLLRUCache, _active_caches
from zcore.config import settings
from zcore.utils.helpers import json_dumps


class SampleCachedModel(BaseModel):
    id: int
    name: str


@pytest.mark.parametrize(
    "ttl_a, ttl_b, time_advancement, expected_a, expected_b",
    [
        (5, 15, 10, None, "value_b"),
        (5, 15, 20, None, None),
    ],
)
def test_ttllru_eviction_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    ttl_a: int,
    ttl_b: int,
    time_advancement: int,
    expected_a: str | None,
    expected_b: str | None,
) -> None:
    current_time = 1000.0
    monkeypatch.setattr("time.time", lambda: current_time)
    monkeypatch.setattr("zcore.cache.ttllru_cache.time.time", lambda: current_time)

    cache = TTLLRUCache(maxsize=10)
    cache.set("a", "value_a", ttl=ttl_a)
    cache.set("b", "value_b", ttl=ttl_b)

    assert cache.get("a") == "value_a"
    assert cache.get("b") == "value_b"

    current_time += time_advancement

    assert cache.get("a") == expected_a
    assert cache.get("b") == expected_b

    cache.set("c", "value_c", ttl=100)
    assert cache.get("c") == "value_c"

    current_time += 200
    TTLLRUCache.evict_all_expired()

    with cache._lock:
        assert "c" not in cache.cache


@pytest.mark.anyio
@pytest.mark.parametrize(
    "redis_healthy, simulate_exception",
    [
        (False, False),
        (True, True),
    ],
)
async def test_base_cache_redis_fallback(
    monkeypatch: pytest.MonkeyPatch,
    redis_healthy: bool,
    simulate_exception: bool,
) -> None:
    cache = BaseCache[str](prefix="fallback_test")

    if not redis_healthy:
        monkeypatch.setattr("zcore.cache.base._shared_redis_client", None)
        assert cache.redis_client is None
    else:
        mock_client = AsyncMock()
        if simulate_exception:
            mock_client.set.side_effect = Exception("Redis connection lost")
            mock_client.get.side_effect = Exception("Redis connection lost")
        monkeypatch.setattr("zcore.cache.base._shared_redis_client", mock_client)

    await cache.set("safety_key", "secure_value", ttl=10)

    val = await cache.get("safety_key")
    assert val == "secure_value"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload, target_type, expected_cls",
    [
        ({"id": 101, "name": "ZCore"}, SampleCachedModel, SampleCachedModel),
        ({"user_id": 99}, None, dict),
        ("plain_string", None, str),
    ],
)
async def test_cache_deserialization_types(
    payload: Any,
    target_type: type[BaseModel] | None,
    expected_cls: type[Any],
) -> None:
    cache = BaseCache[Any](prefix="typing_test")
    await cache.set("payload_key", payload, ttl=5)

    retrieved = await cache.get("payload_key", target_type=target_type)
    assert retrieved is not None
    assert isinstance(retrieved, expected_cls)

    if target_type:
        assert retrieved.id == payload["id"]
        assert retrieved.name == payload["name"]
    else:
        assert retrieved == payload


@pytest.mark.anyio
async def test_base_cache_target_type_validation_mismatch_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    cache = BaseCache[Any](prefix="schema_mismatch")

    await cache.set("bad_item", {"id": "not-an-int"})
    assert await cache.get("bad_item", target_type=SampleCachedModel) is None


@pytest.mark.anyio
async def test_base_cache_complex_types_serialization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    cache = BaseCache[Any](prefix="complex_types")
    uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    payload = {
        "uid": uid,
        "amount": Decimal("42.50"),
        "created_at": datetime.datetime(2026, 7, 2, 10, 0, 0),
    }

    await cache.set("record", payload, ttl=30)
    retrieved = await cache.get("record")
    assert retrieved["uid"] == str(uid)
    assert retrieved["amount"] == "42.50"
    assert "2026-07-02" in retrieved["created_at"]


def test_ttllru_lru_eviction() -> None:
    cache = TTLLRUCache(maxsize=3)
    cache.set("k1", "v1")
    cache.set("k2", "v2")
    cache.set("k3", "v3")
    cache.get("k1")
    cache.set("k4", "v4")
    assert cache.get("k1") == "v1"
    assert cache.get("k2") is None
    assert cache.get("k3") == "v3"
    assert cache.get("k4") == "v4"


def test_ttllru_inline_eviction_on_get(monkeypatch: pytest.MonkeyPatch) -> None:
    current_time = 1000.0
    monkeypatch.setattr("time.time", lambda: current_time)
    monkeypatch.setattr("zcore.cache.ttllru_cache.time.time", lambda: current_time)

    cache = TTLLRUCache(maxsize=10)
    cache.set("key", "val", ttl=5)

    current_time += 10
    assert cache.get("key") is None

    with cache._lock:
        assert "key" not in cache.cache


def test_ttllru_thread_safety() -> None:
    cache = TTLLRUCache(maxsize=100)

    def worker(worker_id: int) -> None:
        for i in range(50):
            key = f"key_{worker_id}_{i}"
            cache.set(key, f"val_{i}", ttl=1)
            cache.get(key)
            if i % 5 == 0:
                cache.delete(key)
                cache.evict_expired()
            time.sleep(0.001)

    threads = []
    for t_id in range(5):
        t = threading.Thread(target=worker, args=(t_id,))
        threads.append(t)
        t.start()

    for t in threads:
        t.join()


def test_ttllru_weakref_gc() -> None:
    gc.collect()
    initial_count = len(list(_active_caches))

    def create_temporary_cache() -> None:
        _ = TTLLRUCache(maxsize=5)
        assert len(list(_active_caches)) == initial_count + 1

    create_temporary_cache()
    gc.collect()
    assert len(list(_active_caches)) == initial_count


def test_ttllru_overwrite_resets_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    current_time = 1000.0
    monkeypatch.setattr("time.time", lambda: current_time)
    monkeypatch.setattr("zcore.cache.ttllru_cache.time.time", lambda: current_time)

    cache = TTLLRUCache()
    cache.set("k1", "v1", ttl=5)
    cache.set("k1", "v2", ttl=100)

    current_time += 10
    assert cache.get("k1") == "v2"


def test_ttllru_explicit_delete() -> None:
    cache = TTLLRUCache()
    cache.set("k1", "v1")
    assert cache.get("k1") == "v1"
    cache.delete("k1")
    assert cache.get("k1") is None

    with cache._lock:
        assert "k1" not in cache.cache


def test_ttllru_negative_maxsize_and_dynamic_default_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    neg_cache = TTLLRUCache(maxsize=-5)
    assert neg_cache.maxsize == 0
    neg_cache.set("k", "v", ttl=10)
    assert neg_cache.get("k") is None

    current_time = 1000.0
    monkeypatch.setattr("time.time", lambda: current_time)
    monkeypatch.setattr("zcore.cache.ttllru_cache.time.time", lambda: current_time)

    cache = TTLLRUCache(maxsize=5)
    with patch.object(settings, "CACHE_DEFAULT_TTL", 5):
        cache.set("k", "v", ttl=None)

    assert cache.get("k") == "v"
    current_time += 6
    assert cache.get("k") is None


@pytest.mark.anyio
async def test_base_cache_prefix_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("zcore.cache.base._shared_redis_client", None)

    cache_users = BaseCache[str](prefix="users")
    cache_products = BaseCache[str](prefix="products")

    await cache_users.set("1", "alice")
    await cache_products.set("1", "laptop")

    assert await cache_users.get("1") == "alice"
    assert await cache_products.get("1") == "laptop"


@pytest.mark.anyio
async def test_cache_global_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    monkeypatch.setattr(base_module, "_eviction_task", None)

    init_cache(redis_url="redis://localhost:6379")

    assert base_module._eviction_task is not None
    assert not base_module._eviction_task.done()

    await close_cache()

    assert base_module._eviction_task is None
    assert base_module._shared_redis_client is None


@pytest.mark.anyio
async def test_init_cache_redis_from_url_failure_graceful_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    monkeypatch.setattr(base_module, "_eviction_task", None)
    monkeypatch.setattr(base_module, "REDIS_AVAILABLE", True)

    mock_aioredis = MagicMock()
    mock_aioredis.from_url.side_effect = ConnectionError("Invalid Redis URL")
    monkeypatch.setattr(base_module, "aioredis", mock_aioredis, raising=False)

    init_cache(redis_url="redis://invalid:9999/0")
    assert base_module._shared_redis_client is None

    cache = BaseCache[str](prefix="fallback_init")
    await cache.set("k", "local_ok")
    assert await cache.get("k") == "local_ok"

    await close_cache()


@pytest.mark.anyio
async def test_cache_double_init(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    monkeypatch.setattr(base_module, "_eviction_task", None)

    init_cache()
    task1 = base_module._eviction_task
    assert task1 is not None

    init_cache()
    task2 = base_module._eviction_task
    assert task2 is task1

    await close_cache()


@pytest.mark.anyio
@pytest.mark.parametrize("redis_healthy", [True, False])
async def test_base_cache_delete_fallback(
    monkeypatch: pytest.MonkeyPatch, redis_healthy: bool
) -> None:
    cache = BaseCache[str](prefix="del_test")
    await cache.set("k1", "v1")

    if redis_healthy:
        mock_client = AsyncMock()
        monkeypatch.setattr("zcore.cache.base._shared_redis_client", mock_client)
        await cache.delete("k1")
        mock_client.delete.assert_called_once_with("del_test:k1")
    else:
        mock_client = AsyncMock()
        mock_client.delete.side_effect = Exception("Redis connection lost")
        mock_client.get.side_effect = Exception("Redis connection lost")
        monkeypatch.setattr("zcore.cache.base._shared_redis_client", mock_client)
        await cache.delete("k1")
        assert await cache.get("k1") is None


@pytest.mark.anyio
async def test_base_cache_corrupt_json_deserialization(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = BaseCache[Any](prefix="corrupt_test")
    monkeypatch.setattr("zcore.cache.base._shared_redis_client", None)

    cache._local_cache.set("corrupt_test:corrupt_key", "{invalid_json_string}")

    val = await cache.get("corrupt_key")
    assert val is None


def test_ensure_eviction_task_outside_event_loop_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_module, "_eviction_task", None)
    with patch("asyncio.get_running_loop", side_effect=RuntimeError("no running event loop")):
        _ensure_eviction_task()
        assert base_module._eviction_task is None


def test_eviction_task_loop_switching_and_cross_loop_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base_module, "_shared_redis_client", None)
    monkeypatch.setattr(base_module, "_eviction_task", None)

    loop1 = asyncio.new_event_loop()
    loop2 = asyncio.new_event_loop()
    task1 = None
    task2 = None

    async def _spawn() -> asyncio.Task | None:
        _ensure_eviction_task(interval=60)
        return base_module._eviction_task

    try:
        task1 = loop1.run_until_complete(_spawn())
        assert task1 is not None
        assert task1.get_loop() is loop1

        loop2.run_until_complete(close_cache())
        assert not task1.done()

        task2 = loop2.run_until_complete(_spawn())
        assert task2 is not None
        assert task2 is not task1
        assert task2.get_loop() is loop2
    finally:
        if task1 is not None and not task1.done():
            task1.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                loop1.run_until_complete(task1)
        if task2 is not None and not task2.done():
            task2.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                loop2.run_until_complete(task2)
        base_module._eviction_task = None
        loop1.close()
        loop2.close()


@pytest.mark.anyio
async def test_close_cache_cancellation_suppression(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_redis = AsyncMock()
    monkeypatch.setattr(base_module, "_shared_redis_client", mock_redis)
    monkeypatch.setattr(base_module, "_eviction_task", None)

    base_module._ensure_eviction_task()
    task = base_module._eviction_task
    assert task is not None
    assert not task.done()

    await close_cache()

    assert base_module._eviction_task is None
    assert base_module._shared_redis_client is None
    mock_redis.aclose.assert_called_once()


def test_dynamic_cache_configuration_bindings() -> None:
    with (
        patch.object(settings, "CACHE_LOCAL_MAXSIZE", 42),
        patch.object(settings, "CACHE_DEFAULT_TTL", 123),
    ):
        local_cache = TTLLRUCache()
        assert local_cache.maxsize == 42

        base_cache = BaseCache[str](prefix="dynamic")
        assert base_cache._local_cache.maxsize == 42
        assert base_cache.default_ttl == 123


@pytest.mark.anyio
async def test_ensure_eviction_task_concurrent_thread_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import concurrent.futures

    await close_cache()
    monkeypatch.setattr(base_module, "_eviction_task", None)

    created_tasks = []
    original_create_task = asyncio.get_running_loop().create_task

    def tracked_create_task(coro: Any) -> Any:
        task = original_create_task(coro)
        created_tasks.append(task)
        return task

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "create_task", tracked_create_task)

    num_threads = 20
    barrier = threading.Barrier(num_threads)

    def worker() -> None:
        barrier.wait()
        _ensure_eviction_task()

    with (
        patch("asyncio.get_running_loop", return_value=loop),
        concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor,
    ):
        futures = [executor.submit(worker) for _ in range(num_threads)]
        concurrent.futures.wait(futures)

    assert len(created_tasks) == 1
    assert base_module._eviction_task is created_tasks[0]
    await close_cache()


@pytest.mark.anyio
async def test_base_cache_redis_authoritative_miss_does_not_fallback_to_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = BaseCache[str](prefix="auth_miss")
    cache._local_cache.set("auth_miss:k1", json_dumps("stale_local"), ttl=60)

    mock_client = AsyncMock()
    mock_client.get.return_value = None
    monkeypatch.setattr(base_module, "_shared_redis_client", mock_client)

    assert await cache.get("k1") is None
    mock_client.get.assert_called_once_with("auth_miss:k1")


@pytest.mark.anyio
async def test_base_cache_set_clears_local_and_non_positive_ttl_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = BaseCache[str](prefix="ttl_test")
    cache._local_cache.set("ttl_test:k1", json_dumps("stale"), ttl=60)

    mock_client = AsyncMock()
    monkeypatch.setattr(base_module, "_shared_redis_client", mock_client)

    await cache.set("k1", "fresh", ttl=30)
    mock_client.set.assert_called_once_with("ttl_test:k1", json_dumps("fresh"), ex=30)
    assert cache._local_cache.get("ttl_test:k1") is None

    mock_client.reset_mock()
    await cache.set("k1", "expired_immediately", ttl=0)
    mock_client.set.assert_not_called()
    mock_client.delete.assert_called_once_with("ttl_test:k1")


def test_ttllru_zero_maxsize_and_non_positive_ttl() -> None:
    zero_cache = TTLLRUCache(maxsize=0)
    zero_cache.set("k", "v", ttl=60)
    assert zero_cache.get("k") is None

    normal_cache = TTLLRUCache(maxsize=5)
    normal_cache.set("k", "v", ttl=60)
    normal_cache.set("k", "v2", ttl=0)
    assert normal_cache.get("k") is None


@pytest.mark.anyio
async def test_close_cache_clears_redis_client_on_aclose_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_redis = AsyncMock()
    mock_redis.aclose.side_effect = RuntimeError("close failure")
    monkeypatch.setattr(base_module, "_shared_redis_client", mock_redis)

    await close_cache()

    assert base_module._shared_redis_client is None
    mock_redis.aclose.assert_called_once()