import uuid as uuid_pkg
from collections.abc import AsyncGenerator, Generator
from datetime import datetime
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import relationship

from zcore.config import settings
from zcore.context.context import ctx
from zcore.db.search import FilterItem, SearchEngine, SearchRequest, SortItem
from zcore.db.setup import Base
from zcore.exceptions.base import ForbiddenError, ValidationError


class SearchUser(Base):
    __tablename__ = f"search_users_{uuid_pkg.uuid4().hex[:6]}"
    id = Column(Integer, primary_key=True)
    username = Column(String)
    password = Column(String)
    created_at = Column(DateTime)
    is_active = Column(Boolean)
    uid = Column(Uuid)


class SearchProfile(Base):
    __tablename__ = f"search_profiles_{uuid_pkg.uuid4().hex[:6]}"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey(f"{SearchUser.__tablename__}.id"))
    bio = Column(String)
    user = relationship("SearchUser")
    posts = relationship("SearchPost", back_populates="profile")


class SearchPost(Base):
    __tablename__ = f"search_posts_{uuid_pkg.uuid4().hex[:6]}"
    id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, ForeignKey(f"{SearchProfile.__tablename__}.id"))
    title = Column(String)
    profile = relationship("SearchProfile", back_populates="posts")


class SearchComment(Base):
    __tablename__ = f"search_comments_{uuid_pkg.uuid4().hex[:6]}"
    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey(f"{SearchPost.__tablename__}.id"))
    body = Column(String)
    post = relationship("SearchPost")


class CustomDepthEntity(Base):
    __tablename__ = f"custom_depth_{uuid_pkg.uuid4().hex[:6]}"
    __max_search_depth__ = 5
    id = Column(Integer, primary_key=True)
    username = Column(String)


class ActionNamedColModel(Base):
    __tablename__ = f"action_col_{uuid_pkg.uuid4().hex[:6]}"
    id = Column(Integer, primary_key=True)
    view = Column(String)
    name = Column(String)


@pytest.fixture(autouse=True)
def mock_restricted_fields() -> Generator[None, None, None]:
    ctx.restricted_fields = {"password", "SearchUser.password"}
    yield
    ctx.restricted_fields = None


@pytest_asyncio.fixture(autouse=True)
async def setup_search_tables(test_engine: Any) -> AsyncGenerator[None, None]:
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def seed_data(db_session: Any) -> None:
    user1 = SearchUser(
        id=1,
        username="admin%",
        password="foo",
        created_at=datetime(2026, 1, 1, 12, 0, 0),
        is_active=True,
        uid=uuid_pkg.UUID("11111111-1111-1111-1111-111111111111"),
    )
    user2 = SearchUser(
        id=2,
        username="user_special",
        password="bar",
        created_at=datetime(2026, 1, 2, 12, 0, 0),
        is_active=False,
        uid=uuid_pkg.UUID("22222222-2222-2222-2222-222222222222"),
    )
    user3 = SearchUser(
        id=3,
        username="guest",
        password="baz",
        created_at=datetime(2026, 1, 3, 12, 0, 0),
        is_active=True,
        uid=uuid_pkg.UUID("33333333-3333-3333-3333-333333333333"),
    )
    db_session.add_all([user1, user2, user3])

    profile1 = SearchProfile(id=1, user_id=1, bio="admin bio")
    profile2 = SearchProfile(id=2, user_id=2, bio=None)
    profile3 = SearchProfile(id=3, user_id=3, bio="guest bio")
    db_session.add_all([profile1, profile2, profile3])

    post1 = SearchPost(id=1, profile_id=1, title="Hello admin")
    post2 = SearchPost(id=2, profile_id=3, title="Hello guest")
    db_session.add_all([post1, post2])

    comment1 = SearchComment(id=1, post_id=1, body="nice comment")
    db_session.add_all([comment1])

    await db_session.flush()


@pytest.mark.parametrize(
    "op, val, expected_ids",
    [
        ("eq", "guest", [3]),
        ("ne", "guest", [1, 2]),
        ("gt", 1, [2, 3]),
        ("ge", 2, [2, 3]),
        ("lt", 2, [1]),
        ("le", 2, [1, 2]),
        ("ilike", "%", [1]),
        ("not_ilike", "%", [2, 3]),
        ("ilike", "special", [2]),
        ("not_ilike", "special", [1, 3]),
        ("like", "admin%", [1]),
        ("not_like", "admin%", [2, 3]),
        ("contains", "min", [1]),
        ("not_contains", "min", [2, 3]),
        ("startswith", "adm", [1]),
        ("not_startswith", "adm", [2, 3]),
        ("endswith", "special", [2]),
        ("not_endswith", "special", [1, 3]),
        ("in", [1, 3], [1, 3]),
        ("not_in", [1, 3], [2]),
        ("between", [1, 2], [1, 2]),
        ("not_between", [1, 2], [3]),
    ],
)
@pytest.mark.anyio
async def test_search_all_operators(
    db_session: Any,
    seed_data: None,
    op: str,
    val: Any,
    expected_ids: list[int],
) -> None:
    engine = SearchEngine(SearchUser)
    filter_item = FilterItem(
        field="id"
        if isinstance(val, int) or (isinstance(val, list) and isinstance(val[0], int))
        else "username",
        op=op,
        value=val,
    )
    request = SearchRequest(filters=[filter_item], size=10)
    query = engine.build_base_query(request)
    result = await db_session.execute(query)
    items = list(result.scalars().all())
    assert len(items) == len(expected_ids)
    assert {item.id for item in items} == set(expected_ids)


@pytest.mark.anyio
async def test_search_is_null_and_is_not_null(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchProfile)

    req_null = SearchRequest(filters=[FilterItem(field="bio", op="is_null", value=True)])
    res_null = await db_session.execute(engine.build_base_query(req_null))
    assert {p.id for p in res_null.scalars().all()} == {2}

    req_null_default = SearchRequest(filters=[FilterItem(field="bio", op="is_null", value=None)])
    res_null_default = await db_session.execute(engine.build_base_query(req_null_default))
    assert {p.id for p in res_null_default.scalars().all()} == {2}

    req_not_null = SearchRequest(filters=[FilterItem(field="bio", op="is_not_null", value=True)])
    res_not_null = await db_session.execute(engine.build_base_query(req_not_null))
    assert {p.id for p in res_not_null.scalars().all()} == {1, 3}

    req_not_null_false = SearchRequest(
        filters=[FilterItem(field="bio", op="is_not_null", value=False)]
    )
    res_not_null_false = await db_session.execute(engine.build_base_query(req_not_null_false))
    assert {p.id for p in res_not_null_false.scalars().all()} == {2}

    req_not_null_explicit = SearchRequest(
        filters=[FilterItem(field="bio", op="is_null", value=False)]
    )
    res_not_null_explicit = await db_session.execute(engine.build_base_query(req_not_null_explicit))
    assert {p.id for p in res_not_null_explicit.scalars().all()} == {1, 3}


@pytest.mark.anyio
async def test_search_empty_in_and_not_in_lists(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)

    req_empty_in = SearchRequest(filters=[FilterItem(field="id", op="in", value=[])])
    res_empty_in = await db_session.execute(engine.build_base_query(req_empty_in))
    assert list(res_empty_in.scalars().all()) == []

    req_empty_not_in = SearchRequest(filters=[FilterItem(field="id", op="not_in", value=[])])
    res_empty_not_in = await db_session.execute(engine.build_base_query(req_empty_not_in))
    assert {u.id for u in res_empty_not_in.scalars().all()} == {1, 2, 3}


@pytest.mark.anyio
async def test_search_logical_not_group_operator(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)

    req_not_items = SearchRequest(
        filters=[
            FilterItem(
                op="not",
                items=[
                    FilterItem(field="is_active", op="eq", value=True),
                ],
            )
        ]
    )
    res_not_items = await db_session.execute(engine.build_base_query(req_not_items))
    assert {u.id for u in res_not_items.scalars().all()} == {2}

    req_not_field = SearchRequest(filters=[FilterItem(op="not", field="username", value="guest")])
    res_not_field = await db_session.execute(engine.build_base_query(req_not_field))
    assert {u.id for u in res_not_field.scalars().all()} == {1, 2}


@pytest.mark.anyio
async def test_search_between_operator_datetime(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)

    req_dt = SearchRequest(
        filters=[
            FilterItem(
                field="created_at",
                op="between",
                value=["2026-01-01T00:00:00", "2026-01-02T23:59:59"],
            )
        ]
    )
    res_dt = await db_session.execute(engine.build_base_query(req_dt))
    assert {u.id for u in res_dt.scalars().all()} == {1, 2}

    req_not_dt = SearchRequest(
        filters=[
            FilterItem(
                field="created_at",
                op="not_between",
                value=["2026-01-01T00:00:00", "2026-01-02T23:59:59"],
            )
        ]
    )
    res_not_dt = await db_session.execute(engine.build_base_query(req_not_dt))
    assert {u.id for u in res_not_dt.scalars().all()} == {3}


@pytest.mark.parametrize(
    "invalid_val",
    [
        "not_a_list",
        [1],
        [1, 2, 3],
        None,
    ],
)
def test_search_between_validation_error(invalid_val: Any) -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest(filters=[FilterItem(field="id", op="between", value=invalid_val)])
    with pytest.raises(ValidationError) as exc_info:
        engine.build_base_query(req)
    assert "requires a list of exactly 2 items" in str(exc_info.value)


def make_nested_filter(depth: int, field_name: str = "username") -> FilterItem:
    if depth <= 1:
        return FilterItem(field=field_name, op="eq", value="guest")
    return FilterItem(op="and", items=[make_nested_filter(depth - 1, field_name)])


@pytest.mark.parametrize(
    "depth, should_raise",
    [
        (1, False),
        (2, False),
        (3, False),
        (4, True),
    ],
)
def test_search_max_filter_depth_default(depth: int, should_raise: bool) -> None:
    engine = SearchEngine(SearchUser)
    nested_filter = make_nested_filter(depth)
    request = SearchRequest(filters=[nested_filter], size=10)
    if should_raise:
        with pytest.raises(ValidationError) as exc_info:
            engine.build_base_query(request)
        assert "Search query filter structure is too complex" in str(exc_info.value)
    else:
        query = engine.build_base_query(request)
        assert query is not None


@pytest.mark.parametrize(
    "depth, should_raise",
    [
        (3, False),
        (4, False),
        (5, False),
        (6, True),
    ],
)
def test_search_custom_model_max_depth(depth: int, should_raise: bool) -> None:
    engine = SearchEngine(CustomDepthEntity)
    nested_filter = make_nested_filter(depth, field_name="username")
    request = SearchRequest(filters=[nested_filter], size=10)
    if should_raise:
        with pytest.raises(ValidationError) as exc_info:
            engine.build_base_query(request)
        assert "Search query filter structure is too complex" in str(exc_info.value)
    else:
        query = engine.build_base_query(request)
        assert query is not None


@pytest.mark.parametrize(
    "field_variant",
    [
        "password",
        "PASSWORD",
        "PaSsWoRd",
    ],
)
def test_search_restricted_field_bypass(field_variant: str) -> None:
    engine = SearchEngine(SearchUser)
    filter_req = SearchRequest(filters=[FilterItem(field=field_variant, op="eq", value="secret")])
    with pytest.raises(ForbiddenError) as exc_info:
        engine.build_base_query(filter_req)
    assert "restricted" in str(exc_info.value).lower()
    sort_req = SearchRequest(sort=[SortItem(field=field_variant, order="asc")])
    with pytest.raises(ForbiddenError) as exc_info:
        engine.build_base_query(sort_req)
    assert "restricted" in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "paths, expected_error, error_message",
    [
        (["post"], None, ""),
        (["post.profile"], None, ""),
        (["post.profile.user"], None, ""),
        (["post.profile.non_existent"], ValidationError, "Invalid include relation path"),
        (["post.profile.user.extra"], ValidationError, "exceeds the maximum limit of 3"),
    ],
)
def test_search_include_depth_and_relation(
    paths: list[str],
    expected_error: type[Exception] | None,
    error_message: str,
) -> None:
    engine = SearchEngine(SearchComment)
    request = SearchRequest(include=paths, size=10)
    if expected_error:
        with pytest.raises(expected_error) as exc_info:
            engine.build_base_query(request)
        assert error_message in str(exc_info.value)
    else:
        query = engine.build_base_query(request)
        assert query is not None


@pytest.mark.anyio
async def test_search_wildcard_escaping(db_session: Any, seed_data: None) -> None:
    user4 = SearchUser(
        id=4,
        username="user1special",
        password="qux",
        created_at=datetime(2026, 1, 4, 12, 0, 0),
        is_active=True,
        uid=uuid_pkg.UUID("44444444-4444-4444-4444-444444444444"),
    )
    db_session.add(user4)
    await db_session.flush()

    engine = SearchEngine(SearchUser)

    req_percent = SearchRequest(filters=[FilterItem(field="username", op="ilike", value="admin%")])
    res_percent = await db_session.execute(engine.build_base_query(req_percent))
    assert {u.id for u in res_percent.scalars().all()} == {1}

    req_underscore = SearchRequest(
        filters=[FilterItem(field="username", op="ilike", value="user_special")]
    )
    res_underscore = await db_session.execute(engine.build_base_query(req_underscore))
    results = list(res_underscore.scalars().all())
    assert {u.id for u in results} == {2}


@pytest.mark.anyio
async def test_search_type_coercion_date_time(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest(
        filters=[FilterItem(field="created_at", op="eq", value="2026-01-02T12:00:00")]
    )
    res = await db_session.execute(engine.build_base_query(req))
    assert {u.id for u in res.scalars().all()} == {2}


@pytest.mark.anyio
async def test_search_type_coercion_uuid(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest(
        filters=[FilterItem(field="uid", op="eq", value="33333333-3333-3333-3333-333333333333")]
    )
    res = await db_session.execute(engine.build_base_query(req))
    assert {u.id for u in res.scalars().all()} == {3}


@pytest.mark.anyio
async def test_search_type_coercion_bool(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req_true = SearchRequest(filters=[FilterItem(field="is_active", op="eq", value="true")])
    res_true = await db_session.execute(engine.build_base_query(req_true))
    assert {u.id for u in res_true.scalars().all()} == {1, 3}


@pytest.mark.anyio
async def test_search_relation_one_to_one(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchProfile)
    req = SearchRequest(filters=[FilterItem(field="user.username", op="eq", value="guest")])
    res = await db_session.execute(engine.build_base_query(req))
    assert {p.id for p in res.scalars().all()} == {3}


@pytest.mark.anyio
async def test_search_relation_one_to_many_any(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchProfile)
    req = SearchRequest(filters=[FilterItem(field="posts.title", op="eq", value="Hello guest")])
    res = await db_session.execute(engine.build_base_query(req))
    assert {p.id for p in res.scalars().all()} == {3}


@pytest.mark.anyio
async def test_search_custom_handler(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    engine.register_handler("username", lambda val: SearchUser.username == "guest")
    req = SearchRequest(filters=[FilterItem(field="username", op="eq", value="anything")])
    res = await db_session.execute(engine.build_base_query(req))
    assert {u.id for u in res.scalars().all()} == {3}


def test_search_nested_restricted_field() -> None:
    ctx.restricted_fields = {"post.profile.user.password"}
    engine = SearchEngine(SearchComment)
    req = SearchRequest(
        filters=[FilterItem(field="post.profile.user.password", op="eq", value="foo")]
    )
    with pytest.raises(ForbiddenError) as exc_info:
        engine.build_base_query(req)
    assert "restricted" in str(exc_info.value).lower()


def test_search_restricted_mid_path_relationship_blocks_filter_and_include() -> None:
    engine = SearchEngine(SearchComment)

    with ctx.scope(restricted_fields={"post.profile"}):
        with pytest.raises(ForbiddenError):
            engine.build_base_query(
                SearchRequest(filters=[FilterItem(field="post.profile.bio", op="eq", value="x")])
            )
        with pytest.raises(ForbiddenError):
            engine.build_base_query(SearchRequest(include=["post.profile.user"]))

    with ctx.scope(restricted_fields={"SearchPost.profile"}):
        with pytest.raises(ForbiddenError):
            engine.build_base_query(
                SearchRequest(filters=[FilterItem(field="post.profile.bio", op="eq", value="x")])
            )
        with pytest.raises(ForbiddenError):
            engine.build_base_query(SearchRequest(include=["post.profile"]))


def test_search_restricted_relationship_path() -> None:
    ctx.restricted_fields = {"SearchComment.post", "post"}
    engine = SearchEngine(SearchComment)
    req = SearchRequest(filters=[FilterItem(field="post.title", op="eq", value="anything")])
    with pytest.raises(ForbiddenError) as exc_info:
        engine.build_base_query(req)
    assert "restricted" in str(exc_info.value).lower()


def test_search_invalid_sort_fields() -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest(sort=[SortItem(field="non_existent_field", order="asc")])
    with pytest.raises(ValidationError) as exc_info:
        engine.build_base_query(req)
    assert "invalid sort field" in str(exc_info.value).lower()


@pytest.mark.anyio
async def test_search_pagination_build_query(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest(size=2, page=2)
    query = engine.build_query(req)
    res = await db_session.execute(query)
    items = list(res.scalars().all())
    assert len(items) == 1


@pytest.mark.anyio
async def test_search_build_query_enforces_max_and_default_page_sizes(
    db_session: Any, seed_data: None
) -> None:
    engine = SearchEngine(SearchUser)
    with (
        patch.object(settings, "PAGINATION_MAX_SIZE", 2),
        patch.object(settings, "PAGINATION_DEFAULT_SIZE", 1),
    ):
        max_capped_res = await db_session.execute(
            engine.build_query(SearchRequest(size=9999, page=1))
        )
        assert len(list(max_capped_res.scalars().all())) == 2

        default_res = await db_session.execute(
            engine.build_query(SearchRequest(size=None, page=1))
        )
        assert len(list(default_res.scalars().all())) == 1


@pytest.mark.anyio
async def test_search_empty_request(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req = SearchRequest()
    query = engine.build_base_query(req)
    res = await db_session.execute(query)
    items = list(res.scalars().all())
    assert len(items) == 3


@pytest.mark.anyio
async def test_search_complex_combined_logical_filters(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    filter_item = FilterItem(
        op="or",
        items=[
            FilterItem(field="id", op="eq", value=1),
            FilterItem(
                op="and",
                items=[
                    FilterItem(field="id", op="eq", value=3),
                    FilterItem(field="username", op="eq", value="guest"),
                ],
            ),
        ],
    )
    req = SearchRequest(filters=[filter_item])
    res = await db_session.execute(engine.build_base_query(req))
    assert {u.id for u in res.scalars().all()} == {1, 3}


@pytest.mark.anyio
async def test_search_type_coercion_set_and_iterables(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)
    req_set = SearchRequest(filters=[FilterItem(field="id", op="in", value={1, 2})])
    res_set = await db_session.execute(engine.build_base_query(req_set))
    assert {u.id for u in res_set.scalars().all()} == {1, 2}

    req_set_str = SearchRequest(filters=[FilterItem(field="id", op="in", value={"1", "3"})])
    res_set_str = await db_session.execute(engine.build_base_query(req_set_str))
    assert {u.id for u in res_set_str.scalars().all()} == {1, 3}


@pytest.mark.anyio
async def test_search_text_operators_on_non_string_columns_cast(
    db_session: Any, seed_data: None
) -> None:
    engine = SearchEngine(SearchUser)

    req_ilike = SearchRequest(filters=[FilterItem(field="id", op="ilike", value="1")])
    res_ilike = await db_session.execute(engine.build_base_query(req_ilike))
    assert {u.id for u in res_ilike.scalars().all()} == {1}

    req_startswith = SearchRequest(
        filters=[FilterItem(field="uid", op="startswith", value="22222222")]
    )
    res_startswith = await db_session.execute(engine.build_base_query(req_startswith))
    assert {u.id for u in res_startswith.scalars().all()} == {2}

    req_endswith = SearchRequest(
        filters=[FilterItem(field="uid", op="endswith", value="333333333333")]
    )
    res_endswith = await db_session.execute(engine.build_base_query(req_endswith))
    assert {u.id for u in res_endswith.scalars().all()} == {3}

    req_contains = SearchRequest(filters=[FilterItem(field="uid", op="contains", value="11111111")])
    res_contains = await db_session.execute(engine.build_base_query(req_contains))
    assert {u.id for u in res_contains.scalars().all()} == {1}


def test_search_column_without_python_type_fallback() -> None:
    engine = SearchEngine(SearchUser)

    class CustomNoPythonType:
        @property
        def python_type(self) -> Any:
            raise NotImplementedError

    class MockColumn:
        key = "unsupported_col"
        type = CustomNoPythonType()

    mock_col = MockColumn()
    result = engine._coerce_value(mock_col, "raw_uncoerced_value")
    assert result == "raw_uncoerced_value"


@pytest.mark.anyio
async def test_search_numeric_coercion_from_string(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)

    req_valid = SearchRequest(filters=[FilterItem(field="id", op="eq", value="2")])
    res_valid = await db_session.execute(engine.build_base_query(req_valid))
    assert {u.id for u in res_valid.scalars().all()} == {2}

    with pytest.raises(ValidationError) as exc_info:
        req_invalid = SearchRequest(filters=[FilterItem(field="id", op="eq", value="not_a_number")])
        engine.build_base_query(req_invalid)
    assert "expected int" in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "page, cursor, should_raise",
    [
        (1, None, False),
        (1, "valid_cursor_token", False),
        (2, None, False),
        (2, "", False),
        (2, "   ", False),
        (2, "valid_cursor_token", True),
        (5, "valid_cursor_token", True),
    ],
)
def test_search_request_pagination_mutual_exclusivity(
    page: int, cursor: str | None, should_raise: bool
) -> None:
    if should_raise:
        with pytest.raises(Exception) as exc_info:
            SearchRequest(page=page, cursor=cursor)
        assert "Cannot combine 'cursor' with 'page' > 1" in str(exc_info.value)
    else:
        req = SearchRequest(page=page, cursor=cursor)
        assert req.page == page
        assert req.cursor == cursor


@pytest.mark.anyio
async def test_search_composite_tuple_filters(db_session: Any, seed_data: None) -> None:
    engine = SearchEngine(SearchUser)

    req_in = SearchRequest(
        filters=[
            FilterItem(
                fields=["id", "username"],
                op="in",
                value=[("1", "admin%"), {"id": 3, "username": "guest"}],
            )
        ]
    )
    res_in = await db_session.execute(engine.build_base_query(req_in))
    assert {u.id for u in res_in.scalars().all()} == {1, 3}

    req_not_in = SearchRequest(
        filters=[FilterItem(fields=["id", "username"], op="not_in", value=[[1, "admin%"]])]
    )
    res_not_in = await db_session.execute(engine.build_base_query(req_not_in))
    assert {u.id for u in res_not_in.scalars().all()} == {2, 3}

    req_eq = SearchRequest(
        filters=[FilterItem(fields=["id", "username"], op="eq", value={"id": "2", "username": "user_special"})]
    )
    res_eq = await db_session.execute(engine.build_base_query(req_eq))
    assert {u.id for u in res_eq.scalars().all()} == {2}

    req_ne = SearchRequest(
        filters=[FilterItem(fields=["id", "username"], op="ne", value=[2, "user_special"])]
    )
    res_ne = await db_session.execute(engine.build_base_query(req_ne))
    assert {u.id for u in res_ne.scalars().all()} == {1, 3}

    req_not = SearchRequest(
        filters=[FilterItem(fields=["id", "username"], op="not", value=[2, "user_special"])]
    )
    res_not = await db_session.execute(engine.build_base_query(req_not))
    assert {u.id for u in res_not.scalars().all()} == {1, 3}


def test_search_composite_tuple_filter_validation_errors() -> None:
    with pytest.raises(PydanticValidationError, match="Cannot specify both 'field' and 'fields'"):
        FilterItem(field="id", fields=["id", "username"], op="eq", value=[1, "a"])

    with pytest.raises(PydanticValidationError, match="'fields' cannot be an empty list"):
        FilterItem(fields=[], op="eq", value=[])

    engine = SearchEngine(SearchUser)
    with pytest.raises(ValidationError, match="only supports direct model columns"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["user.id"], op="eq", value=[1])])
        )

    with pytest.raises(ValidationError, match="not supported for composite 'fields'"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["id", "username"], op="gt", value=[1, "a"])])
        )

    with pytest.raises(ValidationError, match="missing required fields"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["id", "username"], op="eq", value={"id": 1})])
        )

    with pytest.raises(ValidationError, match="requires 2 values"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["id", "username"], op="eq", value=[1])])
        )

    with pytest.raises(ValidationError, match="must be a list, tuple, or dict"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["id", "username"], op="eq", value="scalar")])
        )

    with pytest.raises(ValidationError, match="requires a list of tuples/mappings"):
        engine.build_base_query(
            SearchRequest(filters=[FilterItem(fields=["id", "username"], op="in", value="scalar")])
        )

    with pytest.raises(ForbiddenError):
        engine.build_base_query(
            SearchRequest(
                filters=[FilterItem(fields=["id", "password"], op="eq", value=[1, "foo"])]
            )
        )


def test_search_logical_operator_target_validation_errors() -> None:
    engine = SearchEngine(SearchUser)

    with pytest.raises(ValidationError, match="requires a non-empty 'items' list"):
        engine.build_base_query(SearchRequest(filters=[FilterItem(op="and", items=[])]))

    with pytest.raises(ValidationError, match="requires a non-empty 'items' list"):
        engine.build_base_query(SearchRequest(filters=[FilterItem(op="or", items=None)]))

    with pytest.raises(ValidationError, match="requires 'items', 'field', or 'fields'"):
        engine.build_base_query(SearchRequest(filters=[FilterItem(op="not")]))

    with pytest.raises(ValidationError, match="requires 'field' or 'fields'"):
        engine.build_base_query(SearchRequest(filters=[FilterItem(op="eq", value="x")]))


def test_search_action_prefixed_restriction_and_action_named_column() -> None:
    engine = SearchEngine(ActionNamedColModel)
    table_name = ActionNamedColModel.__tablename__

    with ctx.scope(
        action="listview",
        restricted_fields={f"{table_name}.view", f"{table_name}.view.name"},
    ):
        with pytest.raises(ForbiddenError):
            engine.build_base_query(
                SearchRequest(filters=[FilterItem(field="view", op="eq", value="v")])
            )

        query = engine.build_base_query(
            SearchRequest(filters=[FilterItem(field="name", op="eq", value="n")])
        )
        assert query is not None