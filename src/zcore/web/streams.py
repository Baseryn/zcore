"""Redis PubSub Streaming Engine.

This module coordinates multi-subscriber real-time event streaming. It maps active
user subscription queues locally, handles cluster-wide message propagation
via Redis PubSub, and safely unregisters listeners on connection termination supporting any user identifier type.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import structlog

from zcore.config import settings
from zcore.utils.helpers import json_dumps, json_loads

logger = structlog.get_logger()

_stream_redis_client: Any = None


def init_stream_redis(client: Any) -> None:
    """Initialize the shared Redis connection client for the streaming subsystem.

    Args:
        client: The Redis connection client.
    """
    global _stream_redis_client
    _stream_redis_client = client


class StreamManager:
    """Coordinates active listener queues and Redis PubSub operations.

    Supports cluster-wide event routing via configurable subscription channels
    (defaulting to `stream:user:<user_id>`), falling back to local memory queues if
    Redis is unavailable.

    Attributes:
        channel_prefix: Channel namespace prefix applied to user stream subscriptions.
        users_queues: In-memory mapping of user IDs (UUID, int, str) to lists of active
            asyncio listener queues.
        _pubsub_task: The background asyncio Task processing incoming Redis PubSub frames.
        _pubsub: The active Redis PubSub subscription connection context.
        _lock: Reentrant async lock protecting user queue state modifications.
    """

    def __init__(self, channel_prefix: str = "stream:user") -> None:
        """Initialize the StreamManager instance.

        Args:
            channel_prefix: Channel namespace prefix used for Redis PubSub routing.
                Defaults to "stream:user".
        """
        self.channel_prefix = channel_prefix.strip(":")
        self.users_queues: dict[Any, list[asyncio.Queue[Any]]] = {}
        self._pubsub_task: asyncio.Task[None] | None = None
        self._pubsub: Any = None
        self._lock = asyncio.Lock()

    @property
    def redis_client(self) -> Any:
        """Retrieve the active shared streaming Redis client.

        Returns:
            The active Redis connection client, or None if uninitialized.
        """
        return _stream_redis_client

    def _channel_pattern(self) -> str:
        """Construct the Redis PubSub pattern string for subscribed user channels."""
        return f"{self.channel_prefix}:*" if self.channel_prefix else "*"

    def _channel_name(self, user_id: Any) -> str:
        """Construct the full Redis PubSub channel name for a specific user."""
        return f"{self.channel_prefix}:{user_id}" if self.channel_prefix else str(user_id)

    def _extract_user_id_from_channel(self, channel: str) -> str:
        """Extract the target user identifier from a published Redis channel name."""
        prefix_with_colon = f"{self.channel_prefix}:"
        if self.channel_prefix and channel.startswith(prefix_with_colon):
            return channel[len(prefix_with_colon) :]
        return channel.rsplit(":", 1)[-1]

    async def start_listening(self) -> None:
        """Initiate background Redis PubSub pattern-matching subscribers."""
        client = self.redis_client
        if not client:
            return
        pubsub: Any = None
        try:
            pubsub = client.pubsub()
            await pubsub.psubscribe(self._channel_pattern())
            self._pubsub = pubsub
            self._pubsub_task = asyncio.create_task(self._listen_to_redis(pubsub))
        except Exception as e:
            if pubsub is not None:
                try:
                    await pubsub.close()
                except Exception:
                    pass
            logger.error(f"Failed to subscribe to Redis PubSub: {e}")

    async def _listen_to_redis(self, pubsub: Any = None) -> None:
        """Background loop reading and routing incoming PubSub messages.

        Args:
            pubsub: Dedicated Redis PubSub connection bound to this listener task.
        """
        active_pubsub = pubsub if pubsub is not None else self._pubsub
        if active_pubsub is None:
            return
        pattern = self._channel_pattern()
        try:
            async for message in active_pubsub.listen():
                msg_type = message.get("type")
                if isinstance(msg_type, bytes):
                    msg_type = msg_type.decode("utf-8", errors="ignore")
                if msg_type == "pmessage":
                    channel = message["channel"]
                    if isinstance(channel, bytes):
                        channel = channel.decode("utf-8")
                    user_id_str = self._extract_user_id_from_channel(channel)
                    data = json_loads(message["data"])
                    await self._local_publish(user_id_str, data)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error in Redis PubSub stream listener: {e}")
        finally:
            if self._pubsub is active_pubsub:
                self._pubsub = None
            try:
                await active_pubsub.punsubscribe(pattern)
                await active_pubsub.close()
                logger.debug("Redis PubSub connection safely released.")
            except Exception as e:
                logger.error(f"Failed to release Redis PubSub connection: {e}")

    async def subscribe(self, user_id: Any) -> asyncio.Queue[Any]:
        """Subscribe a user, returning a bounded async listener queue.

        Args:
            user_id: The target user identifier key.

        Returns:
            A bounded asyncio Queue configured to receive events.
        """
        queue_maxsize = getattr(settings, "STREAM_QUEUE_MAXSIZE", 100)
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=queue_maxsize)
        async with self._lock:
            if user_id not in self.users_queues:
                self.users_queues[user_id] = []
                client = self.redis_client
                if client and (self._pubsub_task is None or self._pubsub_task.done()):
                    await self.start_listening()
            self.users_queues[user_id].append(queue)
        return queue

    async def unsubscribe(self, user_id: Any, queue: asyncio.Queue[Any]) -> None:
        """Unsubscribe a user's listener queue.

        Args:
            user_id: The target user identifier key.
            queue: The active asyncio Queue to unsubscribe.
        """
        async with self._lock:
            if user_id in self.users_queues:
                if queue in self.users_queues[user_id]:
                    self.users_queues[user_id].remove(queue)
                if not self.users_queues[user_id]:
                    del self.users_queues[user_id]
            else:
                str_target = str(user_id)
                for k in list(self.users_queues.keys()):
                    if str(k) == str_target:
                        if queue in self.users_queues[k]:
                            self.users_queues[k].remove(queue)
                        if not self.users_queues[k]:
                            del self.users_queues[k]

            if not self.users_queues and self._pubsub_task:
                if not self._pubsub_task.done():
                    self._pubsub_task.cancel()
                self._pubsub_task = None
                self._pubsub = None

    @asynccontextmanager
    async def subscription(self, user_id: Any) -> AsyncGenerator[asyncio.Queue[Any], None]:
        """Context manager safely wrapping active user event streams.

        Args:
            user_id: The target user identifier key to stream.

        Yields:
            A bounded async Queue populated with incoming events.
        """
        queue = await self.subscribe(user_id)
        try:
            yield queue
        finally:
            await self.unsubscribe(user_id, queue)

    async def publish(self, user_id: Any, data: dict[str, Any]) -> None:
        """Publish an event payload to a target user's stream.

        Args:
            user_id: The target user identifier key.
            data: Key-value dictionary event payload to publish.
        """
        client = self.redis_client
        if client:
            try:
                await client.publish(self._channel_name(user_id), json_dumps(data))
                return
            except Exception as e:
                logger.error(f"Redis publish failed: {e}")
        await self._local_publish(user_id, data)

    async def _local_publish(self, user_id: Any, data: dict[str, Any]) -> None:
        """Route event data locally to all registered active queues for a user.

        Args:
            user_id: The target user identifier key.
            data: Key-value dictionary event payload.
        """
        async with self._lock:
            target_keys = []
            if user_id in self.users_queues:
                target_keys.append(user_id)
            else:
                str_id = str(user_id)
                for k in self.users_queues:
                    if str(k) == str_id:
                        target_keys.append(k)

            for key in target_keys:
                queues = self.users_queues.get(key)
                if not queues:
                    continue
                for queue in list(queues):
                    try:
                        queue.put_nowait(data)
                    except asyncio.QueueFull:
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                        with contextlib.suppress(asyncio.QueueFull):
                            queue.put_nowait(data)