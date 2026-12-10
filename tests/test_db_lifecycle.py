import datetime
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    Numeric,
    String,
    Uuid,
    select,
)

import zcore.db.events as db_events_mod
from zcore.config import DatabaseSettings, settings
from zcore.db.events import dispatch_db_event, register_db_event_dispatcher
from zcore.db.setup import Actions, Base, DatabaseManager
from zcore.db.uow import UnitOfWork
from zcore.db.utils import coerce_column_value, is_field_restricted, register_model_aliases
from zcore.exceptions.base import ValidationError
from zcore.kernel.events import EventDispatcher


@pytest.mark.parametrize(
    "db_url, pool_size, max_overflow",
    [
        ("sqlite+aiosqlite:///:memory:", 5, 10),
        ("sqlite+aiosqlite:///:memory:", 10, 20),
    ],
)
@pytest.mark.anyio
async def test_db_manager_init(db_url: str, pool_size: int, max_overflow: int) -> None:
    manager = DatabaseManager()
    manager.init_app(db_url=db_url, pool_size=pool_size, max_overflow=max_overflow, echo=False)

    assert manager._engine is not None
    assert manager._session_factory is not None

    await manager.close()


def test_db_manager_non_sqlite_vs_sqlite_engine_kwargs() -> None:
    manager = DatabaseManager()
    mock_engine = MagicMock()
    mock_engine.dialect.name = "postgresql"
    mock_engine.sync_engine.dialect.name = "postgresql"

    with (
        patch("zcore.db.setup.create_async_engine", return_value=mock_engine) as mock_create,
        patch.object(manager, "_register_query_logger"),
    ):
        cfg = DatabaseSettings(
            url="postgresql+asyncpg://user:pass@localhost:5432/app",
            pool_size=12,
            max_overflow=24,
            pool_recycle=900,
            connect_args={"ssl": "require"},
            execution_options={"isolation_level": "READ COMMITTED"},
            extra_engine_kwargs={"echo_pool": True},
        )
        manager.init_app(config=cfg)

        _, kwargs = mock_create.call_args
        assert kwargs["pool_size"] == 12
        assert kwargs["max_overflow"] == 24
        assert kwargs["pool_recycle"] == 900
        assert kwargs["connect_args"] == {"ssl": "require"}
        assert kwargs["execution_options"] == {"isolation_level": "READ COMMITTED"}
        assert kwargs["echo_pool"] is True

    mock_sqlite_engine = MagicMock()
    mock_sqlite_engine.dialect.name = "sqlite"
    mock_sqlite_engine.sync_engine.dialect.name = "sqlite"

    with (
        patch(
            "zcore.db.setup.create_async_engine", return_value=mock_sqlite_engine
        ) as mock_create_sqlite,
        patch.object(manager, "_register_query_logger"),
    ):
        manager.init_app(db_url="sqlite+aiosqlite:///:memory:", pool_size=12, max_overflow=24)
        _, sqlite_kwargs = mock_create_sqlite.call_args
        assert "pool_size" not in sqlite_kwargs
        assert "max_overflow" not in sqlite_kwargs
        assert "pool_recycle" not in sqlite_kwargs


def test_base_actions_and_missing_tablename_error() -> None:
    class ValidActionModel(Base):
        __tablename__ = "valid_orders"
        id = Column(Integer, primary_key=True)

    actions = ValidActionModel.actions()
    assert isinstance(actions, Actions)
    assert actions.LISTVIEW == "valid_orders:listview"
    assert actions.VIEW == "valid_orders:view"
    assert actions.CREATE == "valid_orders:create"
    assert actions.UPDATE == "valid_orders:update"
    assert actions.DELETE == "valid_orders:delete"
    assert actions.LOOKUP == "valid_orders:lookup"

    class AbstractModelWithoutTable(Base):
        __abstract__ = True

    with pytest.raises(AttributeError, match="does not have a __tablename__"):
        AbstractModelWithoutTable.actions()


@pytest.mark.anyio
async def test_db_events_dispatch_and_error_isolation() -> None:
    original_dispatcher = db_events_mod._global_dispatcher
    try:
        db_events_mod._global_dispatcher = None
        await dispatch_db_event("item.created", {"id": 1})

        dispatcher = EventDispatcher()
        received: list[Any] = []

        async def ok_listener(payload: Any) -> None:
            received.append(payload)

        dispatcher.subscribe("item.created", ok_listener)
        register_db_event_dispatcher(dispatcher)

        await dispatch_db_event("item.created", {"id": 42})
        assert received == [{"id": 42}]

        failing_dispatcher = MagicMock()
        failing_dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("dispatcher crash"))
        register_db_event_dispatcher(failing_dispatcher)
        await dispatch_db_event("item.failed", {"id": 99})
    finally:
        db_events_mod._global_dispatcher = original_dispatcher


@pytest.mark.parametrize(
    "exception_class",
    [
        ValueError,
        RuntimeError,
        TypeError,
    ],
)
@pytest.mark.anyio
async def test_db_session_rollback_on_error(exception_class: type[Exception]) -> None:
    manager = DatabaseManager()
    mock_session = AsyncMock()

    @asynccontextmanager
    async def mock_session_ctx() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    manager._session_factory = mock_session_ctx

    with pytest.raises(exception_class):
        async with manager.session() as session:
            assert session is mock_session
            raise exception_class("Simulated database error")

    mock_session.rollback.assert_called_once()


@pytest.mark.parametrize(
    "events_to_register",
    [
        [("user.created", {"id": str(uuid.uuid4())})],
        [
            ("order.created", {"id": str(uuid.uuid4())}),
            ("inventory.decremented", {"sku": "SKU-123", "qty": 1}),
        ],
        [],
    ],
)
@pytest.mark.anyio
async def test_uow_commit_emits_events(
    events_to_register: list[tuple[str, dict[str, Any]]],
) -> None:
    session = AsyncMock()
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    call_order: list[str] = []

    async def track_commit() -> None:
        call_order.append("commit")

    async def track_dispatch(event: str, payload: Any) -> list[Any]:
        call_order.append(f"dispatch:{event}")
        return []

    session.commit.side_effect = track_commit
    dispatcher.dispatch.side_effect = track_dispatch

    for event_name, payload in events_to_register:
        uow.register_event(event_name, payload)

    await uow.commit()

    if events_to_register:
        assert call_order[0] == "commit"
        for i, (event_name, _) in enumerate(events_to_register):
            assert call_order[i + 1] == f"dispatch:{event_name}"
    else:
        assert call_order == ["commit"]


@pytest.mark.parametrize(
    "exception_class, events_to_register",
    [
        (ValueError, [("payment.failed", {"amount": 100})]),
        (RuntimeError, [("log.error", {"msg": "failure"}), ("alert.sent", {})]),
    ],
)
@pytest.mark.anyio
async def test_uow_rollback_clears_events(
    exception_class: type[Exception], events_to_register: list[tuple[str, dict[str, Any]]]
) -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    for event_name, payload in events_to_register:
        uow.register_event(event_name, payload)

    await uow.rollback()
    assert len(uow._pending_events) == 0
    dispatcher.dispatch.assert_not_called()

    for event_name, payload in events_to_register:
        uow.register_event(event_name, payload)

    with pytest.raises(exception_class):
        async with uow:
            raise exception_class("Simulated processing error")

    assert len(uow._pending_events) == 0
    dispatcher.dispatch.assert_not_called()
    session.rollback.assert_called()


@pytest.mark.anyio
async def test_db_manager_uninitialized_access() -> None:
    manager = DatabaseManager()
    with pytest.raises(RuntimeError):
        async with manager.session():
            pass


@pytest.mark.anyio
async def test_db_manager_sql_logger_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    listeners = {}

    def mock_listens_for(target, identifier):
        def decorator(fn):
            listeners[identifier] = fn
            return fn

        return decorator

    with (
        patch("sqlalchemy.event.listens_for", mock_listens_for),
        patch("structlog.get_logger") as mock_get_logger,
    ):
        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        manager = DatabaseManager()
        sync_engine_mock = MagicMock()
        sync_engine_mock.dialect.name = "postgresql"

        manager._register_query_logger(sync_engine_mock)

        assert "before_cursor_execute" in listeners
        assert "after_cursor_execute" in listeners

        monkeypatch.setattr(settings.LOGGING, "log_sql_queries", True)

        mock_context = MagicMock()
        listeners["before_cursor_execute"](None, None, "SELECT 1", {}, mock_context, False)
        assert hasattr(mock_context, "_query_start_time")

        listeners["after_cursor_execute"](None, None, "SELECT 1", {}, mock_context, False)
        mock_logger.info.assert_called_once()

        for filtered_sql in (
            "BEGIN",
            "COMMIT",
            "ROLLBACK",
            "SAVEPOINT sp1",
            "RELEASE SAVEPOINT sp1",
            "SELECT pg_backend_pid()",
            "SELECT * FROM pg_catalog.pg_tables",
            "SELECT * FROM information_schema.tables",
            "SELECT name FROM sqlite_master",
        ):
            mock_logger.reset_mock()
            listeners["after_cursor_execute"](None, None, filtered_sql, {}, mock_context, False)
            mock_logger.info.assert_not_called()


@pytest.mark.anyio
async def test_db_manager_session_propagates_exception() -> None:
    manager = DatabaseManager()
    mock_session = AsyncMock()

    @asynccontextmanager
    async def mock_session_ctx() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    manager._session_factory = mock_session_ctx

    with pytest.raises(ValueError, match="Internal Error"):
        async with manager.session():
            raise ValueError("Internal Error")

    mock_session.rollback.assert_called_once()


@pytest.mark.anyio
async def test_uow_event_handler_failure_gracefulness() -> None:
    session = AsyncMock()
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    uow.register_event("e1", {})
    uow.register_event("e2", {})

    call_order = []

    async def mock_dispatch(event: str, payload: Any) -> list[Any]:
        call_order.append(event)
        if event == "e1":
            raise ValueError("E1 handler failed")
        return []

    dispatcher.dispatch.side_effect = mock_dispatch

    await uow.commit()

    assert call_order == ["e1", "e2"]
    assert len(uow._pending_events) == 0


@pytest.mark.anyio
async def test_uow_db_commit_failure() -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    session.commit.side_effect = Exception("DB error")
    uow.register_event("e1", {})

    with pytest.raises(Exception, match="DB error"):
        await uow.commit()

    session.rollback.assert_called_once()
    dispatcher.dispatch.assert_not_called()
    assert len(uow._pending_events) == 0


@pytest.mark.anyio
async def test_uow_managed_flag() -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    assert session.info.get("uow_managed") is not True

    async with uow:
        assert session.info.get("uow_managed") is True

    assert session.info.get("uow_managed") is False


@pytest.mark.anyio
async def test_uow_context_manager_auto_commit() -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    uow.register_event("e1", {})

    async with uow:
        pass

    session.commit.assert_called_once()
    dispatcher.dispatch.assert_called_once_with("e1", {})


@pytest.mark.anyio
async def test_uow_context_manager_auto_rollback() -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    uow.register_event("e1", {})

    with pytest.raises(ValueError, match="Err"):
        async with uow:
            raise ValueError("Err")

    session.rollback.assert_called_once()
    dispatcher.dispatch.assert_not_called()
    assert len(uow._pending_events) == 0


@pytest.mark.anyio
async def test_uow_nested_savepoint_rollback_preserves_outer_transaction() -> None:
    table_name = f"uow_nested_{uuid.uuid4().hex[:6]}"

    class UowNestedModel(Base):
        __tablename__ = table_name
        id = Column(Integer, primary_key=True, autoincrement=True)
        label = Column(String, nullable=False)

    manager = DatabaseManager()
    manager.init_app(db_url="sqlite+aiosqlite:///:memory:")
    async with manager._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    dispatcher = EventDispatcher()
    dispatched: list[tuple[str, Any]] = []
    dispatcher.subscribe("outer.ok", lambda payload: dispatched.append(("outer.ok", payload)))
    dispatcher.subscribe("inner.fail", lambda payload: dispatched.append(("inner.fail", payload)))

    async with manager.session() as session:
        outer_uow = UnitOfWork(session, dispatcher)
        inner_uow = UnitOfWork(session, dispatcher)

        async with outer_uow:
            session.add(UowNestedModel(label="outer_row"))
            await session.flush()
            outer_uow.register_event("outer.ok", {"step": 1})

            with pytest.raises(RuntimeError, match="inner error"):
                async with inner_uow:
                    session.add(UowNestedModel(label="inner_row"))
                    await session.flush()
                    inner_uow.register_event("inner.fail", {"step": 2})
                    raise RuntimeError("inner error")

            assert session.info["uow_depth"] == 1
            assert session.info["uow_managed"] is True

        assert session.info["uow_depth"] == 0
        assert session.info["uow_managed"] is False

    async with manager.session() as verify_session:
        rows = (await verify_session.execute(select(UowNestedModel))).scalars().all()
        assert [r.label for r in rows] == ["outer_row"]

    assert dispatched == [("outer.ok", {"step": 1})]
    await manager.close()


@pytest.mark.anyio
async def test_uow_three_level_nested_rollback_trims_child_savepoint_and_events() -> None:
    table_name = f"uow_three_lvl_{uuid.uuid4().hex[:6]}"

    class UowThreeLvlModel(Base):
        __tablename__ = table_name
        id = Column(Integer, primary_key=True, autoincrement=True)
        label = Column(String, nullable=False)

    manager = DatabaseManager()
    manager.init_app(db_url="sqlite+aiosqlite:///:memory:")
    async with manager._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    dispatcher = EventDispatcher()
    dispatched: list[str] = []
    dispatcher.subscribe("e1", lambda _: dispatched.append("e1"))
    dispatcher.subscribe("e2", lambda _: dispatched.append("e2"))
    dispatcher.subscribe("e3", lambda _: dispatched.append("e3"))

    async with manager.session() as session:
        uow1 = UnitOfWork(session, dispatcher)
        uow2 = UnitOfWork(session, dispatcher)
        uow3 = UnitOfWork(session, dispatcher)

        async with uow1:
            session.add(UowThreeLvlModel(label="row_1"))
            await session.flush()
            uow1.register_event("e1", {})

            with pytest.raises(RuntimeError, match="lvl2 fail"):
                async with uow2:
                    session.add(UowThreeLvlModel(label="row_2"))
                    await session.flush()
                    uow2.register_event("e2", {})

                    async with uow3:
                        session.add(UowThreeLvlModel(label="row_3"))
                        await session.flush()
                        uow3.register_event("e3", {})

                    raise RuntimeError("lvl2 fail")

            assert session.info["uow_depth"] == 1

    async with manager.session() as verify_session:
        rows = (await verify_session.execute(select(UowThreeLvlModel))).scalars().all()
        assert [r.label for r in rows] == ["row_1"]

    assert dispatched == ["e1"]
    await manager.close()


@pytest.mark.anyio
async def test_uow_reentrant_same_instance_explicit_inner_rollback_and_post_events() -> None:
    table_name = f"uow_reentrant_{uuid.uuid4().hex[:6]}"

    class UowReentrantModel(Base):
        __tablename__ = table_name
        id = Column(Integer, primary_key=True, autoincrement=True)
        label = Column(String, nullable=False)

    manager = DatabaseManager()
    manager.init_app(db_url="sqlite+aiosqlite:///:memory:")
    async with manager._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    dispatcher = EventDispatcher()
    dispatched: list[str] = []
    dispatcher.subscribe("outer.before", lambda _: dispatched.append("outer.before"))
    dispatcher.subscribe("inner.dropped", lambda _: dispatched.append("inner.dropped"))
    dispatcher.subscribe("outer.after", lambda _: dispatched.append("outer.after"))

    async with manager.session() as session:
        shared_uow = UnitOfWork(session, dispatcher)
        async with shared_uow:
            session.add(UowReentrantModel(label="kept"))
            await session.flush()
            shared_uow.register_event("outer.before", {})

            async with shared_uow:
                session.add(UowReentrantModel(label="rolled_back"))
                await session.flush()
                shared_uow.register_event("inner.dropped", {})
                await shared_uow.rollback()

            shared_uow.register_event("outer.after", {})
            assert session.info["uow_depth"] == 1

        assert session.info["uow_depth"] == 0
        assert session.info["uow_managed"] is False

    async with manager.session() as verify_session:
        rows = (await verify_session.execute(select(UowReentrantModel))).scalars().all()
        assert [r.label for r in rows] == ["kept"]

    assert dispatched == ["outer.before", "outer.after"]
    await manager.close()


@pytest.mark.anyio
async def test_uow_explicit_outer_rollback_skips_commit_on_exit() -> None:
    session = AsyncMock()
    session.info = {}
    dispatcher = AsyncMock()
    uow = UnitOfWork(session, dispatcher)

    async with uow:
        uow.register_event("should.drop", {})
        await uow.rollback()

    session.rollback.assert_called_once()
    session.commit.assert_not_called()
    dispatcher.dispatch.assert_not_called()
    assert session.info["uow_depth"] == 0
    assert session.info["uow_managed"] is False


@pytest.mark.anyio
async def test_database_manager_init_with_database_settings_object() -> None:
    config = DatabaseSettings(
        url="sqlite+aiosqlite:///:memory:",
        pool_size=10,
        max_overflow=20,
        pool_recycle=3600,
        pool_pre_ping=True,
        connect_args={"timeout": 30},
        execution_options={"isolation_level": "AUTOCOMMIT"},
    )
    manager = DatabaseManager()
    manager.init_app(config=config)
    assert manager._engine is not None
    assert manager._session_factory is not None
    await manager.close()


def test_database_manager_init_missing_url_raises_value_error() -> None:
    manager = DatabaseManager()
    with pytest.raises(ValueError, match="A valid database URL must be provided"):
        manager.init_app(db_url=None, config={"url": None})


def test_sql_query_logger_suppression_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    listeners = {}

    def mock_listens_for(target: Any, identifier: str) -> Any:
        def decorator(fn: Any) -> Any:
            listeners[identifier] = fn
            return fn

        return decorator

    with (
        patch("sqlalchemy.event.listens_for", mock_listens_for),
        patch("structlog.get_logger") as mock_get_logger,
    ):
        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        manager = DatabaseManager()
        sync_engine_mock = MagicMock()
        sync_engine_mock.dialect.name = "postgresql"
        manager._register_query_logger(sync_engine_mock)

        mock_context = MagicMock()
        listeners["before_cursor_execute"](None, None, "SELECT 1", {}, mock_context, False)

        monkeypatch.setattr(settings.LOGGING, "log_sql_queries", False)
        monkeypatch.setattr(settings.LOGGING, "slow_query_threshold_ms", None)
        listeners["after_cursor_execute"](None, None, "SELECT 1", {}, mock_context, False)
        mock_logger.info.assert_not_called()


def test_sql_query_logger_slow_query_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    listeners = {}

    def mock_listens_for(target: Any, identifier: str) -> Any:
        def decorator(fn: Any) -> Any:
            listeners[identifier] = fn
            return fn

        return decorator

    with (
        patch("sqlalchemy.event.listens_for", mock_listens_for),
        patch("structlog.get_logger") as mock_get_logger,
    ):
        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        manager = DatabaseManager()
        sync_engine_mock = MagicMock()
        sync_engine_mock.dialect.name = "postgresql"
        manager._register_query_logger(sync_engine_mock)

        monkeypatch.setattr(settings.LOGGING, "log_sql_queries", True)
        monkeypatch.setattr(settings.LOGGING, "slow_query_threshold_ms", 100.0)

        fast_context = MagicMock()
        fast_context._query_start_time = 1000.0
        with patch("time.perf_counter", return_value=1000.01):
            listeners["after_cursor_execute"](None, None, "SELECT 1", {}, fast_context, False)
        mock_logger.info.assert_not_called()

        slow_context = MagicMock()
        slow_context._query_start_time = 1000.0
        with patch("time.perf_counter", return_value=1000.20):
            listeners["after_cursor_execute"](None, None, "SELECT 1", {}, slow_context, False)
        mock_logger.info.assert_called_once()


def test_coerce_column_value_edge_cases() -> None:
    class CoercionModel(Base):
        __tablename__ = f"coercion_{uuid.uuid4().hex[:6]}"
        id = Column(Integer, primary_key=True)
        dt_tz = Column(DateTime(timezone=True))
        dt_naive = Column(DateTime(timezone=False))
        only_date = Column(Date)
        flag = Column(Boolean)
        score = Column(Float)
        amount = Column(Numeric(10, 2))
        uid = Column(Uuid)

    assert coerce_column_value(CoercionModel.id, None) is None

    tz_from_z = coerce_column_value(CoercionModel.dt_tz, "2026-12-09T10:00:00Z")
    assert tz_from_z == datetime.datetime(2026, 12, 9, 10, 0, 0, tzinfo=datetime.UTC)

    tz_from_naive = coerce_column_value(
        CoercionModel.dt_tz, datetime.datetime(2026, 12, 9, 10, 0, 0)
    )
    assert tz_from_naive.tzinfo == datetime.UTC

    naive_from_offset = coerce_column_value(
        CoercionModel.dt_naive, "2026-12-09T12:00:00+02:00"
    )
    assert naive_from_offset == datetime.datetime(2026, 12, 9, 10, 0, 0)
    assert naive_from_offset.tzinfo is None

    assert coerce_column_value(CoercionModel.only_date, "2026-12-09T15:30:00") == datetime.date(
        2026, 12, 9
    )
    assert coerce_column_value(
        CoercionModel.only_date, datetime.datetime(2026, 12, 9, 15, 30, 0)
    ) == datetime.date(2026, 12, 9)

    for truthy in ("t", "y", "yes", "1", "true", True):
        assert coerce_column_value(CoercionModel.flag, truthy) is True
    for falsy in ("f", "n", "no", "0", "false", False):
        assert coerce_column_value(CoercionModel.flag, falsy) is False

    with pytest.raises(ValidationError):
        coerce_column_value(CoercionModel.flag, "maybe")

    for col in (CoercionModel.id, CoercionModel.score, CoercionModel.amount):
        with pytest.raises(ValidationError):
            coerce_column_value(col, True)

    assert coerce_column_value(CoercionModel.amount, 12.34) == Decimal("12.34")
    assert coerce_column_value(
        CoercionModel.uid, "12345678-1234-5678-1234-567812345678"
    ) == uuid.UUID("12345678-1234-5678-1234-567812345678")


def test_is_field_restricted_with_registered_aliases() -> None:
    class AliasTargetModel(Base):
        __tablename__ = f"tb_accounts_{uuid.uuid4().hex[:6]}"
        id = Column(Integer, primary_key=True)
        balance = Column(Integer)
        title = Column(String)

    register_model_aliases(AliasTargetModel, ["account_domain"])

    rules = {"account_domain.view.balance"}
    assert is_field_restricted("balance", AliasTargetModel, rules, action="view") is True
    assert is_field_restricted("balance", AliasTargetModel, rules, action="create") is False
    assert is_field_restricted("title", AliasTargetModel, rules, action="view") is False

    assert is_field_restricted("title", AliasTargetModel, {"account_domain"}, action="view") is True


@pytest.mark.anyio
async def test_database_custom_json_serializer_support() -> None:
    table_name = f"json_test_{uuid.uuid4().hex[:6]}"

    class JsonTestModel(Base):
        __tablename__ = table_name
        id = Column(Integer, primary_key=True, autoincrement=True)
        payload = Column(JSON, nullable=False)

    manager = DatabaseManager()
    manager.init_app(db_url="sqlite+aiosqlite:///:memory:")

    async with manager._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    test_uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    test_decimal = Decimal("99.95")
    test_dt = datetime.datetime(2026, 7, 2, 10, 0, 0)

    async with manager.session() as session:
        record = JsonTestModel(
            payload={
                "uid": test_uid,
                "decimal": test_decimal,
                "dt": test_dt,
            }
        )
        session.add(record)
        await session.commit()
        record_id = record.id

    async with manager.session() as session:
        result = await session.execute(select(JsonTestModel).where(JsonTestModel.id == record_id))
        fetched = result.scalar_one()
        assert fetched.payload["uid"] == str(test_uid)
        assert fetched.payload["decimal"] == str(test_decimal)
        assert "2026-07-02" in fetched.payload["dt"]

    await manager.close()
