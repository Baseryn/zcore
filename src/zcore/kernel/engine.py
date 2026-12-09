"""Kernel Orchestration Subsystem.

This module coordinates application modules, managing registration, dependency resolution,
and topological sorting of Plugins. It orchestrates async startup and shutdown Lifespan hooks
associated with FastAPI applications, ensuring guaranteed resource disposal upon termination.
"""

import graphlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from zcore.kernel.di import container
from zcore.kernel.events import EventDispatcher
from zcore.kernel.plugins import Plugin

logger = structlog.get_logger()


class Kernel:
    """The central core coordinator for the application lifespan and plugins.

    Assembles registered plugins into a directed acyclic graph (DAG), resolves
    inter-plugin dependencies, and handles sequential lifespan transitions.

    Attributes:
        plugins: Registered plugin instances indexable by name.
        dispatcher: The central async application event dispatcher.
        _sorted_plugins: Cache of sorted plugin instances after topological sorting.
    """

    def __init__(self) -> None:
        """Initialize a new empty Kernel instance."""
        self.plugins: dict[str, Plugin] = {}
        self.dispatcher = EventDispatcher()
        self._sorted_plugins: list[Plugin] = []

    def add_plugin(self, plugin: Plugin) -> None:
        """Register an application plugin instance in the local registry.

        Args:
            plugin: The plugin object conforming to the Plugin protocol interface.
        """
        self.plugins[plugin.name] = plugin

    def _resolve_dependencies(self) -> list[Plugin]:
        """Resolve and sort application plugins topologically using dependency paths.

        Constructs a dependency graph from declared plugin structures and validates the
        integrity of the resolution path.

        Returns:
            A list of Plugin instances ordered according to their dependency paths.

        Raises:
            RuntimeError: If a cyclic reference is detected in the graph, or if a declared
                plugin dependency is missing from active configurations.
        """
        graph: dict[str, list[str]] = {}
        for name, plugin in self.plugins.items():
            graph[name] = plugin.dependencies

        sorter = graphlib.TopologicalSorter(graph)
        try:
            order = list(sorter.static_order())
        except graphlib.CycleError as e:
            raise RuntimeError(f"Cyclic dependency detected among plugins: {e}")

        resolved: list[Plugin] = []
        for name in order:
            if name in self.plugins:
                resolved.append(self.plugins[name])
            else:
                for p in self.plugins.values():
                    if name in p.dependencies:
                        raise RuntimeError(
                            f"Missing dependency: '{name}' required by plugin '{p.name}'"
                        )
        return resolved

    def setup(self, app: FastAPI) -> None:
        """Initialize plugin structures and register core singletons in the DI container.

        Publishes the primary EventDispatcher singleton into the shared container, constructs
        resolved plugin lists, and invokes registration setup hooks.

        Args:
            app: The root FastAPI application instance.
        """
        container.register_singleton(EventDispatcher, self.dispatcher)
        self._sorted_plugins = self._resolve_dependencies()
        for plugin in self._sorted_plugins:
            plugin.setup(app)

    @asynccontextmanager
    async def lifespan(self, app: FastAPI) -> AsyncGenerator[None, None]:
        """Asynchronous context manager governing the active application lifespan.

        Sequentially invokes startup lifecycle phases on sorted plugin units
        and guarantees clean, fault-isolated reversed tear-down triggers upon
        termination or startup failure, including automatic database and cache disposal.

        Args:
            app: The active running FastAPI instance.

        Yields:
            An active execution state context.
        """
        if not self._sorted_plugins:
            self._sorted_plugins = self._resolve_dependencies()

        started_plugins: list[Plugin] = []
        started_set: set[str] = set()

        try:
            for plugin in self._sorted_plugins:
                started_plugins.append(plugin)
                started_set.add(plugin.name)
                await plugin.before_startup()

            for plugin in self._sorted_plugins:
                if plugin.name not in started_set:
                    started_plugins.append(plugin)
                    started_set.add(plugin.name)
                await plugin.on_startup()

            for plugin in self._sorted_plugins:
                await plugin.after_startup()

            yield
        finally:
            for plugin in reversed(started_plugins):
                try:
                    await plugin.on_shutdown()
                except Exception as exc:
                    logger.exception(
                        "Plugin shutdown failed",
                        plugin=getattr(plugin, "name", repr(plugin)),
                        error=str(exc),
                    )

            from zcore.cache.base import close_cache
            from zcore.db.setup import db_manager

            try:
                await close_cache()
            except Exception as exc:
                logger.exception("Cache shutdown failed", error=str(exc))

            try:
                await db_manager.close()
            except Exception as exc:
                logger.exception("Database shutdown failed", error=str(exc))