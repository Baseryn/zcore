"""Asynchronous Event Dispatcher Engine.

This module provides event execution capabilities. It manages subscription listings
and executes synchronous or asynchronous handlers sequentially by default to preserve
scoped `AsyncSession` safety, with optional concurrent execution via `asyncio.gather`.
"""

import asyncio
import inspect
from collections import defaultdict
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

import structlog

logger = structlog.getLogger("zcore.events")

T = TypeVar("T")
EventHandler = Callable[..., Coroutine[Any, Any, Any] | Any]


def on_event(event_name: str) -> Callable[[Any], Any]:
    """Decorator to mark a service method as an active subscriber for an event channel.

    Args:
        event_name: The target event identifier string.
    """

    def decorator(func: Any) -> Any:
        func._event_listener = event_name
        return func

    return decorator


class EventDispatcher:
    """Coordinates event registration and execution.

    Allows disparate application layers to subscribe to and trigger system occurrences
    using loosely-coupled event keys.

    Attributes:
        _subscribers: Mapping of string event names to lists of registered handler callbacks.
        concurrent_dispatch: Default strategy determining whether async handlers execute
            concurrently via `asyncio.gather` or sequentially.
    """

    def __init__(self, concurrent_dispatch: bool = False) -> None:
        """Initialize the EventDispatcher.

        Args:
            concurrent_dispatch: If True, executes async listeners concurrently by default.
                Defaults to False to safeguard shared scoped database sessions.
        """
        self._subscribers: dict[str, list[EventHandler]] = defaultdict(list)
        self.concurrent_dispatch = concurrent_dispatch

    @staticmethod
    def _is_async_handler(handler: EventHandler) -> bool:
        """Determine whether a callable handler is a coroutine function or async callable object."""
        if inspect.iscoroutinefunction(handler):
            return True
        call_obj: Any = handler
        return callable(call_obj) and inspect.iscoroutinefunction(call_obj.__call__)

    def subscribe(self, event_name: str, handler: EventHandler) -> None:
        """Register an event handler to listen for a specific event key.

        Args:
            event_name: The target event identifier.
            handler: A callback handler to invoke when the event is triggered.
        """
        self._subscribers[event_name].append(handler)

    def unsubscribe(self, event_name: str, handler: EventHandler) -> None:
        """Remove an event handler registration from a specific event key.

        Args:
            event_name: The target event identifier.
            handler: The callback handler to deregister.
        """
        if event_name in self._subscribers and handler in self._subscribers[event_name]:
            self._subscribers[event_name].remove(handler)

    def register_listeners(self, cls: type[Any], container: Any) -> None:
        """Inspect and dynamically register marked listener methods on the target service class.

        Ensures that the target class is resolved through the IoC container dynamically
        at execution time to preserve scoped lifecycles.

        Args:
            cls: The target service class type to inspect.
            container: The active IoCContainer instance used for class resolution.
        """
        for name, method in inspect.getmembers(cls, predicate=inspect.iscoroutinefunction):
            event_name = getattr(method, "_event_listener", None)
            if event_name:

                async def lazy_handler(*args: Any, method_name: str = name, **kwargs: Any) -> Any:
                    instance = container.resolve(cls)
                    return await getattr(instance, method_name)(*args, **kwargs)

                self.subscribe(event_name, lazy_handler)

    async def dispatch(
        self,
        event_name: str,
        *args: Any,
        concurrent: bool | None = None,
        **kwargs: Any,
    ) -> list[Any]:
        """Asynchronously dispatch an event to all registered handlers.

        Executes handlers sequentially in registration order by default to avoid concurrent
        access collisions on a shared scoped `AsyncSession`, or concurrently via
        `asyncio.gather` when enabled. Exceptions encountered inside callbacks are caught
        and logged to safeguard dispatch execution flow.

        Args:
            event_name: The event identifier to trigger.
            *args: Positional arguments to forward to subscribers.
            concurrent: Optional per-dispatch override for concurrent async execution.
                Defaults to `self.concurrent_dispatch`.
            **kwargs: Keyword arguments to forward to subscribers.

        Returns:
            A list containing the return values compiled from all invoked event handlers.
        """
        handlers = list(self._subscribers.get(event_name, []))
        if not handlers:
            return []

        use_concurrent = self.concurrent_dispatch if concurrent is None else concurrent

        if not use_concurrent:
            sequential_results: list[Any] = []
            for handler in handlers:
                try:
                    res = handler(*args, **kwargs)
                    if inspect.isawaitable(res):
                        res = await res
                    sequential_results.append(res)
                except Exception as ex:
                    logger.error(
                        f"Unhandled exception in event listener {getattr(handler, '__name__', repr(handler))} for event '{event_name}': {ex}",
                        exc_info=True,
                    )
                    sequential_results.append(None)
            return sequential_results

        async_tasks: list[Any] = []
        sync_results: list[Any] = []

        for handler in handlers:
            try:
                if self._is_async_handler(handler):
                    async_tasks.append(handler(*args, **kwargs))
                else:
                    res = handler(*args, **kwargs)
                    if inspect.isawaitable(res):
                        async_tasks.append(res)
                    else:
                        sync_results.append(res)
            except Exception as e:
                logger.error(
                    f"Error preparing event handler {getattr(handler, '__name__', repr(handler))} for event '{event_name}': {e}"
                )

        async_results: list[Any] = []
        if async_tasks:
            results = await asyncio.gather(*async_tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.error(
                        f"Unhandled exception in async event listener for event '{event_name}': {res}"
                    )
                    async_results.append(None)
                else:
                    async_results.append(res)

        return sync_results + async_results
