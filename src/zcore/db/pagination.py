"""Database Pagination Infrastructure.

This module provides pagination strategies for relational query outputs. It supports
both Page-Number (Offset-based) pagination and high-performance Cursor (Keyset-based)
pagination with base64 encoded metadata, integrating with dynamic configuration boundaries,
security restriction checks, and inspecting declarative model primary keys dynamically.
"""

import base64
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field, PrivateAttr, model_validator
from sqlalchemy import and_, func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select, operators

from zcore.config import settings
from zcore.context.context import ctx
from zcore.db.utils import (
    coerce_column_value,
    get_orm_attr_key,
    get_valid_column_keys,
    is_field_restricted,
)
from zcore.exceptions.base import ForbiddenError, ValidationError
from zcore.utils.helpers import json_dumps, json_loads

T = TypeVar("T")


def _unwrap_order_clause(clause: Any) -> tuple[Any, str]:
    """Unwrap nested SQLAlchemy order modifiers to extract the target column and direction."""
    direction = "asc"
    curr = clause
    while hasattr(curr, "modifier") and hasattr(curr, "element"):
        mod = getattr(curr, "modifier", None)
        if mod is operators.desc_op:
            direction = "desc"
        elif mod is operators.asc_op:
            direction = "asc"
        curr = curr.element
    return curr, direction


class PaginatedResult(Generic[T]):
    """Standardized wrapper container housing paginated database entities and metadata.

    Attributes:
        data: The segment sequence of retrieved database entities.
        meta: A dictionary containing structural page metadata.
    """

    def __init__(self, data: Sequence[T], meta: dict[str, Any]):
        """Initialize the PaginatedResult container.

        Args:
            data: The sequence of retrieved database items.
            meta: Metadata parameters associated with the active pagination page.
        """
        self.data = data
        self.meta = meta


class PageNumberParams(BaseModel):
    """Pydantic parameters representing page-number pagination configurations.

    Attributes:
        page: The targeted page index. Defaults to 1.
        size: The maximum quantity of records to yield per page.
        sort_by: The model attribute name to apply sorting on. Defaults to None.
        sort_order: Sorting direction, either ascending ('asc') or descending ('desc').
            Defaults to "asc".
        include_count: If True, performs an additional database execution to count the
            total matching resources. Defaults to True.
    """

    page: int = Field(default=1, ge=1)
    size: int | None = None
    sort_by: str | None = None
    sort_order: Literal["asc", "desc"] = "asc"
    include_count: bool = True
    _max_size: int | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_and_bound_size(self) -> "PageNumberParams":
        if self.size is not None and self.size < 1:
            self.size = 1

        return self


class CursorParams(BaseModel):
    """Pydantic parameters representing cursor keyset pagination configurations.

    Attributes:
        cursor: The base64-encoded keyset cursor string specifying position context.
            If None, fetches from the beginning. Defaults to None.
        size: The maximum quantity of records to yield in the dataset.
        cursor_field: Target column name used for keyset boundary evaluation. Defaults to None.
        order: Target sorting order applied during keyset boundary traversal. Defaults to None.
    """

    cursor: str | None = None
    size: int | None = None
    cursor_field: str | None = None
    order: Literal["asc", "desc"] | str | None = None
    _max_size: int | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_and_bound_size(self) -> "CursorParams":
        if self.size is not None and self.size < 1:
            self.size = 1

        return self


class BasePagination(Generic[T]):
    """Abstract interface for constructing pagination engines.

    Attributes:
        params_class: The Pydantic model type representing valid pagination inputs.
    """

    params_class: type[BaseModel]

    async def paginate(
        self, session: AsyncSession, query: Select, params: Any, model: Any
    ) -> PaginatedResult[T]:
        """Apply pagination constraints onto an active SQLAlchemy Query.

        Args:
            session: The active asynchronous database session.
            query: The initial SQLAlchemy Select statement.
            params: Validated parameters corresponding to the active `params_class`.
            model: The bound database declarative model.

        Returns:
            A PaginatedResult wrapper enclosing matching records and metadata.

        Raises:
            NotImplementedError: Raised if the subclass does not implement pagination.
        """
        raise NotImplementedError


class PageNumberPagination(BasePagination[T]):
    """Offset-based page-number pagination strategy."""

    params_class = PageNumberParams

    def __init__(
        self,
        default_size: int | None = None,
        max_size: int | None = None,
    ) -> None:
        """Initialize the PageNumberPagination engine.

        Args:
            default_size: Optional fallback page size override. Defaults to None.
            max_size: Optional maximum page size cap override. Defaults to None.
        """
        self.default_size = default_size
        self.max_size = max_size

    async def paginate(
        self, session: AsyncSession, query: Select, params: PageNumberParams, model: Any
    ) -> PaginatedResult[T]:
        """Paginate results using page numbers and offsets with deterministic ordering.

        Args:
            session: The active asynchronous database session.
            query: The database query to execute.
            params: Parameters defining page indexes, sorting rules, and limits.
            model: The SQLAlchemy model to parse metadata attributes from.

        Returns:
            An offset-based PaginatedResult container.

        Raises:
            ForbiddenError: If `sort_by` targets a field restricted by `ctx.restricted_fields`.
            ValidationError: If the requested `sort_by` field does not exist on the target model.
        """
        page = params.page
        default_size = self.default_size or getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        raw_max = (
            getattr(params, "_max_size", None)
            or self.max_size
            or getattr(settings, "PAGINATION_MAX_SIZE", 100)
        )
        max_size: int = int(raw_max) if raw_max is not None else 100
        raw_size = params.size if params.size is not None else default_size
        size_val: int = int(raw_size) if raw_size is not None else 20
        size: int = min(max(size_val, 1), max_size)
        offset = (page - 1) * size

        mapper = inspect(model)
        pk_cols = list(mapper.primary_key)
        pk_keys = [get_orm_attr_key(mapper, col) for col in pk_cols]

        if params.sort_by:
            if is_field_restricted(
                params.sort_by, model, ctx.restricted_fields, action=ctx.get("action")
            ):
                raise ForbiddenError(
                    message=f"Sorting by restricted field '{params.sort_by}' is forbidden."
                )

            valid_columns = get_valid_column_keys(mapper)
            if params.sort_by not in valid_columns:
                raise ValidationError(
                    message=f"Invalid sort field: '{params.sort_by}' on {model.__name__}"
                )

            col = getattr(model, params.sort_by)
            order_fn = (lambda c: c.desc()) if params.sort_order == "desc" else (lambda c: c.asc())
            order_clauses = [order_fn(col)]
            for pk_key in pk_keys:
                if pk_key != params.sort_by:
                    order_clauses.append(order_fn(getattr(model, pk_key)))
            query = query.order_by(None).order_by(*order_clauses)
        else:
            existing_order = list(getattr(query, "_order_by_clauses", ()))
            existing_keys: set[str] = set()
            for clause in existing_order:
                elem, _ = _unwrap_order_clause(clause)
                elem_table = getattr(elem, "table", None)
                if elem_table is not None and elem_table not in mapper.tables:
                    continue
                elem_key = (
                    get_orm_attr_key(mapper, elem)
                    if elem_table is not None
                    else getattr(elem, "key", None)
                )
                if elem_key:
                    existing_keys.add(elem_key)

            tie_breakers = [
                getattr(model, pk_key).asc() for pk_key in pk_keys if pk_key not in existing_keys
            ]
            if tie_breakers:
                query = query.order_by(*tie_breakers)

        total = None
        total_pages = None
        has_next = False
        has_prev = page > 1

        if params.include_count:
            cleaned_query = query.order_by(None)
            count_query = select(func.count()).select_from(cleaned_query.subquery())

            count_result = await session.execute(count_query)
            total = count_result.scalar_one()
            total_pages = math.ceil(total / size) if size > 0 else 0
            has_next = page < total_pages

            paginated_query = query.offset(offset).limit(size)
            items_result = await session.execute(paginated_query)
            items = list(items_result.unique().scalars().all())
        else:
            paginated_query = query.offset(offset).limit(size + 1)
            items_result = await session.execute(paginated_query)
            items = list(items_result.unique().scalars().all())

            if len(items) > size:
                items = items[:size]
                has_next = True

        meta = {
            "total": total,
            "page": page,
            "size": size,
            "total_pages": total_pages,
            "has_next": has_next,
            "has_prev": has_prev,
        }
        return PaginatedResult(data=items, meta=meta)


class CursorPagination(BasePagination[T]):
    """Keyset-based cursor pagination strategy supporting single and composite primary keys."""

    params_class = CursorParams

    def __init__(
        self,
        cursor_field: str | None = None,
        order: str = "desc",
        default_size: int | None = None,
        max_size: int | None = None,
    ):
        """Initialize the CursorPagination engine.

        Args:
            cursor_field: The model field key used to coordinate position boundaries.
                If None, preserves existing query ordering or defaults to the model's
                inspected primary key(s).
            order: The sorting order ('asc' or 'desc'). Defaults to "desc".
            default_size: Optional fallback page size override. Defaults to None.
            max_size: Optional maximum page size cap override. Defaults to None.
        """
        self.cursor_field = cursor_field
        self.order = order.lower() if order else "desc"
        self.default_size = default_size
        self.max_size = max_size

    @staticmethod
    def _get_dialect_name(session: AsyncSession) -> str:
        """Resolve the active SQL dialect name from the database session."""
        try:
            bind = session.get_bind()
            return str(getattr(getattr(bind, "dialect", None), "name", "")).lower()
        except Exception:
            fallback_bind = getattr(session, "bind", None)
            return str(getattr(getattr(fallback_bind, "dialect", None), "name", "")).lower()

    @staticmethod
    def _serialize_cursor_value(value: Any) -> Any:
        """Serialize a Python column value into a JSON-safe cursor representation.

        Args:
            value: The raw Python value retrieved from a model attribute.

        Returns:
            A JSON-serializable primitive representation of the value.
        """
        if isinstance(value, datetime):
            normalized = (
                value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            )
            return normalized.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, (uuid.UUID, Decimal)):
            return str(value)
        return value

    def _encode_cursor(
        self,
        last_item: Any,
        cursor_field: str | None,
        pk_keys: tuple[str, ...],
        keyset_specs: list[tuple[Any, str]],
        redacted_keys: set[str] | None = None,
    ) -> str:
        """Serialize and encode an entity's coordinate parameters to base64.

        Redacts any restricted keyset column values so only safe PK coordinates are
        exposed to clients when sorting internally on restricted fields.

        Args:
            last_item: The boundary database model record to serialize.
            cursor_field: The resolved coordinate field key, or None.
            pk_keys: Ordered Python ORM attribute keys of the model primary key columns.
            keyset_specs: Ordered sequence of `(column_attr, direction)` tuples used for keyset.
            redacted_keys: Optional set of restricted keyset column keys to omit from payload.

        Returns:
            A base64 encoded URL-safe string representation of the cursor coordinate payload.
        """
        redacted = redacted_keys or set()
        pk_keys_set = set(pk_keys)
        is_simple_single_pk = (
            len(pk_keys) == 1
            and not redacted
            and len(keyset_specs) <= 2
            and all(col.key == pk_keys[0] or col.key == cursor_field for col, _ in keyset_specs)
        )

        if is_simple_single_pk:
            coord_key = cursor_field or pk_keys[0]
            payload: dict[str, Any] = {
                "value": self._serialize_cursor_value(getattr(last_item, coord_key, None)),
                "pk": str(getattr(last_item, pk_keys[0], "")),
            }
        else:
            pks_payload = {
                pk_key: self._serialize_cursor_value(getattr(last_item, pk_key, None))
                for pk_key in pk_keys
            }
            extra_values = {
                col.key: self._serialize_cursor_value(getattr(last_item, col.key, None))
                for col, _ in keyset_specs
                if col.key not in pk_keys_set and col.key not in redacted
            }
            value = (
                self._serialize_cursor_value(getattr(last_item, cursor_field, None))
                if cursor_field is not None and cursor_field not in redacted
                else None
            )
            payload = {"value": value, "pks": pks_payload}
            if extra_values:
                payload["values"] = extra_values

        json_str = json_dumps(payload)
        encoded = base64.urlsafe_b64encode(json_str.encode()).decode()
        return encoded.rstrip("=")

    def _decode_cursor(self, cursor_str: str) -> dict[str, Any] | None:
        """Decode and parse an encoded base64 cursor token.

        Args:
            cursor_str: The base64 URL-safe cursor string value.

        Returns:
            A dictionary containing parsed cursor coordinate payloads, or None if empty.

        Raises:
            ValidationError: If the cursor payload is malformed or invalid.
        """
        if not cursor_str:
            return None
        try:
            padding_needed = (4 - len(cursor_str) % 4) % 4
            cursor_str += "=" * padding_needed
            decoded = base64.urlsafe_b64decode(cursor_str.encode()).decode()
            decoded_dict = json_loads(decoded)
            if not isinstance(decoded_dict, dict) or "value" not in decoded_dict:
                raise ValidationError(message="Malformed cursor parameter provided.")

            if "pks" not in decoded_dict and "pk" not in decoded_dict and "id" in decoded_dict:
                decoded_dict["pk"] = decoded_dict["id"]

            if "pks" not in decoded_dict and "pk" not in decoded_dict:
                raise ValidationError(message="Malformed cursor parameter provided.")

            return decoded_dict
        except ValidationError:
            raise
        except Exception as e:
            raise ValidationError(message="Malformed cursor parameter provided.") from e

    async def paginate(
        self, session: AsyncSession, query: Select, params: CursorParams, model: Any
    ) -> PaginatedResult[T]:
        """Paginate results using encoded keyset cursors for single or composite primary keys.

        Preserves existing multi-column query ordering when no conflicting cursor field is
        requested, validates user-supplied cursor fields against `ctx.restricted_fields`,
        redacts internally sorted restricted column values from client cursors (resolving them
        server-side by PK under `scope_query`), handles nullable columns deterministically, and
        appends primary key columns as tie-breakers.

        Args:
            session: The active asynchronous database session.
            query: The database select statement.
            params: Parameters specifying active cursor keys and page size limits.
            model: The target database declarative model class.

        Returns:
            A keyset-based PaginatedResult container.

        Raises:
            ForbiddenError: If the user-supplied cursor field targets a field restricted
                by `ctx.restricted_fields`.
            ValidationError: If the specified cursor_field or cursor payload is invalid
                for the target database model.
        """
        default_size = self.default_size or getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        raw_max = (
            getattr(params, "_max_size", None)
            or self.max_size
            or getattr(settings, "PAGINATION_MAX_SIZE", 100)
        )
        max_size: int = int(raw_max) if raw_max is not None else 100
        raw_size = params.size if params.size is not None else default_size
        size_val: int = int(raw_size) if raw_size is not None else 20
        size: int = min(max(size_val, 1), max_size)
        cursor_data = self._decode_cursor(params.cursor) if params.cursor else None

        mapper = inspect(model)
        pk_cols = tuple(mapper.primary_key)
        pk_keys = tuple(get_orm_attr_key(mapper, col) for col in pk_cols)
        valid_columns = get_valid_column_keys(mapper)
        restricted = ctx.restricted_fields
        current_action = ctx.get("action")

        effective_order = (params.order or self.order or "desc").lower()

        if effective_order not in ("asc", "desc"):
            raise ValidationError(
                message=f"Invalid cursor order: '{effective_order}'. Expected 'asc' or 'desc'."
            )

        existing_specs: list[tuple[Any, str]] = []
        existing_seen_keys: set[str] = set()
        for clause in getattr(query, "_order_by_clauses", ()):
            elem, direction = _unwrap_order_clause(clause)
            elem_table = getattr(elem, "table", None)
            if elem_table is not None and elem_table not in mapper.tables:
                continue
            elem_key = (
                get_orm_attr_key(mapper, elem)
                if elem_table is not None
                else getattr(elem, "key", None)
            )
            if elem_key and elem_key in valid_columns and elem_key not in existing_seen_keys:
                existing_specs.append((getattr(model, elem_key), direction))
                existing_seen_keys.add(elem_key)

        effective_cursor_field = params.cursor_field or self.cursor_field
        if effective_cursor_field is not None:
            if is_field_restricted(
                effective_cursor_field, model, restricted, action=current_action
            ):
                raise ForbiddenError(
                    message=f"Cursor pagination on restricted field '{effective_cursor_field}' is forbidden."
                )
            if effective_cursor_field not in valid_columns:
                raise ValidationError(
                    message=f"Invalid cursor field: '{effective_cursor_field}' on {model.__name__}"
                )

        if effective_cursor_field is not None:
            if existing_specs and existing_specs[0][0].key == effective_cursor_field:
                keyset_specs = list(existing_specs)
                for pk_key in pk_keys:
                    if pk_key not in existing_seen_keys:
                        keyset_specs.append((getattr(model, pk_key), effective_order))
            else:
                cursor_attr = getattr(model, effective_cursor_field)
                keyset_specs = [(cursor_attr, effective_order)] + [
                    (getattr(model, pk_key), effective_order)
                    for pk_key in pk_keys
                    if pk_key != effective_cursor_field
                ]
        elif existing_specs:
            keyset_specs = list(existing_specs)
            for pk_key in pk_keys:
                if pk_key not in existing_seen_keys:
                    keyset_specs.append((getattr(model, pk_key), effective_order))
        else:
            if len(pk_cols) == 1:
                effective_cursor_field = pk_keys[0]
            keyset_specs = [(getattr(model, pk_key), effective_order) for pk_key in pk_keys]

        redacted_keys = {
            col_attr.key
            for col_attr, _ in keyset_specs
            if col_attr.key not in pk_keys
            and is_field_restricted(col_attr.key, model, restricted, action=current_action)
        }

        dialect_name = self._get_dialect_name(session)
        supports_nulls_last = dialect_name not in ("mysql", "mariadb")

        if cursor_data:
            raw_pk = cursor_data["pks"] if "pks" in cursor_data else cursor_data.get("pk")
            if raw_pk is None:
                raise ValidationError(message="Malformed cursor parameter provided.")

            if len(pk_cols) == 1:
                pk_col = pk_cols[0]
                pk_key = pk_keys[0]
                if isinstance(raw_pk, dict):
                    if pk_key in raw_pk:
                        raw_pk_map = {pk_key: raw_pk[pk_key]}
                    elif pk_col.key in raw_pk:
                        raw_pk_map = {pk_key: raw_pk[pk_col.key]}
                    elif pk_col.name in raw_pk:
                        raw_pk_map = {pk_key: raw_pk[pk_col.name]}
                    else:
                        raise ValidationError(message="Malformed cursor parameter provided.")
                else:
                    raw_pk_map = {pk_key: raw_pk}
            else:
                if not isinstance(raw_pk, dict):
                    raise ValidationError(message="Malformed cursor parameter provided.")
                raw_pk_map = {}
                for pk_col, pk_key in zip(pk_cols, pk_keys, strict=True):
                    if pk_key in raw_pk:
                        raw_pk_map[pk_key] = raw_pk[pk_key]
                    elif pk_col.key in raw_pk:
                        raw_pk_map[pk_key] = raw_pk[pk_col.key]
                    elif pk_col.name in raw_pk:
                        raw_pk_map[pk_key] = raw_pk[pk_col.name]
                    else:
                        raise ValidationError(message="Malformed cursor parameter provided.")

            coerced_pk_map = {
                pk_key: coerce_column_value(pk_col, raw_pk_map[pk_key])
                for pk_col, pk_key in zip(pk_cols, pk_keys, strict=True)
            }

            server_resolved_map: dict[str, Any] = {}
            missing_restricted_cols = [
                col_attr for col_attr, _ in keyset_specs if col_attr.key in redacted_keys
            ]
            if missing_restricted_cols:
                pk_cond = and_(*[getattr(model, pk_k) == coerced_pk_map[pk_k] for pk_k in pk_keys])
                lookup_query = select(*missing_restricted_cols).where(pk_cond)
                scoper = getattr(model, "scope_query", None)
                if scoper:
                    lookup_query = scoper(lookup_query)
                lookup_res = await session.execute(lookup_query.limit(1))
                boundary_row = lookup_res.first()
                if boundary_row is None:
                    raise ValidationError(
                        message="Cursor is no longer valid because the boundary record is unavailable."
                    )
                for col_attr, val in zip(missing_restricted_cols, boundary_row, strict=True):
                    server_resolved_map[col_attr.key] = val

            raw_extra_values = cursor_data.get("values")
            extra_values_map = raw_extra_values if isinstance(raw_extra_values, dict) else {}

            active_keyset_specs: list[tuple[Any, str]] = []
            keyset_vals: list[Any] = []
            for idx, (k_col, k_dir) in enumerate(keyset_specs):
                if k_col.key in redacted_keys:
                    if k_col.key in server_resolved_map:
                        active_keyset_specs.append((k_col, k_dir))
                        keyset_vals.append(server_resolved_map[k_col.key])
                    continue

                if k_col.key in extra_values_map:
                    raw_val = extra_values_map[k_col.key]
                elif effective_cursor_field is not None and idx == 0:
                    raw_val = (
                        raw_pk_map[k_col.key]
                        if k_col.key in raw_pk_map and cursor_data["value"] is None
                        else cursor_data["value"]
                    )
                elif k_col.key in coerced_pk_map:
                    active_keyset_specs.append((k_col, k_dir))
                    keyset_vals.append(coerced_pk_map[k_col.key])
                    continue
                elif idx == 0:
                    raw_val = cursor_data["value"]
                else:
                    raise ValidationError(message="Malformed cursor parameter provided.")

                active_keyset_specs.append((k_col, k_dir))
                keyset_vals.append(coerce_column_value(k_col, raw_val))

            clauses: list[Any] = []
            for i, ((k_col, k_dir), k_val) in enumerate(
                zip(active_keyset_specs, keyset_vals, strict=True)
            ):
                is_nullable = bool(getattr(k_col, "nullable", True))
                nulls_are_last = supports_nulls_last or (
                    dialect_name in ("mysql", "mariadb") and k_dir == "desc"
                )
                cmp_expr: Any = None

                if nulls_are_last:
                    if k_val is not None:
                        base_cmp = (k_col < k_val) if k_dir == "desc" else (k_col > k_val)
                        cmp_expr = or_(base_cmp, k_col.is_(None)) if is_nullable else base_cmp
                else:
                    cmp_expr = k_col.isnot(None) if k_val is None else k_col > k_val

                if cmp_expr is None:
                    continue

                if i == 0:
                    clauses.append(cmp_expr)
                else:
                    eq_prefix = [
                        (
                            active_keyset_specs[j][0].is_(None)
                            if keyset_vals[j] is None
                            else active_keyset_specs[j][0] == keyset_vals[j]
                        )
                        for j in range(i)
                    ]
                    clauses.append(and_(*eq_prefix, cmp_expr))

            if clauses:
                query = query.where(or_(*clauses) if len(clauses) > 1 else clauses[0])

        query = query.order_by(None)
        order_clauses: list[Any] = []
        for col, direction in keyset_specs:
            order_expr = col.desc() if direction == "desc" else col.asc()
            if supports_nulls_last and getattr(col, "nullable", True):
                order_expr = order_expr.nulls_last()
            order_clauses.append(order_expr)
        query = query.order_by(*order_clauses)

        paginated_query = query.limit(size + 1)
        items_result = await session.execute(paginated_query)
        items = list(items_result.unique().scalars().all())

        has_more = len(items) > size
        next_cursor = None

        if has_more:
            items = items[:size]
            next_cursor = self._encode_cursor(
                items[-1],
                effective_cursor_field,
                pk_keys,
                keyset_specs,
                redacted_keys=redacted_keys,
            )

        meta = {"next_cursor": next_cursor, "has_more": has_more, "size": size}
        return PaginatedResult(data=items, meta=meta)
