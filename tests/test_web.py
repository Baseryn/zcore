import asyncio
import datetime
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import PlainTextResponse
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import Column, Integer, String, Uuid
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from zcore.config import settings
from zcore.context.context import ZContext, ctx
from zcore.db.pagination import (
    CursorPagination,
    PageNumberPagination,
    PageNumberParams,
    PaginatedResult,
)
from zcore.db.repository import BaseRepository
from zcore.db.setup import Base, db_manager
from zcore.exceptions.base import AppException, EntityNotFound
from zcore.exceptions.handlers import app_exception_handler, register_exception_handlers
from zcore.kernel.di import _current_scope_id, container
from zcore.security.dependencies import get_current_user_stub
from zcore.service.base import BaseService
from zcore.testing import ZTestClient
from zcore.utils.timezone import get_app_timezone
from zcore.web.api_router import ZCoreAPIRoute, ZCoreRequest
from zcore.web.base_router import BaseRouter, RouteKey
from zcore.web.middleware import RequestLogMiddleware, ScopedDependencyMiddleware
from zcore.web.projection import Zchema
from zcore.web.streams import StreamManager, init_stream_redis


class DummyModel:
    __tablename__ = "dummy"

    @classmethod
    def actions(cls) -> Any:
        mock_actions = MagicMock()
        mock_actions.CREATE = "dummy:create"
        mock_actions.VIEW = "dummy:view"
        mock_actions.LISTVIEW = "dummy:listview"
        mock_actions.LOOKUP = "dummy:lookup"
        mock_actions.UPDATE = "dummy:update"
        mock_actions.DELETE = "dummy:delete"
        return mock_actions


class DummyCreate(BaseModel):
    name: str


class DummyUpdate(BaseModel):
    name: str


class DummyLookup(BaseModel):
    id: str
    name: str


class DummyOut(Zchema):
    __model__ = "dummy"
    id: str
    name: str
    password: str = ""


class NestedProfile(Zchema):
    __model__ = "profile"
    phone: str
    city: str


class DummyOutWithNested(Zchema):
    __model__ = "dummy"
    id: str
    name: str
    profile: NestedProfile


class PrivateFieldModel(Zchema):
    __model__ = "secret_entity"
    __private__: ClassVar[set[str]] = {"cost_price", "internal_notes"}
    id: str
    name: str
    cost_price: float = 0.0
    internal_notes: str | None = None


class CyclicNodeSchema(Zchema):
    __model__ = "node"
    name: str
    secret: str = "hidden"
    children: ClassVar[list["CyclicNodeSchema"]] = []


class ActionNamedFieldSchema(Zchema):
    __model__ = "item"
    view: str
    name: str


class SearchCursorItem(Zchema):
    __model__ = "cursor_dummy"
    id: str
    code: int
    tag: str


class MockCursorSearchService:
    def __init__(self) -> None:
        self.items = [
            SearchCursorItem(
                id=f"10000000-0000-0000-0000-00000000000{i}", code=i * 10, tag=f"tag_{i}"
            )
            for i in range(5)
        ]

    async def search(
        self,
        search_in: Any,
        pagination: Any = None,
        fields: Any = None,
        options: Any = None,
    ) -> Any:
        order = search_in.sort[0].order if search_in.sort else "desc"
        sorted_items = sorted(self.items, key=lambda x: x.code, reverse=(order == "desc"))
        size = pagination.size if pagination else len(sorted_items)
        data = sorted_items[:size]
        has_more = len(sorted_items) > size
        return PaginatedResult(
            data=data,
            meta={
                "next_cursor": "eyJ2YWx1ZSI6IDIwfQ" if has_more else None,
                "has_more": has_more,
                "size": size,
            },
        )


class TargetService:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def get(self, id: uuid.UUID) -> DummyOut:
        return DummyOut(id=str(id), name=self.payload["name"], password=self.payload["password"])

    async def get_by_pk(self, target: Any) -> DummyOut:
        return DummyOut(
            id=str(target), name=self.payload["name"], password=self.payload["password"]
        )

    async def get_list(self, pagination: Any = None) -> list[Any]:
        return []


class MockFullService:
    def __init__(self) -> None:
        self.deleted_ids: list[tuple[uuid.UUID, bool]] = []
        self.update_calls: list[tuple[Any, Any, bool]] = []

    async def create(self, schema: DummyCreate) -> DummyOut:
        return DummyOut(id="123", name=schema.name, password="safe")

    async def get(self, id: uuid.UUID) -> DummyOut:
        return DummyOut(id=str(id), name="retrieved", password="safe")

    async def get_by_pk(self, target: Any) -> DummyOut:
        return DummyOut(id=str(target), name="retrieved", password="safe")

    async def get_list(self, pagination: Any = None) -> Any:
        data = [DummyOut(id="1", name="n1", password="s1")]
        if pagination and isinstance(pagination, PageNumberParams):
            return PaginatedResult(data=data, meta={"total": 1, "page": pagination.page})
        return data

    async def search(
        self, search_in: Any, pagination: Any = None, fields: Any = None, options: Any = None
    ) -> Any:
        return [DummyOut(id="1", name="search_res", password="s1")]

    async def update(self, id: uuid.UUID, schema: DummyUpdate, partial: bool = False) -> DummyOut:
        self.update_calls.append((id, schema, partial))
        name = schema.name if schema.name else "patched"
        return DummyOut(id=str(id), name=name, password="safe")

    async def delete(self, id: uuid.UUID, force: bool = False) -> None:
        self.deleted_ids.append((id, force))


@pytest.mark.parametrize(
    "router_attrs, expected_error_msg",
    [
        (
            {"service": None},
            "Service class must be defined",
        ),
        (
            {"service": MagicMock(), "create_schema": None, "exclude": set()},
            "POST route is enabled",
        ),
        (
            {
                "service": MagicMock(),
                "create_schema": DummyCreate,
                "update_schema": None,
                "exclude": set(),
            },
            "UPDATE/PATCH route is enabled",
        ),
        (
            {
                "service": MagicMock(),
                "create_schema": DummyCreate,
                "update_schema": DummyUpdate,
                "model": None,
            },
            "Model class must be defined",
        ),
    ],
)
def test_router_auto_scaffolding_validation_errors(
    router_attrs: dict[str, Any], expected_error_msg: str
) -> None:
    attrs = {
        "model": DummyModel,
        "create_schema": DummyCreate,
        "update_schema": DummyUpdate,
        "schema_out": DummyOut,
    }
    attrs.update(router_attrs)
    router_cls = type("TestRouter", (BaseRouter,), attrs)
    with pytest.raises(ValueError) as exc_info:
        router_cls()
    assert expected_error_msg in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "restricted_fields, payload_in, expected_payload_out, expected_vary",
    [
        (
            {"dummy.password", "resource.dummy.password"},
            {"id": "12345678-1234-5678-1234-567812345678", "name": "UserA", "password": "hash"},
            {"id": "12345678-1234-5678-1234-567812345678", "name": "UserA"},
            ["Authorization", "Cookie"],
        ),
        (
            set(),
            {"id": "12345678-1234-5678-1234-567812345678", "name": "UserA", "password": "hash"},
            {"id": "12345678-1234-5678-1234-567812345678", "name": "UserA", "password": "hash"},
            [],
        ),
    ],
)
async def test_router_schema_projection_pruning(
    monkeypatch: pytest.MonkeyPatch,
    restricted_fields: set[str],
    payload_in: dict[str, Any],
    expected_payload_out: dict[str, Any],
    expected_vary: list[str],
) -> None:
    monkeypatch.setattr(
        ZContext, "restricted_fields", property(lambda self: frozenset(restricted_fields))
    )
    app = FastAPI()
    mock_service = TargetService(payload_in)
    container.register_singleton(TargetService, mock_service)

    class TargetRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = TargetService
        prefix = "/items"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    router_inst = TargetRouter()
    app.include_router(router_inst.router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/items/12345678-1234-5678-1234-567812345678")
        assert response.status_code == 200
        json_data = response.json()
        assert json_data["data"] == expected_payload_out
        vary_header = response.headers.get("vary", "")
        for header in expected_vary:
            assert header.lower() in vary_header.lower()
        if expected_vary:
            schema_resp = await client.get("/items/_schema?action=view")
            assert schema_resp.status_code == 200
            schema_data = schema_resp.json()
            assert "password" not in schema_data["data"]["properties"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "custom_request_id, expect_valid_uuid",
    [
        ("my-custom-request-id-123", False),
        (None, True),
    ],
)
async def test_request_id_middleware(
    custom_request_id: str | None, expect_valid_uuid: bool
) -> None:
    app = FastAPI()
    app.add_middleware(RequestLogMiddleware)

    @app.get("/health")
    def health_check() -> dict[str, str]:
        return {"status": "ok"}

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {}
        if custom_request_id:
            headers["x-request-id"] = custom_request_id
        response = await client.get("/health", headers=headers)
        assert response.status_code == 200
        response_id = response.headers.get("x-request-id")
        assert response_id is not None
        if expect_valid_uuid:
            assert uuid.UUID(response_id)
        else:
            assert response_id == custom_request_id


@pytest.mark.anyio
async def test_router_full_crud_endpoints() -> None:
    app = FastAPI()
    service_inst = MockFullService()
    container.register_singleton(MockFullService, service_inst)

    class FullCrudRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/crud"
        pagination_class = PageNumberPagination

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = FullCrudRouter()
    app.include_router(r.router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post("/crud/", json={"name": "new_item"})
        assert res.status_code == 201
        assert res.json()["data"]["name"] == "new_item"

        target_uuid = "12345678-1234-5678-1234-567812345678"
        res = await client.get(f"/crud/{target_uuid}")
        assert res.status_code == 200
        assert res.json()["data"]["name"] == "retrieved"

        res = await client.get("/crud/?page=2&size=10")
        assert res.status_code == 200
        assert res.json()["data"][0]["name"] == "n1"
        assert res.json()["meta"]["page"] == 2

        res = await client.post("/crud/search", json={"filters": [], "size": 10})
        assert res.status_code == 200
        assert res.json()["data"][0]["name"] == "search_res"

        res_put = await client.put(f"/crud/{target_uuid}", json={"name": "put_replaced"})
        assert res_put.status_code == 200
        assert res_put.json()["data"]["name"] == "put_replaced"
        assert service_inst.update_calls[-1][2] is False

        res = await client.patch(f"/crud/{target_uuid}", json={"name": "patched_item"})
        assert res.status_code == 200
        assert res.json()["data"]["name"] == "patched_item"
        assert service_inst.update_calls[-1][2] is True

        res = await client.delete(f"/crud/{target_uuid}")
        assert res.status_code == 200
        assert res.json()["message"] == "Deleted successfully"
        assert len(service_inst.deleted_ids) == 1
        assert service_inst.deleted_ids[0] == (uuid.UUID(target_uuid), False)

        res_force = await client.delete(f"/crud/{target_uuid}?force=true")
        assert res_force.status_code == 200
        assert len(service_inst.deleted_ids) == 2
        assert service_inst.deleted_ids[1] == (uuid.UUID(target_uuid), True)


@pytest.mark.anyio
async def test_router_default_has_scopes_permission_enforcement() -> None:
    app = FastAPI()
    register_exception_handlers(app)
    service_inst = MockFullService()
    container.register_singleton(MockFullService, service_inst)

    class ProtectedRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/protected"

    app.include_router(ProtectedRouter().router)

    app.dependency_overrides[get_current_user_stub] = lambda: None
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as guest_client:
        guest_res = await guest_client.get("/protected/")
        assert guest_res.status_code == 401
    app.dependency_overrides.clear()

    uid = uuid.uuid4()
    async with ZTestClient(app, user_id=uid, scopes=["wrong:scope"], use_db=False) as denied_client:
        denied_res = await denied_client.get("/protected/")
        assert denied_res.status_code == 403

    async with ZTestClient(
        app,
        user_id=uid,
        scopes=["dummy:listview", "dummy:create"],
        use_db=False,
    ) as allowed_client:
        list_res = await allowed_client.get("/protected/")
        assert list_res.status_code == 200
        create_res = await allowed_client.post("/protected/", json={"name": "authorized"})
        assert create_res.status_code == 201


def test_router_custom_pk_name_and_exclude_routes() -> None:
    class CustomPkModel(Base):
        __tablename__ = f"custom_pk_items_{uuid.uuid4().hex[:6]}"
        user_code: Mapped[str] = mapped_column(String(50), primary_key=True)

    class DummyService:
        pass

    class CustomPkRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = CustomPkModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = DummyLookup
        service = DummyService
        prefix = "/accounts"
        exclude: ClassVar[set[RouteKey]] = {RouteKey.LOOKUP, RouteKey.SEARCH}

    router_inst = CustomPkRouter()
    paths = [r.path for r in router_inst.router.routes]
    assert "/accounts/{user_code}" in paths
    assert "/accounts/lookup" not in paths
    assert "/accounts/search" not in paths


@pytest.mark.anyio
async def test_router_lookup_endpoint_execution() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    service_inst = MockFullService()
    container.register_singleton(MockFullService, service_inst)

    class LookupRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = DummyLookup
        allowed_lookup_fields: ClassVar[set[str]] = {"id", "name"}
        max_lookup_size = 50
        service = MockFullService
        prefix = "/lookup-test"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = LookupRouter()
    app.include_router(r.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        valid_res = await client.post(
            "/lookup-test/lookup",
            json={"filters": [{"field": "name", "op": "eq", "value": "test"}], "size": 20},
        )
        assert valid_res.status_code == 200
        body = valid_res.json()
        assert body["success"] is True
        assert isinstance(body["data"], list)

        invalid_res = await client.post(
            "/lookup-test/lookup",
            json={"filters": [{"field": "unauthorized_field", "op": "eq", "value": "test"}]},
        )
        assert invalid_res.status_code == 400
        invalid_body = invalid_res.json()
        assert invalid_body["success"] is False
        assert "not permitted in lookup" in invalid_body["message"]


@pytest.mark.anyio
async def test_router_exception_translation_handler() -> None:
    app = FastAPI()
    app.add_exception_handler(AppException, app_exception_handler)

    @app.get("/error")
    async def raise_error() -> None:
        raise EntityNotFound(message="Missing item", payload={"key": "val"})

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/error")
        assert res.status_code == 404
        body = res.json()
        assert body["success"] is False
        assert body["message"] == "Missing item"
        assert body["meta"]["error_type"] == "EntityNotFound"


@pytest.mark.anyio
async def test_zchema_recursive_nested_pruning(monkeypatch: pytest.MonkeyPatch) -> None:
    nested = NestedProfile(phone="12345", city="London")
    model = DummyOutWithNested(id="1", name="A", profile=nested)
    monkeypatch.setattr(
        ZContext, "restricted_fields", property(lambda self: frozenset({"dummy.profile.phone"}))
    )
    serialized = model.model_dump(mode="json")
    assert "phone" not in serialized["profile"]
    assert serialized["profile"]["city"] == "London"


@pytest.mark.anyio
async def test_zchema_recursive_list_pruning_and_mass_assignment_protection() -> None:
    class OrderItemOut(Zchema):
        __model__ = "order_item"
        sku: str
        cost: float

    class OrderOut(Zchema):
        __model__ = "order"
        id: str
        items: list[OrderItemOut]

    class UserCreateZchema(Zchema):
        __model__ = "user_acc"
        username: str
        role: str = "user"

    class StrictUserCreateZchema(Zchema):
        __model__ = "user_acc"
        username: str
        secret_code: str

    with ctx.scope(restricted_fields={"order.items.cost"}):
        order = OrderOut(
            id="ord-1",
            items=[OrderItemOut(sku="SKU-1", cost=19.99), OrderItemOut(sku="SKU-2", cost=5.0)],
        )
        dumped = order.model_dump(mode="json")
        assert "cost" not in dumped["items"][0]
        assert "cost" not in dumped["items"][1]
        assert dumped["items"][0]["sku"] == "SKU-1"

    with ctx.scope(
        action="create",
        restricted_fields={"user_acc.role", "user_acc.secret_code"},
    ):
        created = UserCreateZchema.model_validate({"username": "alice", "role": "admin"})
        assert created.username == "alice"
        assert created.role == "user"

        with pytest.raises(PydanticValidationError):
            StrictUserCreateZchema.model_validate({"username": "alice", "secret_code": "123"})


@pytest.mark.anyio
async def test_zchema_wildcard_pruning(monkeypatch: pytest.MonkeyPatch) -> None:
    nested = NestedProfile(phone="12345", city="London")
    model = DummyOutWithNested(id="1", name="A", profile=nested)
    monkeypatch.setattr(
        ZContext, "restricted_fields", property(lambda self: frozenset({"dummy.*"}))
    )
    serialized = model.model_dump(mode="json")
    assert serialized == {}


@pytest.mark.anyio
async def test_router_schema_introspection_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ZContext, "restricted_fields", property(lambda self: frozenset({"dummy.password"}))
    )
    app = FastAPI()
    register_exception_handlers(app)

    class ExposureRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/exposure"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = ExposureRouter()
    app.include_router(r.router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_create = await client.get("/exposure/_schema?action=create")
        assert res_create.status_code == 200
        create_json = res_create.json()
        assert create_json["success"] is True
        assert "name" in create_json["data"]["properties"]
        assert create_json["meta"]["action"] == "create"

        res_view = await client.get("/exposure/_schema?action=view")
        assert res_view.status_code == 200
        view_json = res_view.json()
        assert view_json["success"] is True
        assert "name" in view_json["data"]["properties"]
        assert "password" not in view_json["data"]["properties"]

        res_all = await client.get("/exposure/_schema")
        assert res_all.status_code == 200
        all_json = res_all.json()
        assert all_json["success"] is True
        assert "create" in all_json["data"]
        assert "view" in all_json["data"]
        assert "update" in all_json["data"]
        assert "password" not in all_json["data"]["view"]["properties"]

        res_invalid = await client.get("/exposure/_schema?action=non_existing_action")
        assert res_invalid.status_code == 400
        invalid_json = res_invalid.json()
        assert invalid_json["success"] is False
        assert "Invalid schema action" in invalid_json["message"]


@pytest.mark.anyio
async def test_router_schema_endpoint_exclusion() -> None:
    class ExcludedSchemaRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/excluded-schema"
        exclude: ClassVar[set[RouteKey]] = {RouteKey.SCHEMA}

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = ExcludedSchemaRouter()
    paths = [route.path for route in r.router.routes]
    assert "/excluded-schema/_schema" not in paths


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_id",
    [
        "short",
        "a" * 70,
        "inject<script>",
        "bad_char$",
    ],
)
async def test_request_id_validation_pattern(bad_id: str) -> None:
    app = FastAPI()
    app.add_middleware(RequestLogMiddleware)

    @app.get("/")
    def root() -> dict[str, Any]:
        return {}

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/", headers={"x-request-id": bad_id})
        res_id = res.headers.get("x-request-id")
        assert res_id != bad_id
        assert uuid.UUID(res_id)


@pytest.mark.anyio
async def test_middlewares_passthrough_non_http_and_cleanup_on_exception() -> None:
    downstream_calls: list[str] = []

    async def dummy_asgi_app(scope: Any, receive: Any, send: Any) -> None:
        downstream_calls.append(scope["type"])
        if scope.get("trigger_error"):
            ctx.user_id = uuid.uuid4()
            raise RuntimeError("unhandled inner error")

    req_mw = RequestLogMiddleware(ScopedDependencyMiddleware(dummy_asgi_app))

    await req_mw({"type": "websocket", "path": "/ws"}, AsyncMock(), AsyncMock())
    assert downstream_calls == ["websocket"]
    assert _current_scope_id.get() is None
    assert ctx.user_id is None

    with (
        patch("zcore.web.middleware.log.exception") as mock_log_exc,
        pytest.raises(RuntimeError, match="unhandled inner error"),
    ):
        await req_mw(
            {"type": "http", "method": "GET", "path": "/boom", "headers": [], "trigger_error": True},
            AsyncMock(),
            AsyncMock(),
        )

    mock_log_exc.assert_called_once()
    assert _current_scope_id.get() is None
    assert ctx.user_id is None


@pytest.mark.anyio
async def test_zcore_api_route_preserves_custom_non_json_response_and_vary() -> None:
    app = FastAPI()
    router = APIRouter(route_class=ZCoreAPIRoute)

    @router.get("/plain", response_class=PlainTextResponse)
    async def plain_endpoint() -> str:
        ctx.restricted_fields = {"dummy.password"}
        return "hello plain"

    app.include_router(router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/plain")
        assert res.status_code == 200
        assert res.text == "hello plain"
        assert "text/plain" in res.headers.get("content-type", "")
        assert "authorization" not in res.headers.get("vary", "").lower()


@pytest.mark.anyio
async def test_scoped_dependency_middleware_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.add_middleware(ScopedDependencyMiddleware)
    mock_session = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def mock_sess_manager() -> Any:
        yield mock_session

    monkeypatch.setattr(db_manager, "session", mock_sess_manager)

    @app.get("/scoped")
    async def check_scope() -> dict[str, Any]:
        scope_id = _current_scope_id.get()
        registered_session = container.resolve(AsyncSession)
        return {"scope_id": scope_id, "session_is_mock": registered_session is mock_session}

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/scoped")
        assert res.status_code == 200
        data = res.json()
        assert data["scope_id"] is not None
        assert data["session_is_mock"] is True

    assert _current_scope_id.get() is None
    with pytest.raises((TypeError, Exception)):
        container.resolve(AsyncSession)


@pytest.mark.anyio
async def test_zcore_request_body_caching() -> None:
    scope = {"type": "http", "method": "POST", "path": "/"}

    async def mock_receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"test_payload", "more_body": False}

    req = ZCoreRequest(scope, mock_receive)
    body1 = await req.body()
    body2 = await req.body()
    assert body1 == b"test_payload"
    assert body2 == b"test_payload"


def test_route_sorting_shadowing() -> None:
    class DummyService:
        pass

    class SortRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/test"
        exclude: ClassVar[set[RouteKey]] = {
            RouteKey.POST,
            RouteKey.GET_ALL,
            RouteKey.UPDATE,
            RouteKey.PATCH,
            RouteKey.DELETE,
        }

    router_inst = SortRouter()
    paths = [r.path for r in router_inst.router.routes]
    assert "/test/search" in paths
    assert "/test/_schema" in paths
    assert "/test/{id:uuid}" in paths
    idx_search = paths.index("/test/search")
    idx_schema = paths.index("/test/_schema")
    idx_uuid = paths.index("/test/{id:uuid}")
    assert idx_search < idx_uuid
    assert idx_schema < idx_uuid


@pytest.mark.anyio
async def test_stream_manager_pubsub_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_mock = AsyncMock()
    pubsub_mock = AsyncMock()
    redis_mock.pubsub = MagicMock(return_value=pubsub_mock)

    async def mock_listen() -> Any:
        while True:
            await asyncio.sleep(3600)
            yield {"type": "pmessage", "channel": "stream:user:123", "data": "{}"}

    pubsub_mock.listen = mock_listen
    init_stream_redis(redis_mock)
    sm = StreamManager()
    u_id = uuid.uuid4()
    queue = await sm.subscribe(u_id)
    assert u_id in sm.users_queues
    assert sm._pubsub_task is not None
    await sm.publish(u_id, {"msg": "hello"})
    redis_mock.publish.assert_called_once()
    await sm._local_publish(u_id, {"msg": "local"})
    msg = queue.get_nowait()
    assert msg == {"msg": "local"}
    for i in range(105):
        with suppress(asyncio.QueueFull):
            queue.put_nowait({"msg": f"flood_{i}"})
    await sm._local_publish(u_id, {"msg": "overflow"})
    assert u_id in sm.users_queues
    assert queue.qsize() == 100
    assert queue.get_nowait() == {"msg": "flood_1"}
    await sm.unsubscribe(u_id, queue)
    assert sm._pubsub_task is None
    init_stream_redis(None)


def test_base_router_pk_type_auto_detection_int_and_uuid() -> None:
    class IntModel(Base):
        __tablename__ = f"int_model_{uuid.uuid4().hex[:6]}"
        id = Column(Integer, primary_key=True)

    class UuidModel(Base):
        __tablename__ = f"uuid_model_{uuid.uuid4().hex[:6]}"
        id = Column(Uuid, primary_key=True)

    class DummyService:
        pass

    class IntRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = IntModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/int-items"

    class UuidRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = UuidModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/uuid-items"

    int_r = IntRouter()
    int_paths = [r.path for r in int_r.router.routes]
    assert "/int-items/{id:int}" in int_paths

    uuid_r = UuidRouter()
    uuid_paths = [r.path for r in uuid_r.router.routes]
    assert "/uuid-items/{id:uuid}" in uuid_paths


def test_base_router_explicit_pk_type_override() -> None:
    class DummyService:
        pass

    class CustomPkRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        pk_type = int
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/custom-pk"

    r = CustomPkRouter()
    paths = [route.path for route in r.router.routes]
    assert "/custom-pk/{id:int}" in paths


def test_base_router_weighted_route_specificity_sorting() -> None:
    class DummyService:
        pass

    class SpecificityRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = DummyLookup
        service = DummyService
        prefix = "/api/items"

    router_inst = SpecificityRouter()
    paths = [r.path for r in router_inst.router.routes]
    assert "/api/items/search" in paths
    assert "/api/items/lookup" in paths
    assert "/api/items/_schema" in paths
    assert "/api/items/{id:uuid}" in paths

    idx_search = paths.index("/api/items/search")
    idx_lookup = paths.index("/api/items/lookup")
    idx_schema = paths.index("/api/items/_schema")
    idx_dynamic = paths.index("/api/items/{id:uuid}")
    assert idx_search < idx_dynamic
    assert idx_lookup < idx_dynamic
    assert idx_schema < idx_dynamic


def test_zchema_timezone_serialization_recursive(monkeypatch: pytest.MonkeyPatch) -> None:
    from zcore.utils.timezone import ZDateTime

    tokyo_tz = datetime.timezone(datetime.timedelta(hours=9), name="Asia/Tokyo")
    monkeypatch.setattr("zoneinfo.ZoneInfo", lambda name: tokyo_tz)
    get_app_timezone.cache_clear()
    monkeypatch.setattr(settings, "TIMEZONE", "Asia/Tokyo")
    monkeypatch.setattr(settings, "AUTO_CONVERT_TIMEZONE", True)

    class ItemDetail(Zchema):
        __model__ = "item"
        title: str
        timestamp: ZDateTime

    class OrderSummary(Zchema):
        __model__ = "order"
        order_id: str
        created_at: ZDateTime
        items: list[ItemDetail]

    dt = datetime.datetime(2026, 7, 2, 10, 0, 0)
    order = OrderSummary(
        order_id="ORD-100",
        created_at=dt,
        items=[ItemDetail(title="Widget", timestamp=dt)],
    )

    serialized = order.model_dump(mode="json")
    assert serialized["created_at"] == "2026-07-02T19:00:00+09:00"
    assert serialized["items"][0]["timestamp"] == "2026-07-02T19:00:00+09:00"
    get_app_timezone.cache_clear()


def test_zchema_input_validation_preserves_raw_types() -> None:
    class InputPayload(Zchema):
        __model__ = "input_test"
        name: str
        event_time: datetime.datetime

    dt = datetime.datetime(2026, 7, 2, 10, 0, 0)
    data = {"name": "test_input", "event_time": dt}

    validated = InputPayload.model_validate(data)
    assert isinstance(validated.event_time, datetime.datetime)
    assert validated.event_time == dt


@pytest.mark.anyio
async def test_request_log_middleware_captures_status_and_client_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.add_middleware(RequestLogMiddleware)

    @app.get("/status-test")
    def get_status() -> dict[str, str]:
        return {"status": "ok"}

    with patch("zcore.web.middleware.log.debug") as mock_log_debug:
        transport = ASGITransport(
            app=app, client=("192.168.1.50", 54321), raise_app_exceptions=False
        )
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/status-test")
            assert res.status_code == 200

        mock_log_debug.assert_called_once()
        log_kwargs = mock_log_debug.call_args[1]
        assert log_kwargs["status_code"] == 200
        assert log_kwargs["client_ip"] == "192.168.1.50"
        assert log_kwargs["path"] == "/status-test"
        assert log_kwargs["method"] == "GET"
        assert "duration_ms" in log_kwargs

    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings.LOGGING, "json_format", True)
    with patch("zcore.web.middleware.log.info") as mock_log_info:
        transport = ASGITransport(
            app=app, client=("192.168.1.50", 54321), raise_app_exceptions=False
        )
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/status-test")
            assert res.status_code == 200

        mock_log_info.assert_called_once()
        log_kwargs = mock_log_info.call_args[1]
        assert log_kwargs["status_code"] == 200
        assert log_kwargs["client_ip"] == "192.168.1.50"


@pytest.mark.anyio
async def test_router_lookup_projection_with_sqlalchemy_model() -> None:
    class RealLookupModel(Base):
        __tablename__ = f"lookup_model_{uuid.uuid4().hex[:6]}"
        id = Column(Uuid, primary_key=True, default=uuid.uuid4)
        name = Column(Integer)
        is_active = Column(Integer)
        secret_code = Column(Integer)

    class CustomLookupOut(BaseModel):
        id: uuid.UUID
        name: int
        is_active: int

    class DummyService:
        pass

    class DynamicLookupRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = RealLookupModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = CustomLookupOut
        allowed_lookup_fields: ClassVar[set[str]] = {"name"}
        service = DummyService
        prefix = "/dynamic-lookup"

    router_inst = DynamicLookupRouter()
    load_fields, loader_options = router_inst._resolve_lookup_projections()

    assert load_fields is not None
    loaded_column_names = {col.key for col in load_fields}
    assert "id" in loaded_column_names
    assert "name" in loaded_column_names
    assert "is_active" in loaded_column_names
    assert "secret_code" not in loaded_column_names
    assert loader_options is None


@pytest.mark.anyio
async def test_router_lookup_projection_relationship_eager_loading() -> None:
    from sqlalchemy import ForeignKey
    from sqlalchemy.orm import relationship

    table_suffix = uuid.uuid4().hex[:6]

    class ParentModel(Base):
        __tablename__ = f"parent_{table_suffix}"
        id = Column(Uuid, primary_key=True, default=uuid.uuid4)
        name = Column(Integer)

    class ChildModel(Base):
        __tablename__ = f"child_{table_suffix}"
        id = Column(Uuid, primary_key=True, default=uuid.uuid4)
        parent_id = Column(Uuid, ForeignKey(f"parent_{table_suffix}.id"))
        parent = relationship("ParentModel")

    class ChildLookupOut(BaseModel):
        id: uuid.UUID
        parent: Any

    class DummyService:
        pass

    class RelationalLookupRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = ChildModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = ChildLookupOut
        service = DummyService
        prefix = "/rel-lookup"

    router_inst = RelationalLookupRouter()
    load_fields, loader_options = router_inst._resolve_lookup_projections()

    assert load_fields is not None
    assert loader_options is not None
    assert len(loader_options) == 1


def test_zchema_private_fields_pruned_for_guest() -> None:
    ctx.user_id = None
    data = {"id": "1", "name": "ItemA", "cost_price": 45.0, "internal_notes": "Confidential"}
    instance = PrivateFieldModel.model_validate(data)
    serialized = instance.model_dump(mode="json")
    assert "cost_price" not in serialized
    assert "internal_notes" not in serialized
    assert serialized["name"] == "ItemA"


def test_zchema_private_fields_visible_for_authenticated_user() -> None:
    ctx.user_id = uuid.uuid4()
    try:
        data = {"id": "1", "name": "ItemA", "cost_price": 45.0, "internal_notes": "Confidential"}
        instance = PrivateFieldModel.model_validate(data)
        serialized = instance.model_dump(mode="json")
        assert serialized["cost_price"] == 45.0
        assert serialized["internal_notes"] == "Confidential"
        assert serialized["name"] == "ItemA"
    finally:
        ctx.user_id = None


def test_zchema_private_fields_json_schema_pruned_for_guest() -> None:
    ctx.user_id = None
    schema = PrivateFieldModel.model_json_schema()
    properties = schema.get("properties", {})
    assert "cost_price" not in properties
    assert "internal_notes" not in properties
    assert "name" in properties


def test_zchema_private_fields_input_filtering_for_guest() -> None:
    ctx.user_id = None
    input_data = {"id": "1", "name": "ItemA", "cost_price": 45.0, "internal_notes": "Confidential"}
    filtered = PrivateFieldModel.filter_restricted_inputs(dict(input_data))
    assert "cost_price" not in filtered
    assert "internal_notes" not in filtered
    assert filtered["name"] == "ItemA"


@pytest.mark.anyio
async def test_router_search_with_cursor_pagination_and_sort() -> None:
    app = FastAPI()

    service_inst = MockCursorSearchService()
    container.register_singleton(MockCursorSearchService, service_inst)

    class CursorSearchRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = SearchCursorItem
        service = MockCursorSearchService
        prefix = "/cursor-search"
        pagination_class = CursorPagination

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = CursorSearchRouter()
    app.include_router(r.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        req_payload = {
            "filters": [],
            "sort": [{"field": "code", "order": "desc"}],
            "size": 2,
        }
        res = await client.post("/cursor-search/search", json=req_payload)
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert len(body["data"]) == 2
        assert body["meta"]["has_more"] is True
        assert body["meta"]["next_cursor"] is not None

        next_cursor = body["meta"]["next_cursor"]
        req_page2 = {
            "filters": [],
            "sort": [{"field": "code", "order": "desc"}],
            "cursor": next_cursor,
            "size": 2,
        }
        res_page2 = await client.post("/cursor-search/search", json=req_page2)
        assert res_page2.status_code == 200
        body2 = res_page2.json()
        assert body2["success"] is True
        assert len(body2["data"]) == 2


@pytest.mark.anyio
async def test_subclassed_router_custom_route_in_init_avoids_shadowing() -> None:
    class DummyService:
        pass

    class SubclassedInitRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/items-init"

        def __init__(self) -> None:
            super().__init__()
            self.router.add_api_route("/summary", self.summary_endpoint, methods=["GET"])

        async def summary_endpoint(self) -> dict[str, bool]:
            return {"ok": True}

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = SubclassedInitRouter()
    paths = [route.path for route in r.router.routes]
    idx_summary = paths.index("/items-init/summary")
    idx_uuid = paths.index("/items-init/{id:uuid}")
    assert idx_summary < idx_uuid

    app = FastAPI()
    app.include_router(r.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/items-init/summary")
        assert res.status_code == 200
        assert res.json() == {"ok": True}


@pytest.mark.anyio
async def test_subclassed_router_hook_register_custom_routes() -> None:
    class DummyService:
        pass

    class SubclassedHookRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = DummyService
        prefix = "/items-hook"

        def register_custom_routes(self) -> None:
            self.router.add_api_route("/reports", self.reports_endpoint, methods=["GET"])

        async def reports_endpoint(self) -> dict[str, str]:
            return {"report": "generated"}

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = SubclassedHookRouter()
    paths = [route.path for route in r.router.routes]
    idx_reports = paths.index("/items-hook/reports")
    idx_uuid = paths.index("/items-hook/{id:uuid}")
    assert idx_reports < idx_uuid

    app = FastAPI()
    app.include_router(r.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/items-hook/reports")
        assert res.status_code == 200
        assert res.json() == {"report": "generated"}


@pytest.mark.anyio
async def test_search_endpoint_rejects_conflicting_pagination_params() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    service_inst = MockFullService()
    container.register_singleton(MockFullService, service_inst)

    class ConflictRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/conflict-test"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    r = ConflictRouter()
    app.include_router(r.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/conflict-test/search",
            json={"page": 3, "cursor": "eyJ2YWx1ZSI6IC...", "size": 10},
        )
        assert res.status_code == 422
        body = res.json()
        assert body["success"] is False
        assert "Cannot combine 'cursor' with 'page' > 1" in body["message"]


@pytest.mark.anyio
async def test_router_composite_and_partial_pk_crud_endpoints(
    test_engine: Any, db_session: AsyncSession
) -> None:
    table_name = f"comp_orders_{uuid.uuid4().hex[:6]}"

    class CompositeOrderModel(Base):
        __tablename__ = table_name
        tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
        id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
        title: Mapped[str] = mapped_column(String(100))

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    class CompOrderCreate(Zchema):
        __model__ = "comp_order"
        tenant_id: uuid.UUID
        id: uuid.UUID
        title: str

    class CompOrderUpdate(Zchema):
        __model__ = "comp_order"
        title: str | None = None

    class CompOrderOut(Zchema):
        __model__ = "comp_order"
        tenant_id: uuid.UUID
        id: uuid.UUID
        title: str
        model_config = ConfigDict(from_attributes=True)

    class CompOrderRepo(BaseRepository[CompositeOrderModel]):
        def __init__(self, db: AsyncSession) -> None:
            super().__init__(CompositeOrderModel, db)

    class CompOrderService(BaseService[CompositeOrderModel]):
        def __init__(self, repository: CompOrderRepo) -> None:
            super().__init__(CompositeOrderModel, repository)

    class CompOrderRouter(BaseRouter[CompOrderCreate, CompOrderUpdate]):
        model = CompositeOrderModel
        create_schema = CompOrderCreate
        update_schema = CompOrderUpdate
        schema_out = CompOrderOut
        service = CompOrderService
        partition_keys: ClassVar[set[str]] = {"tenant_id"}
        prefix = "/comp-orders"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(CompOrderRouter().router)
    app.add_middleware(ScopedDependencyMiddleware)
    app.add_middleware(RequestLogMiddleware)

    t1 = uuid.uuid4()
    t2 = uuid.uuid4()
    oid = uuid.uuid4()

    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/comp-orders/",
                json={"tenant_id": str(t1), "id": str(oid), "title": "Order-1"},
            )
            assert r_create.status_code == 201

            r_partial = await client.get(f"/comp-orders/{oid}")
            assert r_partial.status_code == 200
            assert r_partial.json()["data"]["title"] == "Order-1"

            r_query = await client.get(f"/comp-orders/{oid}?tenant_id={t1}")
            assert r_query.status_code == 200
            assert r_query.json()["data"]["tenant_id"] == str(t1)

            r_full = await client.get(f"/comp-orders/{t1}/{oid}")
            assert r_full.status_code == 200

            await client.post(
                "/comp-orders/",
                json={"tenant_id": str(t2), "id": str(oid), "title": "Order-2"},
            )
            r_ambiguous = await client.get(f"/comp-orders/{oid}")
            assert r_ambiguous.status_code == 409

            r_patch = await client.patch(
                f"/comp-orders/{t2}/{oid}",
                json={"title": "Order-2-Patched"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["data"]["title"] == "Order-2-Patched"

            r_del = await client.delete(f"/comp-orders/{t1}/{oid}")
            assert r_del.status_code == 200

            r_missing = await client.get(f"/comp-orders/{t1}/{oid}")
            assert r_missing.status_code == 404
    finally:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.anyio
async def test_router_schema_endpoint_expose_restricted_meta_and_resource_scoping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ZContext,
        "restricted_fields",
        property(lambda self: frozenset({"dummy.password", "other_resource.secret"})),
    )

    class MetaExposedRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/meta-exposed"
        expose_restricted_meta = True

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    class MetaHiddenRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        service = MockFullService
        prefix = "/meta-hidden"
        expose_restricted_meta = False

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    app = FastAPI()
    app.include_router(MetaExposedRouter().router)
    app.include_router(MetaHiddenRouter().router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/meta-exposed/_schema?action=view")
        assert r1.status_code == 200
        assert r1.json()["meta"]["restricted_fields"] == ["dummy.password"]

        r2 = await client.get("/meta-hidden/_schema?action=view")
        assert r2.status_code == 200
        assert "restricted_fields" not in r2.json()["meta"]


@pytest.mark.anyio
async def test_router_lookup_use_projection_disabled_and_counts() -> None:
    captured_calls: list[dict[str, Any]] = []

    class SpySearchService:
        async def search(
            self,
            search_in: Any,
            pagination: Any = None,
            fields: Any = None,
            options: Any = None,
        ) -> Any:
            captured_calls.append(
                {
                    "include_count": getattr(pagination, "include_count", None),
                    "fields": fields,
                    "options": options,
                }
            )
            return []

    app = FastAPI()
    container.register_singleton(SpySearchService, SpySearchService())

    class CustomFlagsRouter(BaseRouter[DummyCreate, DummyUpdate]):
        model = DummyModel
        create_schema = DummyCreate
        update_schema = DummyUpdate
        schema_out = DummyOut
        lookup_schema = DummyLookup
        lookup_use_projection = False
        search_include_count = False
        lookup_include_count = True
        service = SpySearchService
        prefix = "/flags"

        def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
            return []

    app.include_router(CustomFlagsRouter().router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_search = await client.post("/flags/search", json={})
        assert r_search.status_code == 200
        r_lookup = await client.post("/flags/lookup", json={})
        assert r_lookup.status_code == 200

    assert captured_calls[0]["include_count"] is False
    assert captured_calls[1]["include_count"] is True
    assert captured_calls[1]["fields"] is None
    assert captured_calls[1]["options"] is None


def test_zchema_case_insensitive_defs_ref_cycle_and_non_mutation() -> None:
    with ctx.scope(restricted_fields={"node.SECRET"}):
        schema = CyclicNodeSchema.model_json_schema()
        target_props = (
            schema["$defs"]["CyclicNodeSchema"]["properties"]
            if "$ref" in schema
            else schema["properties"]
        )
        assert "secret" not in target_props
        assert "name" in target_props
        if "$defs" in schema and "CyclicNodeSchema" in schema["$defs"]:
            assert "secret" not in schema["$defs"]["CyclicNodeSchema"]["properties"]
            assert "name" in schema["$defs"]["CyclicNodeSchema"]["properties"]

    fake_root_ref_schema = {
        "$ref": "#/$defs/CyclicNodeSchema",
        "$defs": {
            "CyclicNodeSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "secret": {"type": "string"},
                },
            }
        },
    }
    with ctx.scope(restricted_fields={"node.secret"}):
        pruned_root = CyclicNodeSchema.__get_pydantic_json_schema__(
            None, lambda _: fake_root_ref_schema
        )
        assert pruned_root["$ref"] == "#/$defs/CyclicNodeSchema"
        assert "secret" not in pruned_root["$defs"]["CyclicNodeSchema"]["properties"]
        assert "name" in pruned_root["$defs"]["CyclicNodeSchema"]["properties"]

    with ctx.scope(restricted_fields={"dummy.profile.phone"}):
        nested_schema = DummyOutWithNested.model_json_schema()
        profile_props = nested_schema["properties"]["profile"]["properties"]
        assert "phone" not in profile_props
        assert "city" in profile_props

    with ctx.scope(action="view", restricted_fields={"item.view"}):
        item_schema = ActionNamedFieldSchema.model_json_schema()
        assert "view" not in item_schema["properties"]
        assert "name" in item_schema["properties"]

    original_nested = {"phone": "123", "city": "London"}
    payload = {"id": "1", "name": "A", "profile": original_nested}
    with ctx.scope(restricted_fields={"dummy.profile.phone"}):
        pruned = DummyOutWithNested.filter_restricted_inputs(dict(payload))
        assert "phone" not in pruned["profile"]
        assert original_nested == {"phone": "123", "city": "London"}
