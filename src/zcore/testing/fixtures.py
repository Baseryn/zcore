"""ZCore Testing Fixtures and Sandboxing Engine.

This module provides test isolation fixtures covering IoC containers, event listeners,
test database isolation, asynchronous database transactions using rollback savepoints,
dynamic context injection, and lifecycle management. It supports both native ZCore
configurations and custom engines or dependencies for vanilla FastAPI applications.
"""

import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from zcore.config import settings
from zcore.context.context import ZContext, _request_context_store
from zcore.db.setup import db_manager
from zcore.kernel.di import _current_scope_id, _scoped_instances, container
from zcore.kernel.events import EventDispatcher


def normalize_db_url(url: Any) -> str:
    """Normalize a database connection URL string without masking credentials.

    Args:
        url: Raw database URL string or SQLAlchemy URL object.

    Returns:
        Normalized connection string including unmasked credentials.
    """
    try:
        parsed = make_url(url) if isinstance(url, str) else url
        return parsed.render_as_string(hide_password=False)
    except Exception:
        return str(url).strip()


def assert_safe_test_db_url(target_url: str, *, allow_non_test_db: bool = False) -> None:
    """Guard against accidentally targeting the active primary database during tests.

    Args:
        target_url: Candidate database URL intended for testing.
        allow_non_test_db: If True, bypasses the equality check against `DATABASE_URL`.
            Defaults to False.

    Raises:
        RuntimeError: If `target_url` matches the configured primary `DATABASE_URL`
            while `allow_non_test_db` is False.
    """
    if allow_non_test_db:
        return

    normalized_target = normalize_db_url(target_url)
    primary_urls = {
        normalize_db_url(url)
        for url in (
            getattr(settings, "DATABASE_URL", None),
            getattr(getattr(settings, "DATABASE", None), "url", None),
        )
        if url
    }
    if normalized_target in primary_urls:
        raise RuntimeError(
            "Refusing to run test database operations against the active DATABASE_URL. "
            "Configure a separate DATABASE_TEST_URL, pass an explicit test db_url/engine, "
            "or set allow_non_test_db=True."
        )


class ZTestFixture(ABC):
    """Abstract base class modeling lifecycle hooks for testing fixtures."""

    @abstractmethod
    async def setUp(self) -> None:
        """Execute setup actions prior to test execution."""
        pass

    @abstractmethod
    async def tearDown(self) -> None:
        """Execute cleanup actions after test execution concludes."""
        pass


class ContainerSandbox(ZTestFixture):
    """Fixture preserving IoC container state boundaries across test executions."""

    def __init__(self) -> None:
        """Initialize the container sandbox snapshot buffers."""
        self._singletons: dict[Any, Any] = {}
        self._scoped: dict[Any, Any] = {}
        self._factories: dict[Any, Any] = {}
        self._sig_cache: dict[Any, Any] = {}

    async def setUp(self) -> None:
        """Take an immutable snapshot of active container bindings."""
        self._singletons = dict(container._singletons)
        self._scoped = dict(container._scoped_definitions)
        self._factories = dict(container._factories)
        self._sig_cache = dict(container._dependency_signature_cache)

    async def tearDown(self) -> None:
        """Restore container bindings to their pre-test state."""
        container._singletons = self._singletons
        container._scoped_definitions = self._scoped
        container._factories = self._factories
        container._dependency_signature_cache = self._sig_cache


class EventDispatcherSandbox(ZTestFixture):
    """Fixture preventing event subscriber accumulation and cross-test listener leakage."""

    def __init__(self, dispatcher: EventDispatcher | None = None) -> None:
        """Initialize the event dispatcher sandbox.

        Args:
            dispatcher: Target EventDispatcher instance to sandbox.
                Defaults to resolving from the IoC container if available.
        """
        self._dispatcher = dispatcher
        self._subscribers_snapshot: dict[str, list[Any]] = {}

    async def setUp(self) -> None:
        """Take an isolated snapshot of registered event subscribers."""
        if self._dispatcher is None:
            try:
                self._dispatcher = container.resolve(EventDispatcher)
            except Exception:
                self._dispatcher = None

        if self._dispatcher is not None:
            self._subscribers_snapshot = {
                event: list(handlers) for event, handlers in self._dispatcher._subscribers.items()
            }

    async def tearDown(self) -> None:
        """Restore event subscribers to their pristine pre-test configuration."""
        if self._dispatcher is not None:
            self._dispatcher._subscribers.clear()
            for event, handlers in self._subscribers_snapshot.items():
                self._dispatcher._subscribers[event] = list(handlers)


class TestDatabaseSandbox(ZTestFixture):
    """Fixture ensuring `db_manager` targets the test database rather than `DATABASE_URL`.

    Temporarily switches `db_manager` to `db_url` (or `Settings.DATABASE_TEST_URL`) before
    application lifespan and transaction rollback fixtures run, protects the active test
    engine from premature disposal during `AppLifespan` teardown, and restores the previous
    engine, session factory, and close hook cleanly on teardown.
    """

    def __init__(
        self,
        db_url: str | None = None,
        *,
        allow_non_test_db: bool = False,
    ) -> None:
        """Initialize the test database sandbox fixture.

        Args:
            db_url: Explicit test database URI override. Defaults to `Settings.DATABASE_TEST_URL`.
            allow_non_test_db: If True, permits targeting `DATABASE_URL`. Defaults to False.
        """
        self.db_url = db_url
        self.allow_non_test_db = allow_non_test_db
        self._original_engine: AsyncEngine | None = None
        self._original_session_factory: Any = None
        self._original_close: Any = None
        self._created_engine: AsyncEngine | None = None

    async def setUp(self) -> None:
        """Switch `db_manager` to the isolated test database URL if needed."""
        raw_url = self.db_url or getattr(
            settings, "DATABASE_TEST_URL", "sqlite+aiosqlite:///zcore_test.db"
        )
        target_url = str(raw_url) if raw_url else "sqlite+aiosqlite:///zcore_test.db"
        assert_safe_test_db_url(target_url, allow_non_test_db=self.allow_non_test_db)

        self._original_engine = getattr(db_manager, "_engine", None)
        self._original_session_factory = getattr(db_manager, "_session_factory", None)
        self._original_close = db_manager.close

        if self._original_engine is None or normalize_db_url(
            self._original_engine.url
        ) != normalize_db_url(target_url):
            db_manager.init_app(db_url=target_url)
            self._created_engine = db_manager._engine

        async def _noop_close() -> None:
            return None

        db_manager.close = _noop_close  # type: ignore[method-assign]

    async def tearDown(self) -> None:
        """Dispose any temporary test engine and restore the prior `db_manager` state."""
        if self._original_close is not None:
            db_manager.close = self._original_close  # type: ignore[method-assign]

        if self._created_engine is not None:
            await self._created_engine.dispose()
            self._created_engine = None

        db_manager._engine = self._original_engine
        db_manager._session_factory = self._original_session_factory


class DatabaseRollback(ZTestFixture):
    """Fixture wrapping test executions in an atomic transaction rolled back via savepoints.

    Supports native ZCore database management as well as arbitrary user-provided engines
    and dependency overrides for vanilla FastAPI projects.
    """

    def __init__(
        self,
        engine: AsyncEngine | None = None,
        db_dependency: Any | Sequence[Any] | None = None,
        app: FastAPI | None = None,
    ) -> None:
        """Initialize the database rollback fixture.

        Args:
            engine: Custom SQLAlchemy AsyncEngine instance. Defaults to db_manager._engine.
            db_dependency: Single or sequence of database session dependencies to override.
            app: Target FastAPI application instance requiring dependency overrides.
        """
        self.engine = engine
        if isinstance(db_dependency, Sequence) and not isinstance(db_dependency, (str, bytes)):
            self.db_dependency: list[Any] = list(db_dependency)
        elif db_dependency is not None:
            self.db_dependency = [db_dependency]
        else:
            self.db_dependency = []
        self.app = app

        self.connection: Any = None
        self.transaction: Any = None
        self.session: AsyncSession | None = None
        self._scope_token: Any = None
        self._instances_token: Any = None
        self._original_session_method: Any = None

    async def setUp(self) -> None:
        """Establish isolated connection, transaction savepoint, and register session overrides."""
        target_engine = self.engine or getattr(db_manager, "_engine", None)
        if target_engine is None:
            raise RuntimeError("DatabaseManager engine is uninitialized.")

        self.connection = await target_engine.connect()
        self.transaction = await self.connection.begin()
        active_session = AsyncSession(
            bind=self.connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.session = active_session

        scope_id = str(uuid.uuid4())
        self._scope_token = _current_scope_id.set(scope_id)
        self._instances_token = _scoped_instances.set({})
        container.register_scoped_instance(AsyncSession, active_session)

        @asynccontextmanager
        async def mock_session_manager() -> AsyncGenerator[AsyncSession, None]:
            yield active_session

        if getattr(db_manager, "_session_factory", None) is not None and (
            getattr(db_manager, "_engine", None) is target_engine or not self.db_dependency
        ):
            self._original_session_method = db_manager.session
            db_manager.session = mock_session_manager  # type: ignore[method-assign]

        if self.app is not None and self.db_dependency:
            for dep in self.db_dependency:
                self.app.dependency_overrides[cast(Callable[..., Any], dep)] = lambda: (
                    active_session
                )

    async def tearDown(self) -> None:
        """Revert transaction, close connections, and unregister session overrides."""
        if self.app is not None and self.db_dependency:
            for dep in self.db_dependency:
                self.app.dependency_overrides.pop(cast(Callable[..., Any], dep), None)

        if self._original_session_method:
            db_manager.session = self._original_session_method  # type: ignore[method-assign]

        if self._instances_token:
            _scoped_instances.reset(self._instances_token)
        if self._scope_token:
            _current_scope_id.reset(self._scope_token)

        if self.session:
            await self.session.close()
        if self.transaction:
            await self.transaction.rollback()
        if self.connection:
            await self.connection.close()


class UserContext(ZTestFixture):
    """Fixture managing user identity, active permissions, and metadata in ZContext."""

    def __init__(
        self,
        user_id: Any | None = None,
        scopes: list[str] | None = None,
        is_superuser: bool = False,
        extra_context: dict[str, Any] | None = None,
    ) -> None:
        """Initialize user context fixture.

        Args:
            user_id: Polymorphic unique identifier of the simulated user, or None for anonymous context.
            scopes: Security scopes granted to the simulated user.
            is_superuser: Flag denoting administrator privileges.
            extra_context: Arbitrary key-value parameters to seed into the context store.
        """
        self.user_id = user_id
        self.scopes = scopes or []
        self.is_superuser = is_superuser
        self.extra_context = extra_context or {}
        self._token: Any = None
        self._ambient_token: Any = None

    async def setUp(self) -> None:
        """Seed context parameters and ambient request baseline for the upcoming test scope."""
        current_store = _request_context_store.get()
        new_store = dict(current_store)
        if self.user_id is not None:
            new_store["user_id"] = self.user_id
            new_store["scopes"] = self.scopes
            new_store["is_superuser"] = self.is_superuser
        for key, val in self.extra_context.items():
            if key == "restricted_fields":
                new_store[key] = frozenset(val) if val else frozenset()
            else:
                new_store[key] = val
        self._token = _request_context_store.set(new_store)
        self._ambient_token = ZContext.seed_ambient(new_store)

    async def tearDown(self) -> None:
        """Revert context parameters and ambient baseline to their original pre-test state."""
        if self._ambient_token is not None:
            ZContext.reset_ambient(self._ambient_token)
        if self._token is not None:
            _request_context_store.reset(self._token)


class DependencyOverride(ZTestFixture):
    """Fixture managing dynamic dependency substitutions on a FastAPI application."""

    def __init__(self, app: FastAPI, stub: Any, override_func: Any) -> None:
        """Initialize the dependency override fixture.

        Args:
            app: Target FastAPI application.
            stub: Target dependency callable or anchor to override.
            override_func: Replacement callable providing simulated behavior.
        """
        self.app = app
        self.stub = stub
        self.override_func = override_func
        self._had_override: bool = False
        self._original_override: Any = None

    async def setUp(self) -> None:
        """Register the dependency substitution."""
        self._had_override = self.stub in self.app.dependency_overrides
        self._original_override = self.app.dependency_overrides.get(self.stub)
        self.app.dependency_overrides[self.stub] = self.override_func

    async def tearDown(self) -> None:
        """Restore the dependency substitution to its previous state."""
        if self._had_override:
            self.app.dependency_overrides[self.stub] = self._original_override
        elif self.stub in self.app.dependency_overrides:
            del self.app.dependency_overrides[self.stub]


class AppLifespan(ZTestFixture):
    """Fixture orchestrating application startup and teardown lifespan transitions."""

    def __init__(self, app: FastAPI) -> None:
        """Initialize application lifespan fixture.

        Args:
            app: Target FastAPI application to run lifespan against.
        """
        self.app = app
        self.lifespan_ctx: Any = None

    async def setUp(self) -> None:
        """Invoke application startup lifespan hooks."""
        self.lifespan_ctx = self.app.router.lifespan_context(self.app)
        await self.lifespan_ctx.__aenter__()

    async def tearDown(self) -> None:
        """Invoke application shutdown lifespan hooks."""
        if self.lifespan_ctx:
            await self.lifespan_ctx.__aexit__(None, None, None)


class ZTest(ZTestFixture):
    """Composite fixture orchestrating sequential setup and reversed teardown sweeps."""

    def __init__(self, *fixtures: ZTestFixture) -> None:
        """Initialize composite test coordinator.

        Args:
            *fixtures: Ordered sequence of ZTestFixture instances to coordinate.
        """
        self.fixtures = list(fixtures)

    async def setUp(self) -> None:
        """Execute setup routines for all registered fixtures sequentially."""
        for fixture in self.fixtures:
            await fixture.setUp()

    async def tearDown(self) -> None:
        """Execute teardown routines for all registered fixtures in reverse order."""
        for fixture in reversed(self.fixtures):
            await fixture.tearDown()
