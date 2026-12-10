"""ZCore Test Client and Automated Test Harness Infrastructure.

This module provides `ZTestClient` which wraps an ASGI application in a complete
test harness supporting isolated transactions, clean dependency overrides, polymorphic
identity simulation, event sandboxing, and zero-boilerplate schema generation.
"""

import asyncio
import concurrent.futures
import inspect
import uuid
from abc import ABC
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zcore.config import settings
from zcore.context.context import ctx
from zcore.db.setup import Base, db_manager
from zcore.security.dependencies import (
    get_current_user_stub,
    get_optional_user_stub,
)
from zcore.testing.fixtures import (
    AppLifespan,
    ContainerSandbox,
    DatabaseRollback,
    DependencyOverride,
    EventDispatcherSandbox,
    TestDatabaseSandbox,
    UserContext,
    ZTest,
    ZTestFixture,
    assert_safe_test_db_url,
    normalize_db_url,
)


def _create_default_partitions(sync_conn: Any, metadata: Any) -> None:
    """Create fallback partitions for PostgreSQL partitioned tables lacking child partitions.

    Args:
        sync_conn: Active synchronous SQLAlchemy connection from `AsyncConnection.run_sync`.
        metadata: SQLAlchemy MetaData containing inspected table definitions.
    """
    if sync_conn.dialect.name != "postgresql":
        return

    preparer = sync_conn.dialect.identifier_preparer
    has_partition_query = text(
        "SELECT EXISTS ("
        "SELECT 1 FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhparent "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relname = :table_name "
        "AND n.nspname = COALESCE(:schema_name, current_schema())"
        ")"
    )

    for table in metadata.sorted_tables:
        pg_opts = table.dialect_options.get("postgresql", {})
        partition_by = pg_opts.get("partition_by") if isinstance(pg_opts, dict) else None
        if not partition_by:
            continue

        has_children = sync_conn.execute(
            has_partition_query,
            {"table_name": table.name, "schema_name": table.schema},
        ).scalar()
        if has_children:
            continue

        qualified_parent = (
            f"{preparer.quote(table.schema)}.{preparer.quote(table.name)}"
            if table.schema
            else preparer.quote(table.name)
        )
        default_name = f"{table.name[:55]}_default"
        qualified_child = (
            f"{preparer.quote(table.schema)}.{preparer.quote(default_name)}"
            if table.schema
            else preparer.quote(default_name)
        )

        is_hash = isinstance(partition_by, str) and partition_by.strip().upper().startswith("HASH")
        if is_hash:
            ddl = (
                f"CREATE TABLE IF NOT EXISTS {qualified_child} "
                f"PARTITION OF {qualified_parent} FOR VALUES WITH (MODULUS 1, REMAINDER 0)"
            )
        else:
            ddl = (
                f"CREATE TABLE IF NOT EXISTS {qualified_child} "
                f"PARTITION OF {qualified_parent} DEFAULT"
            )
        sync_conn.execute(text(ddl))


def setup_test_database(
    metadata: Any | None = None,
    db_url: str | None = None,
    engine: AsyncEngine | None = None,
    drop_first: bool = True,
    auto_create_default_partitions: bool = True,
    post_create_ddl: str | Sequence[str] | Callable[[Any], Any] | None = None,
    allow_non_test_db: bool = False,
) -> None:
    """Synchronously create or recreate test database tables across any execution context.

    Automatically detects running event loops and executes table schema creation safely
    to support Pytest session-level setup fixtures with zero boilerplate. Ensures `db_manager`
    switches to the target test database URL if previously bound to a primary database,
    supports custom post-creation DDL hooks, and automatically creates default partitions
    for PostgreSQL partitioned tables.

    Args:
        metadata: SQLAlchemy MetaData instance containing model tables. Defaults to Base.metadata.
        db_url: Database connection URI. Defaults to Settings.DATABASE_TEST_URL.
        engine: Pre-constructed AsyncEngine instance.
        drop_first: If True, purges existing tables before recreation. Defaults to True.
        auto_create_default_partitions: If True, automatically creates a fallback partition
            for any PostgreSQL partitioned table without existing child partitions.
            Defaults to True.
        post_create_ddl: Optional raw SQL statement, sequence of SQL statements, or sync/async
            callable receiving the connection to execute custom DDL after `create_all`.
            Defaults to None.
        allow_non_test_db: If True, permits running against `DATABASE_URL` when `engine` is None.
            Defaults to False.
    """
    target_metadata = metadata or Base.metadata
    raw_target_url = db_url or getattr(
        settings, "DATABASE_TEST_URL", "sqlite+aiosqlite:///zcore_test.db"
    )
    target_url: str = str(raw_target_url) if raw_target_url else "sqlite+aiosqlite:///zcore_test.db"

    if engine is None:
        assert_safe_test_db_url(target_url, allow_non_test_db=allow_non_test_db)

    async def _recreate() -> None:
        target_engine = engine
        if target_engine is None:
            current_engine = getattr(db_manager, "_engine", None)
            if current_engine is None or normalize_db_url(current_engine.url) != normalize_db_url(
                target_url
            ):
                if current_engine is not None:
                    await db_manager.close()
                db_manager.init_app(db_url=target_url)
            target_engine = db_manager._engine

        if target_engine is not None:
            normalized_target_url = normalize_db_url(target_engine.url)
            is_in_memory = (
                ":memory:" in normalized_target_url or "mode=memory" in normalized_target_url
            )
            try:
                async with target_engine.begin() as conn:
                    if drop_first:
                        await conn.run_sync(target_metadata.drop_all)
                    await conn.run_sync(target_metadata.create_all)

                    if post_create_ddl is not None:
                        if callable(post_create_ddl):
                            if inspect.iscoroutinefunction(post_create_ddl):
                                await post_create_ddl(conn)
                            else:
                                await conn.run_sync(post_create_ddl)
                        else:
                            ddl_statements = (
                                [post_create_ddl]
                                if isinstance(post_create_ddl, str)
                                else post_create_ddl
                            )
                            for ddl_stmt in ddl_statements:
                                if ddl_stmt and ddl_stmt.strip():
                                    await conn.execute(text(ddl_stmt))

                    if auto_create_default_partitions:
                        await conn.run_sync(_create_default_partitions, target_metadata)
            finally:
                if engine is None and not is_in_memory:
                    await target_engine.dispose()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, _recreate()).result()
    else:
        asyncio.run(_recreate())


class ZTestClient:
    """Asynchronous test client coordinating database transactions, context, and dependencies.

    Enables testing of native ZCore or vanilla FastAPI applications with isolated test
    database sandboxing, automated rollback protection, authentication mocking, and event
    sandboxing.
    """

    def __init__(
        self,
        app: FastAPI,
        user_id: Any | None = None,
        scopes: list[str] | None = None,
        is_superuser: bool = False,
        use_db: bool = True,
        engine: AsyncEngine | None = None,
        db_url: str | None = None,
        allow_non_test_db: bool = False,
        db_dependency: Any | Sequence[Any] | None = None,
        user_dependency: Any | Sequence[Any] | None = None,
        user_model: type[BaseModel] | None = None,
        extra_context: dict[str, Any] | None = None,
        extra_user_attrs: dict[str, Any] | None = None,
    ) -> None:
        """Initialize the ZTestClient instance.

        Args:
            app: Target FastAPI application.
            user_id: Polymorphic identifier for the authenticated user (int, str, UUID).
            scopes: Security scopes to grant to the authenticated user.
            is_superuser: Boolean indicating whether superuser privileges are active.
            use_db: If True, wraps executions within transactional rollback savepoints.
            engine: Custom AsyncEngine instance to use instead of the global database manager.
            db_url: Explicit test database URL used when `engine` is None. Defaults to
                `Settings.DATABASE_TEST_URL`.
            allow_non_test_db: If True, allows running tests against `DATABASE_URL`.
                Defaults to False.
            db_dependency: Single or sequence of database session dependencies to override.
            user_dependency: Single or sequence of custom authentication dependencies to override.
            user_model: Custom Pydantic model class to validate and instantiate the mock user.
            extra_context: Key-value parameters to seed into the execution context store.
            extra_user_attrs: Additional properties to populate on the mock user instance.
        """
        self.app = app
        self._client: httpx.AsyncClient | None = None

        fixtures: list[ZTestFixture] = [
            ContainerSandbox(),
            EventDispatcherSandbox(),
        ]

        if use_db and engine is None:
            fixtures.append(
                TestDatabaseSandbox(
                    db_url=db_url,
                    allow_non_test_db=allow_non_test_db,
                )
            )

        fixtures.append(AppLifespan(app))

        if use_db:
            fixtures.append(
                DatabaseRollback(
                    engine=engine,
                    db_dependency=db_dependency,
                    app=app,
                )
            )

        if user_id is not None or extra_context:
            scopes_list = scopes or []
            fixtures.append(
                UserContext(
                    user_id=user_id,
                    scopes=scopes_list,
                    is_superuser=is_superuser,
                    extra_context=extra_context,
                )
            )

        if user_id is not None:
            scopes_list = scopes or []
            extra_attrs_dict = extra_user_attrs or {}
            extra_ctx_dict = extra_context or {}
            user_attrs = {
                "id": user_id,
                "is_active": True,
                "is_superuser": is_superuser,
                "scopes": scopes_list,
                **extra_attrs_dict,
            }

            async def get_mock_user() -> Any:
                ctx.user_id = user_id
                ctx.set("scopes", scopes_list)
                if is_superuser:
                    ctx.set("is_superuser", True)

                reserved_ctx_keys = {"action", "_schema_pruned"}
                for k, v in extra_attrs_dict.items():
                    if k in reserved_ctx_keys:
                        continue
                    if k == "all_restricted_fields":
                        ctx.restricted_fields = frozenset(v) if v else frozenset()
                    elif k == "restricted_fields":
                        if "all_restricted_fields" not in extra_attrs_dict:
                            ctx.restricted_fields = frozenset(v) if v else frozenset()
                    else:
                        ctx.set(k, v)

                for k, v in extra_ctx_dict.items():
                    if k == "restricted_fields":
                        ctx.restricted_fields = frozenset(v) if v else frozenset()
                    elif k == "user_id":
                        ctx.user_id = v
                    else:
                        ctx.set(k, v)

                if user_model is not None:
                    return user_model.model_validate(user_attrs)

                class GenericMockUser:
                    id = user_id
                    is_active = True

                    def __init__(self, attrs: dict[str, Any]) -> None:
                        self.id = user_id
                        self.is_active = True
                        self.is_superuser = is_superuser
                        self.scopes = scopes_list
                        for k, v in attrs.items():
                            setattr(self, k, v)

                GenericMockUser.is_superuser = is_superuser
                GenericMockUser.scopes = scopes_list

                return GenericMockUser(extra_attrs_dict)

            auth_stubs: list[Any] = [get_current_user_stub, get_optional_user_stub]
            if user_dependency is not None:
                if isinstance(user_dependency, (list, tuple, set)):
                    auth_stubs.extend(user_dependency)
                else:
                    auth_stubs.append(user_dependency)

            for stub in auth_stubs:
                fixtures.append(DependencyOverride(app, stub, get_mock_user))

        self._orchestrator = ZTest(*fixtures)

    async def __aenter__(self) -> httpx.AsyncClient:
        """Enter test scope, initialize sandbox fixtures, and return configured AsyncClient."""
        await self._orchestrator.setUp()
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        await self._client.__aenter__()
        return self._client

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit test scope, close HTTP client, and trigger teardown on sandbox fixtures."""
        if self._client:
            await self._client.__aexit__(exc_type, exc_val, exc_tb)
        await self._orchestrator.tearDown()


class BaseZTest(ABC):
    """Declarative base class for structuring async test suites."""

    app: Any = None
    user_id: Any = None
    is_active: bool = True
    is_superuser: bool = False
    scopes: list[str] | None = None
    engine: AsyncEngine | None = None
    db_url: str | None = None
    allow_non_test_db: bool = False
    db_dependency: Any | Sequence[Any] | None = None
    user_dependency: Any | Sequence[Any] | None = None
    user_model: type[BaseModel] | None = None
    extra_user_attrs: dict[str, Any] | None = None
    extra_context: dict[str, Any] | None = None

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[httpx.AsyncClient, None]:
        """Execute test case inside an automated ZTestClient context manager."""
        user_id_val = self.user_id if self.user_id is not None else uuid.uuid4()
        async with ZTestClient(
            app=self.app,
            user_id=user_id_val,
            scopes=self.scopes,
            is_superuser=self.is_superuser,
            engine=self.engine,
            db_url=self.db_url,
            allow_non_test_db=self.allow_non_test_db,
            db_dependency=self.db_dependency,
            user_dependency=self.user_dependency,
            user_model=self.user_model,
            extra_context=self.extra_context,
            extra_user_attrs=self.extra_user_attrs,
        ) as client:
            yield client
