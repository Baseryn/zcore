"""Unit of Work Pattern Implementation.

This module coordinates transactional business boundaries across distributed and
modular monolith services. It supports re-entrant and nested execution scopes through
depth-aware propagation and database savepoints, ensuring that changes are committed
atomically by the root boundary while buffering domain events until transactions succeed.
"""

from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from zcore.kernel.events import EventDispatcher

logger = structlog.get_logger()


@dataclass(slots=True)
class _UoWScope:
    """Tracks depth and rollback status for a single UnitOfWork entry frame."""

    depth: int
    rolled_back: bool = False


class UnitOfWork:
    """Coordinates database commits and buffers associated application domain events.

    Ensures that domain events are only dispatched after their associated database
    modifications have successfully committed. Implements re-entrant depth-aware
    context management with savepoint isolation to safely coordinate nested transactions
    across independent domain modules.

    Attributes:
        session: The underlying asynchronous database connection.
        dispatcher: The central system dispatcher used for publishing events.
        _pending_events: Direct reference to accumulated domain events awaiting dispatch.
    """

    def __init__(self, session: AsyncSession, dispatcher: EventDispatcher) -> None:
        """Initialize the UnitOfWork.

        Args:
            session: The active async database session.
            dispatcher: The system event dispatcher.
        """
        self.session = session
        self.dispatcher = dispatcher
        self._scope_stack: list[_UoWScope] = []

        if not isinstance(getattr(self.session, "info", None), dict):
            self.session.info = {}  # type: ignore[misc]

        if "uow_events" not in self.session.info:
            self.session.info["uow_events"] = []

        if "uow_savepoints" not in self.session.info:
            self.session.info["uow_savepoints"] = []

        self._pending_events: list[tuple[str, Any]] = self.session.info["uow_events"]
        self._savepoints: list[tuple[int, Any, int]] = self.session.info["uow_savepoints"]

    def register_event(self, event_name: str, payload: Any) -> None:
        """Queue a domain event for post-commit dispatch.

        Events registered across nested unit-of-work scopes are buffered into the
        session store and dispatched collectively upon the successful root commit.

        Args:
            event_name: The name/identifier of the event to queue.
            payload: Relevant data to transmit when dispatching the event.
        """
        self._pending_events.append((event_name, payload))

    async def commit(self) -> None:
        """Commit the database session and dispatch all accumulated domain events.

        In nested transaction scopes, this method flushes pending operations to
        the database without committing the physical transaction until the outermost
        scope concludes.

        Raises:
            Exception: Any exception encountered during transactional commit.
        """
        current_depth = self.session.info.get("uow_depth", 0)
        if current_depth > 1:
            await self.session.flush()
            return

        try:
            await self.session.commit()
        except Exception as e:
            logger.error(f"Transaction commit failed in UnitOfWork: {e}")
            await self.rollback()
            raise

        while self._pending_events:
            event_name, payload = self._pending_events.pop(0)
            try:
                await self.dispatcher.dispatch(event_name, payload)
            except Exception as ex:
                logger.error(
                    f"UnitOfWork event handler failed for event '{event_name}': {ex}",
                    exc_info=True,
                )

    async def rollback(self) -> None:
        """Roll back the active savepoint or root database session and discard scoped events."""
        if self._scope_stack:
            active_scope = self._scope_stack[-1]
            active_scope.rolled_back = True
            target_depth = active_scope.depth
        else:
            target_depth = self.session.info.get("uow_depth", 0)

        if self._savepoints and self._savepoints[-1][0] == target_depth:
            _, savepoint, event_checkpoint = self._savepoints.pop()
            del self._pending_events[event_checkpoint:]
            if savepoint is not None:
                await savepoint.rollback()
            else:
                await self.session.rollback()
            return

        if target_depth > 1:
            return

        self._savepoints.clear()
        if not self._scope_stack:
            self.session.info["uow_depth"] = 0
            self.session.info["uow_managed"] = False
        self._pending_events.clear()
        await self.session.rollback()

    async def __aenter__(self) -> "UnitOfWork":
        """Enter the asynchronous context manager block.

        Increments the active nesting depth on the session, opens a database savepoint
        for nested scopes, and registers the unit-of-work lifecycle boundary.

        Returns:
            The active UnitOfWork instance.
        """
        current_depth = self.session.info.get("uow_depth", 0)
        next_depth = current_depth + 1
        self.session.info["uow_depth"] = next_depth
        self.session.info["uow_managed"] = True
        self._scope_stack.append(_UoWScope(depth=next_depth))

        if next_depth > 1:
            event_checkpoint = len(self._pending_events)
            savepoint = (
                await self.session.begin_nested()
                if hasattr(self.session, "begin_nested")
                else None
            )
            self._savepoints.append((next_depth, savepoint, event_checkpoint))

        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit the asynchronous context manager block.

        Safely manages transaction completion by rolling back the active savepoint or
        root session on failure, releasing nested savepoints cleanly, and committing
        only when exiting the outermost root transaction boundary without prior rollback.

        Args:
            exc_type: The type of exception raised inside the block, if any.
            exc_val: The exception instance raised, if any.
            exc_tb: The traceback associated with the exception, if any.
        """
        scope = (
            self._scope_stack.pop()
            if self._scope_stack
            else _UoWScope(depth=self.session.info.get("uow_depth", 1))
        )
        previous_depth = scope.depth
        current_depth = max(0, previous_depth - 1)

        if exc_type is not None:
            if previous_depth > 1:
                if (
                    not scope.rolled_back
                    and self._savepoints
                    and self._savepoints[-1][0] == previous_depth
                ):
                    _, savepoint, event_checkpoint = self._savepoints.pop()
                    del self._pending_events[event_checkpoint:]
                    if savepoint is not None:
                        await savepoint.rollback()
                    else:
                        await self.session.rollback()
                self.session.info["uow_depth"] = current_depth
            else:
                self.session.info["uow_managed"] = False
                self.session.info["uow_depth"] = 0
                if not scope.rolled_back:
                    self._savepoints.clear()
                    self._pending_events.clear()
                    await self.session.rollback()
            return

        self.session.info["uow_depth"] = current_depth
        if previous_depth > 1:
            if (
                not scope.rolled_back
                and self._savepoints
                and self._savepoints[-1][0] == previous_depth
            ):
                _, savepoint, _ = self._savepoints.pop()
                if savepoint is not None:
                    await savepoint.commit()
        elif current_depth == 0:
            self.session.info["uow_managed"] = False
            if not scope.rolled_back:
                await self.commit()