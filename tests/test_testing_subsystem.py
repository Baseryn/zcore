import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi import Depends, FastAPI
from pydantic import BaseModel, ConfigDict
from sqlalchemy import MetaData, String, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from zcore import (
    Base,
    BaseRepository,
    BaseRouter,
    BaseService,
    Kernel,
    Plugin,
    Zchema,
    container,
    ctx,
    db_manager,
    get_db,
    register_exception_handlers,
    settings,
)
from zcore.context.context import _request_context_store
from zcore.kernel.events import EventDispatcher
from zcore.security import UserProtocol, get_current_user_stub, get_optional_user_stub
from zcore.testing import (
    BaseZTest,
    ContainerSandbox,
    DatabaseRollback,
    EventDispatcherSandbox,
    ZTest,
    ZTestClient,
    ZTestFixture,
    setup_test_database,
)
from zcore.testing import (
    TestDatabaseSandbox as DbSandbox,
)
from zcore.testing.fixtures import assert_safe_test_db_url
from zcore.web import RequestLogMiddleware, ScopedDependencyMiddleware


class DummyTask(Base):
    __tablename__ = "dummy_tasks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(100))


dummy_app = FastAPI()

lifespan_events = []


@asynccontextmanager
async def dummy_lifespan_ctx(app: FastAPI):
    lifespan_events.append("started")
    yield
    lifespan_events.append("shutdown")


lifespan_app = FastAPI(lifespan=dummy_lifespan_ctx)


@dummy_app.post("/tasks")
async def create_task(title: str, db: AsyncSession = Depends(get_db)):
    task = DummyTask(title=title)
    db.add(task)
    await db.flush()
    return {"id": str(task.id), "title": task.title}


@dummy_app.post("/tasks-commit")
async def create_task_commit(title: str, db: AsyncSession = Depends(get_db)):
    task = DummyTask(title=title)
    db.add(task)
    await db.commit()
    return {"id": str(task.id), "title": task.title}


@dummy_app.get("/me")
async def get_me(user: UserProtocol = Depends(get_current_user_stub)):
    return {
        "id": str(user.id),
        "is_superuser": user.is_superuser,
        "scopes": getattr(user, "scopes", []),
        "phone": getattr(user, "phone_number", None),
    }


@dummy_app.get("/optional-me")
async def get_optional_me(user: UserProtocol | None = Depends(get_optional_user_stub)):
    if user is None:
        return {"authenticated": False, "id": None}
    return {"authenticated": True, "id": str(user.id)}


@pytest.fixture(scope="module", autouse=True)
def setup_test_engine():
    db_manager.init_app(db_url=settings.DATABASE_TEST_URL)

    sync_eng = db_manager._engine.sync_engine

    @event.listens_for(sync_eng, "connect")
    def do_connect(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(sync_eng, "begin")
    def do_begin(conn):
        conn.exec_driver_sql("BEGIN")

    async def create_tables():
        async with db_manager._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def drop_tables():
        async with db_manager._engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

    async def close_manager():
        await db_manager.close()

    asyncio.run(create_tables())
    yield
    asyncio.run(drop_tables())
    asyncio.run(close_manager())


@pytest.mark.asyncio
async def test_database_rollback_isolation():
    task_id = None
    async with ZTestClient(dummy_app, use_db=True) as client:
        res = await client.post("/tasks?title=CleanCode")
        assert res.status_code == 200
        task_id = res.json()["id"]

    async with ZTestClient(dummy_app, use_db=True) as client, db_manager.session() as session:
        res = await session.execute(select(DummyTask).where(DummyTask.id == uuid.UUID(task_id)))
        assert res.scalars().first() is None


@pytest.mark.asyncio
async def test_container_sandbox():
    class MockService:
        pass

    interface = MockService
    implementation = MockService()

    async with ZTestClient(dummy_app, use_db=False):
        container.register_singleton(interface, implementation)
        assert container.resolve(interface) is implementation

    assert container.resolve(interface) is not implementation


@pytest.mark.asyncio
async def test_user_authentication_mocking():
    uid = uuid.uuid4()
    scopes = ["tasks:write", "tasks:read"]

    async with ZTestClient(
        dummy_app, user_id=uid, scopes=scopes, is_superuser=True, use_db=False
    ) as client:
        res = await client.get("/me")
        assert res.status_code == 200
        data = res.json()
        assert data["id"] == str(uid)
        assert data["is_superuser"] is True
        assert data["scopes"] == scopes


@pytest.mark.asyncio
async def test_extra_user_attributes():
    uid = uuid.uuid4()
    phone = "+15550100000"

    async with ZTestClient(
        dummy_app, user_id=uid, use_db=False, extra_user_attrs={"phone_number": phone}
    ) as client:
        res = await client.get("/me")
        assert res.status_code == 200
        data = res.json()
        assert data["phone"] == phone


@pytest.mark.asyncio
async def test_extra_context_variables():
    uid = uuid.uuid4()
    restricted = ["tasks.secret_key"]

    async with ZTestClient(
        dummy_app,
        user_id=uid,
        use_db=False,
        extra_context={"restricted_fields": frozenset(restricted)},
    ):
        assert ctx.restricted_fields == frozenset(restricted)


@pytest.mark.asyncio
async def test_extra_context_survives_request_log_middleware_for_auth_and_guest():
    middleware_app = FastAPI()
    middleware_app.add_middleware(ScopedDependencyMiddleware)
    middleware_app.add_middleware(RequestLogMiddleware)

    @middleware_app.get("/auth-ctx")
    async def read_auth_ctx(user: UserProtocol = Depends(get_current_user_stub)):
        return {
            "user_id": str(user.id),
            "tenant_id": ctx.get("tenant_id"),
            "restricted": sorted(ctx.restricted_fields),
        }

    @middleware_app.get("/guest-ctx")
    async def read_guest_ctx():
        return {
            "tenant_id": ctx.get("tenant_id"),
            "restricted": sorted(ctx.restricted_fields),
        }

    uid = uuid.uuid4()
    async with ZTestClient(
        middleware_app,
        user_id=uid,
        use_db=False,
        extra_context={"tenant_id": "tenant-alpha", "restricted_fields": ["dummy.secret"]},
    ) as client:
        auth_res = await client.get("/auth-ctx")
        assert auth_res.status_code == 200
        assert auth_res.json() == {
            "user_id": str(uid),
            "tenant_id": "tenant-alpha",
            "restricted": ["dummy.secret"],
        }

        guest_res = await client.get("/guest-ctx")
        assert guest_res.status_code == 200
        assert guest_res.json() == {
            "tenant_id": "tenant-alpha",
            "restricted": ["dummy.secret"],
        }

    async with ZTestClient(
        middleware_app,
        user_id=None,
        use_db=False,
        extra_context={"tenant_id": "anon-tenant", "restricted_fields": ["dummy.private"]},
    ) as guest_client:
        res = await guest_client.get("/guest-ctx")
        assert res.status_code == 200
        assert res.json() == {
            "tenant_id": "anon-tenant",
            "restricted": ["dummy.private"],
        }

    assert ctx.get("tenant_id") is None
    assert ctx.restricted_fields == frozenset()


@pytest.mark.asyncio
async def test_extra_user_attrs_all_restricted_fields_maps_to_context():
    middleware_app = FastAPI()
    middleware_app.add_middleware(RequestLogMiddleware)

    @middleware_app.get("/ctx-restricted")
    async def read_ctx(user: UserProtocol = Depends(get_current_user_stub)):
        return {"restricted": sorted(ctx.restricted_fields)}

    async with ZTestClient(
        middleware_app,
        user_id=uuid.uuid4(),
        use_db=False,
        extra_user_attrs={"all_restricted_fields": ["orders.cost", "orders.margin"]},
    ) as client:
        res = await client.get("/ctx-restricted")
        assert res.status_code == 200
        assert res.json() == {"restricted": ["orders.cost", "orders.margin"]}


@pytest.mark.asyncio
class TestClassBasedExecution(BaseZTest):
    app = dummy_app
    user_id = uuid.uuid4()
    is_superuser = True
    scopes: ClassVar[list[str]] = ["admin:delete"]
    extra_user_attrs: ClassVar[dict[str, Any]] = {"phone_number": "+15550101111"}

    async def test_class_based_test_run(self):
        async with self.run() as client:
            res = await client.get("/me")
            assert res.status_code == 200
            data = res.json()
            assert data["id"] == str(self.user_id)
            assert data["is_superuser"] is True
            assert data["scopes"] == self.scopes
            assert data["phone"] == "+15550101111"


@pytest.mark.asyncio
async def test_database_rollback_nested_commit():
    task_id = None
    async with ZTestClient(dummy_app, use_db=True) as client:
        res = await client.post("/tasks-commit?title=ExplicitCommit")
        assert res.status_code == 200
        task_id = res.json()["id"]

    async with ZTestClient(dummy_app, use_db=True) as client, db_manager.session() as session:
        res = await session.execute(select(DummyTask).where(DummyTask.id == uuid.UUID(task_id)))
        assert res.scalars().first() is None


@pytest.mark.asyncio
async def test_database_rollback_uninitialized_engine(monkeypatch: pytest.MonkeyPatch):
    original_engine = db_manager._engine
    monkeypatch.setattr(db_manager, "_engine", None)

    rollback_fixture = DatabaseRollback()
    with pytest.raises(RuntimeError) as exc:
        await rollback_fixture.setUp()
    assert str(exc.value) == "DatabaseManager engine is uninitialized."

    monkeypatch.setattr(db_manager, "_engine", original_engine)


@pytest.mark.asyncio
async def test_container_sandbox_deep_restore():
    class PreExistingService:
        pass

    class OverriddenService:
        pass

    container.register_singleton(PreExistingService, "original_singleton_value")
    container.register_scoped(OverriddenService, OverriddenService)

    sandbox = ContainerSandbox()
    await sandbox.setUp()

    container.register_singleton(PreExistingService, "new_temporary_value")
    assert container.resolve(PreExistingService) == "new_temporary_value"

    await sandbox.tearDown()
    assert container.resolve(PreExistingService) == "original_singleton_value"


@pytest.mark.asyncio
async def test_test_database_sandbox_protects_primary_url_and_blocks_close(tmp_path: Path):
    with pytest.raises(RuntimeError, match="active DATABASE_URL"):
        assert_safe_test_db_url(settings.DATABASE_URL, allow_non_test_db=False)

    assert_safe_test_db_url(settings.DATABASE_URL, allow_non_test_db=True)

    original_engine = db_manager._engine
    original_close = db_manager.close
    sandbox_url = f"sqlite+aiosqlite:///{(tmp_path / 'sandbox_test.db').as_posix()}"
    sandbox = DbSandbox(db_url=sandbox_url)

    await sandbox.setUp()
    try:
        assert db_manager._engine is not original_engine
        await db_manager.close()
        assert db_manager._engine is not None
    finally:
        await sandbox.tearDown()

    assert db_manager._engine is original_engine
    assert db_manager.close is original_close


def test_setup_test_database_outside_loop_and_ddl_hooks(tmp_path: Path):
    orig_engine = db_manager._engine
    orig_factory = db_manager._session_factory
    isolated_url = f"sqlite+aiosqlite:///{(tmp_path / 'setup_sync.db').as_posix()}"
    isolated_metadata = MetaData()

    with pytest.raises(RuntimeError, match="active DATABASE_URL"):
        setup_test_database(metadata=isolated_metadata, db_url=settings.DATABASE_URL)

    try:
        setup_test_database(
            metadata=isolated_metadata,
            db_url=isolated_url,
            drop_first=True,
            post_create_ddl="CREATE TABLE IF NOT EXISTS ddl_str (id INTEGER PRIMARY KEY)",
        )
        setup_test_database(
            metadata=isolated_metadata,
            db_url=isolated_url,
            drop_first=False,
            post_create_ddl=["CREATE TABLE IF NOT EXISTS ddl_list (id INTEGER PRIMARY KEY)"],
        )
        setup_test_database(
            metadata=isolated_metadata,
            db_url=isolated_url,
            drop_first=False,
            post_create_ddl=lambda conn: conn.execute(
                text("CREATE TABLE IF NOT EXISTS ddl_sync (id INTEGER PRIMARY KEY)")
            ),
        )

        async def verify_tables() -> set[str]:
            db_manager.init_app(db_url=isolated_url)
            try:
                async with db_manager._engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table'")
                        )
                    ).scalars().all()
                    return set(rows)
            finally:
                await db_manager.close()

        table_names = asyncio.run(verify_tables())
        assert {"ddl_str", "ddl_list", "ddl_sync"}.issubset(table_names)
    finally:
        db_manager._engine = orig_engine
        db_manager._session_factory = orig_factory


@pytest.mark.asyncio
async def test_setup_test_database_inside_running_loop_with_async_ddl(tmp_path: Path):
    orig_engine = db_manager._engine
    orig_factory = db_manager._session_factory
    isolated_url = f"sqlite+aiosqlite:///{(tmp_path / 'setup_async.db').as_posix()}"
    isolated_metadata = MetaData()

    async def async_ddl(conn: Any) -> None:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS ddl_async (id INTEGER PRIMARY KEY)"))

    try:
        setup_test_database(
            metadata=isolated_metadata,
            db_url=isolated_url,
            drop_first=True,
            post_create_ddl=async_ddl,
        )

        db_manager.init_app(db_url=isolated_url)
        try:
            async with db_manager._engine.connect() as conn:
                rows = (
                    await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
                ).scalars().all()
                assert "ddl_async" in set(rows)
        finally:
            await db_manager.close()
    finally:
        db_manager._engine = orig_engine
        db_manager._session_factory = orig_factory


@pytest.mark.asyncio
async def test_ztest_client_vanilla_fastapi_with_user_model_and_custom_deps():
    class CustomUserSchema(BaseModel):
        id: uuid.UUID
        is_active: bool = True
        is_superuser: bool = False
        scopes: list[str] = []
        plan: str = "pro"

    vanilla_app = FastAPI()

    async def vanilla_get_db() -> AsyncSession:
        raise NotImplementedError

    async def vanilla_get_user() -> CustomUserSchema:
        raise NotImplementedError

    @vanilla_app.post("/vanilla-tasks")
    async def create_vanilla_task(
        title: str,
        db: AsyncSession = Depends(vanilla_get_db),
        user: CustomUserSchema = Depends(vanilla_get_user),
    ):
        task = DummyTask(title=f"{user.plan}:{title}")
        db.add(task)
        await db.flush()
        return {"id": str(task.id), "title": task.title, "plan": user.plan}

    uid = uuid.uuid4()
    created_id = None

    async with ZTestClient(
        vanilla_app,
        user_id=uid,
        scopes=["tasks:create"],
        use_db=True,
        engine=db_manager._engine,
        db_dependency=vanilla_get_db,
        user_dependency=vanilla_get_user,
        user_model=CustomUserSchema,
        extra_user_attrs={"plan": "enterprise"},
    ) as client:
        res = await client.post("/vanilla-tasks?title=VanillaCheck")
        assert res.status_code == 200
        body = res.json()
        assert body["title"] == "enterprise:VanillaCheck"
        assert body["plan"] == "enterprise"
        created_id = body["id"]

    assert vanilla_app.dependency_overrides == {}

    async with db_manager.session() as session:
        check = await session.execute(
            select(DummyTask).where(DummyTask.id == uuid.UUID(created_id))
        )
        assert check.scalars().first() is None


@pytest.mark.asyncio
async def test_end_to_end_modular_plugin_crud_lifecycle():
    table_name = f"e2e_items_{uuid.uuid4().hex[:6]}"

    class E2EItem(Base):
        __tablename__ = table_name
        id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
        name: Mapped[str] = mapped_column(String(100))

    class E2EItemCreate(Zchema):
        __model__ = table_name
        name: str

    class E2EItemUpdate(Zchema):
        __model__ = table_name
        name: str | None = None

    class E2EItemOut(Zchema):
        __model__ = table_name
        id: uuid.UUID
        name: str
        model_config = ConfigDict(from_attributes=True)

    class E2EItemRepo(BaseRepository[E2EItem]):
        def __init__(self, db: AsyncSession) -> None:
            super().__init__(E2EItem, db)

    class E2EItemService(BaseService[E2EItem]):
        def __init__(self, repository: E2EItemRepo) -> None:
            super().__init__(E2EItem, repository)

    class E2EItemRouter(BaseRouter[E2EItemCreate, E2EItemUpdate]):
        model = E2EItem
        create_schema = E2EItemCreate
        update_schema = E2EItemUpdate
        schema_out = E2EItemOut
        service = E2EItemService
        prefix = f"/{table_name}"

    class E2EItemPlugin:
        name = table_name
        version = "0.1.0"
        dependencies: ClassVar[list[str]] = []

        def setup(self, app: FastAPI) -> None:
            app.include_router(E2EItemRouter().router)

        async def before_startup(self) -> None:
            pass

        async def on_startup(self) -> None:
            pass

        async def after_startup(self) -> None:
            pass

        async def on_shutdown(self) -> None:
            pass

    assert isinstance(E2EItemPlugin(), Plugin)

    e2e_app = FastAPI()
    kernel = Kernel()
    kernel.add_plugin(E2EItemPlugin())
    kernel.setup(e2e_app)
    e2e_app.router.lifespan_context = kernel.lifespan
    e2e_app.add_middleware(ScopedDependencyMiddleware)
    e2e_app.add_middleware(RequestLogMiddleware)
    register_exception_handlers(e2e_app)

    async with db_manager._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        scopes = [
            f"{table_name}:create",
            f"{table_name}:view",
            f"{table_name}:listview",
            f"{table_name}:update",
            f"{table_name}:delete",
        ]
        async with ZTestClient(
            e2e_app,
            user_id=uuid.uuid4(),
            scopes=scopes,
            use_db=True,
            engine=db_manager._engine,
        ) as client:
            r_post = await client.post(f"/{table_name}/", json={"name": "Widget"})
            assert r_post.status_code == 201
            item_id = r_post.json()["data"]["id"]

            r_get = await client.get(f"/{table_name}/{item_id}")
            assert r_get.status_code == 200
            assert r_get.json()["data"]["name"] == "Widget"

            r_patch = await client.patch(f"/{table_name}/{item_id}", json={"name": "Widget Pro"})
            assert r_patch.status_code == 200
            assert r_patch.json()["data"]["name"] == "Widget Pro"

            r_search = await client.post(
                f"/{table_name}/search",
                json={"filters": [{"field": "name", "op": "contains", "value": "Pro"}]},
            )
            assert r_search.status_code == 200
            assert len(r_search.json()["data"]) == 1

            r_del = await client.delete(f"/{table_name}/{item_id}")
            assert r_del.status_code == 200

            r_missing = await client.get(f"/{table_name}/{item_id}")
            assert r_missing.status_code == 404
    finally:
        async with db_manager._engine.begin() as conn:
            await conn.run_sync(E2EItem.__table__.drop, checkfirst=True)


@pytest.mark.asyncio
async def test_event_dispatcher_sandbox_isolates_subscribers():
    dispatcher = EventDispatcher()
    dispatcher.subscribe("baseline.evt", lambda: "baseline")

    sandbox = EventDispatcherSandbox(dispatcher=dispatcher)
    await sandbox.setUp()

    dispatcher.subscribe("temp.evt", lambda: "temp")
    dispatcher.subscribe("baseline.evt", lambda: "extra")
    assert len(dispatcher._subscribers["baseline.evt"]) == 2
    assert "temp.evt" in dispatcher._subscribers

    await sandbox.tearDown()
    assert len(dispatcher._subscribers["baseline.evt"]) == 1
    assert dispatcher._subscribers["temp.evt"] == []


@pytest.mark.asyncio
async def test_app_lifespan_execution():
    global lifespan_events
    lifespan_events.clear()

    async with ZTestClient(lifespan_app, use_db=False):
        assert "started" in lifespan_events
        assert "shutdown" not in lifespan_events

    assert "shutdown" in lifespan_events


@pytest.mark.asyncio
async def test_ztest_orchestrator_running_sequence():
    execution_order = []

    class DummySeqFixture(ZTestFixture):
        def __init__(self, identifier: str):
            self.identifier = identifier

        async def setUp(self) -> None:
            execution_order.append(f"{self.identifier}_setup")

        async def tearDown(self) -> None:
            execution_order.append(f"{self.identifier}_teardown")

    fixture_a = DummySeqFixture("A")
    fixture_b = DummySeqFixture("B")

    orchestrator = ZTest(fixture_a, fixture_b)
    await orchestrator.setUp()
    assert execution_order == ["A_setup", "B_setup"]

    await orchestrator.tearDown()
    assert execution_order == ["A_setup", "B_setup", "B_teardown", "A_teardown"]


@pytest.mark.asyncio
async def test_user_context_exception_safety():
    original_store = dict(_request_context_store.get())

    try:
        async with ZTestClient(dummy_app, user_id=uuid.uuid4(), use_db=False):
            raise ValueError("Forced error within execution block")
    except ValueError:
        pass

    assert _request_context_store.get() == original_store


@pytest.mark.asyncio
async def test_nested_ztest_clients():
    user_id_outer = uuid.uuid4()
    user_id_inner = uuid.uuid4()

    async with ZTestClient(dummy_app, user_id=user_id_outer, use_db=False):
        assert ctx.user_id == user_id_outer

        async with ZTestClient(dummy_app, user_id=user_id_inner, use_db=False):
            assert ctx.user_id == user_id_inner

        assert ctx.user_id == user_id_outer


@pytest.mark.asyncio
async def test_dependency_override_custom_preservation():
    class DevelopmentCustomDep:
        pass

    dummy_app.dependency_overrides[DevelopmentCustomDep] = lambda: "developer_preset"

    async with ZTestClient(dummy_app, user_id=uuid.uuid4(), use_db=False):
        assert dummy_app.dependency_overrides.get(DevelopmentCustomDep)() == "developer_preset"

    assert dummy_app.dependency_overrides.get(DevelopmentCustomDep)() == "developer_preset"
    del dummy_app.dependency_overrides[DevelopmentCustomDep]


@pytest.mark.asyncio
async def test_optional_user_mocking_authenticated():
    uid = uuid.uuid4()
    async with ZTestClient(dummy_app, user_id=uid, use_db=False) as client:
        res = await client.get("/optional-me")
        assert res.status_code == 200
        data = res.json()
        assert data["authenticated"] is True
        assert data["id"] == str(uid)


@pytest.mark.asyncio
async def test_optional_user_mocking_guest():
    async with ZTestClient(dummy_app, use_db=False) as client:
        res = await client.get("/optional-me")
        assert res.status_code == 200
        data = res.json()
        assert data["authenticated"] is False
        assert data["id"] is None
