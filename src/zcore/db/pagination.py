"""Database Pagination Infrastructure.

This module provides pagination strategies for relational query outputs. It supports
both Page-Number (Offset-based) pagination and high-performance Cursor (Keyset-based)
pagination with base64 encoded metadata, integrating with dynamic configuration boundaries
and inspecting declarative model primary keys dynamically.
"""

import base64
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import and_, func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from zcore.config import settings
from zcore.db.utils import coerce_column_value
from zcore.exceptions.base import ValidationError
from zcore.utils.helpers import json_dumps, json_loads

T = TypeVar("T")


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

    @model_validator(mode="after")
    def _validate_and_bound_size(self) -> "PageNumberParams":
        default_size = getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        max_size = getattr(settings, "PAGINATION_MAX_SIZE", 100)

        if self.size is None:
            self.size = default_size
        elif self.size < 1:
            self.size = 1
        elif self.size > max_size:
            self.size = max_size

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

    @model_validator(mode="after")
    def _validate_and_bound_size(self) -> "CursorParams":
        default_size = getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        max_size = getattr(settings, "PAGINATION_MAX_SIZE", 100)

        if self.size is None:
            self.size = default_size
        elif self.size < 1:
            self.size = 1
        elif self.size > max_size:
            self.size = max_size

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
            ValidationError: If the requested `sort_by` field does not exist on the target model.
        """
        page = params.page
        raw_size = params.size or getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        size: int = int(raw_size) if raw_size is not None else 20
        offset = (page - 1) * size

        mapper = inspect(model)
        pk_cols = list(mapper.primary_key)

        if params.sort_by:
            valid_columns = {col.key for col in mapper.columns}
            if params.sort_by not in valid_columns:
                raise ValidationError(
                    message=f"Invalid sort field: '{params.sort_by}' on {model.__name__}"
                )

            col = getattr(model, params.sort_by)
            order_fn = (lambda c: c.desc()) if params.sort_order == "desc" else (lambda c: c.asc())
            order_clauses = [order_fn(col)]
            for pk_col in pk_cols:
                if pk_col.key != params.sort_by:
                    order_clauses.append(order_fn(pk_col))
            query = query.order_by(None).order_by(*order_clauses)
        else:
            existing_order = list(getattr(query, "_order_by_clauses", ()))
            existing_keys: set[str] = set()
            for clause in existing_order:
                elem = getattr(clause, "element", clause)
                elem_key = getattr(elem, "key", None)
                if elem_key:
                    existing_keys.add(elem_key)

            tie_breakers = [pk_col.asc() for pk_col in pk_cols if pk_col.key not in existing_keys]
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
            items = list(items_result.scalars().all())
        else:
            paginated_query = query.offset(offset).limit(size + 1)
            items_result = await session.execute(paginated_query)
            items = list(items_result.scalars().all())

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

    def __init__(self, cursor_field: str | None = None, order: str = "desc"):
        """Initialize the CursorPagination engine.

        Args:
            cursor_field: The model field key used to coordinate position boundaries.
                If None, dynamically defaults to the model's inspected primary key(s).
            order: The sorting order ('asc' or 'desc'). Defaults to "desc".
        """
        self.cursor_field = cursor_field
        self.order = order.lower() if order else "desc"

    @staticmethod
    def _serialize_cursor_value(value: Any) -> Any:
        """Serialize a Python column value into a JSON-safe cursor representation.

        Args:
            value: The raw Python value retrieved from a model attribute.

        Returns:
            A JSON-serializable primitive representation of the value.
        """
        if isinstance(value, datetime):
            normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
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
        pk_cols: tuple[Any, ...],
    ) -> str:
        """Serialize and encode an entity's coordinate parameters to base64.

        Args:
            last_item: The boundary database model record to serialize.
            cursor_field: The resolved coordinate field key, or None for pure PK keyset mode.
            pk_cols: Inspected SQLAlchemy primary key columns of the entity.

        Returns:
            A base64 encoded URL-safe string representation of the cursor coordinate payload.
        """
        value = (
            self._serialize_cursor_value(getattr(last_item, cursor_field, None))
            if cursor_field is not None
            else None
        )

        if len(pk_cols) == 1:
            pk_payload: Any = str(getattr(last_item, pk_cols[0].key, ""))
        else:
            pk_payload = {
                col.key: self._serialize_cursor_value(getattr(last_item, col.key, None))
                for col in pk_cols
            }

        payload = {"value": value, "pk": pk_payload}

        json_str = json_dumps(payload)
        encoded = base64.urlsafe_b64encode(json_str.encode()).decode()
        return encoded.rstrip("=")

    def _decode_cursor(self, cursor_str: str) -> dict[str, Any] | None:
        """Decode and parse an encoded base64 cursor token.

        Args:
            cursor_str: The base64 URL-safe cursor string value.

        Returns:
            A dictionary containing parsed "value" and "pk" fields, or None if empty.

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

            if "pk" not in decoded_dict and "id" in decoded_dict:
                decoded_dict["pk"] = decoded_dict["id"]

            if "pk" not in decoded_dict:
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

        Args:
            session: The active asynchronous database session.
            query: The database select statement.
            params: Parameters specifying active cursor keys and page size limits.
            model: The target database declarative model class.

        Returns:
            A keyset-based PaginatedResult container.

        Raises:
            ValidationError: If the specified cursor_field or cursor payload is invalid
                for the target database model.
        """
        raw_size = params.size or getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        size: int = int(raw_size) if raw_size is not None else 20
        cursor_data = self._decode_cursor(params.cursor) if params.cursor else None

        mapper = inspect(model)
        pk_cols = tuple(mapper.primary_key)
        pk_keys = tuple(col.key for col in pk_cols)

        effective_cursor_field = params.cursor_field or self.cursor_field
        if effective_cursor_field is None and len(pk_cols) == 1:
            effective_cursor_field = pk_keys[0]

        effective_order = (params.order or self.order or "desc").lower()
        if effective_order not in ("asc", "desc"):
            raise ValidationError(
                message=f"Invalid cursor order: '{effective_order}'. Expected 'asc' or 'desc'."
            )

        valid_columns = {col.key for col in mapper.columns}
        if effective_cursor_field is not None and effective_cursor_field not in valid_columns:
            raise ValidationError(
                message=f"Invalid cursor field: '{effective_cursor_field}' on {model.__name__}"
            )

        if effective_cursor_field is None:
            keyset_cols = [getattr(model, col.key) for col in pk_cols]
        else:
            cursor_attr = getattr(model, effective_cursor_field)
            keyset_cols = [cursor_attr] + [
                getattr(model, col.key) for col in pk_cols if col.key != effective_cursor_field
            ]

        if cursor_data:
            raw_pk = cursor_data["pk"]

            if len(pk_cols) == 1:
                if isinstance(raw_pk, dict):
                    col_key = pk_cols[0].key
                    col_name = pk_cols[0].name
                    if col_key in raw_pk:
                        raw_pk_map = {col_key: raw_pk[col_key]}
                    elif col_name in raw_pk:
                        raw_pk_map = {col_key: raw_pk[col_name]}
                    else:
                        raise ValidationError(message="Malformed cursor parameter provided.")
                else:
                    raw_pk_map = {pk_cols[0].key: raw_pk}
            else:
                if not isinstance(raw_pk, dict):
                    raise ValidationError(message="Malformed cursor parameter provided.")
                raw_pk_map = {}
                for col in pk_cols:
                    if col.key in raw_pk:
                        raw_pk_map[col.key] = raw_pk[col.key]
                    elif col.name in raw_pk:
                        raw_pk_map[col.key] = raw_pk[col.name]
                    else:
                        raise ValidationError(message="Malformed cursor parameter provided.")

            keyset_vals: list[Any] = []
            for idx, k_col in enumerate(keyset_cols):
                if effective_cursor_field is not None and idx == 0:
                    raw_val = (
                        raw_pk_map[k_col.key]
                        if k_col.key in raw_pk_map and cursor_data["value"] is None
                        else cursor_data["value"]
                    )
                else:
                    raw_val = raw_pk_map[k_col.key]
                keyset_vals.append(coerce_column_value(k_col, raw_val))

            clauses: list[Any] = []
            for i, (k_col, k_val) in enumerate(zip(keyset_cols, keyset_vals, strict=True)):
                if k_val is None:
                    continue
                cmp_expr = (k_col < k_val) if effective_order == "desc" else (k_col > k_val)
                if i == 0:
                    clauses.append(cmp_expr)
                else:
                    eq_prefix = [
                        (
                            keyset_cols[j].is_(None)
                            if keyset_vals[j] is None
                            else keyset_cols[j] == keyset_vals[j]
                        )
                        for j in range(i)
                    ]
                    clauses.append(and_(*eq_prefix, cmp_expr))

            if clauses:
                query = query.where(or_(*clauses) if len(clauses) > 1 else clauses[0])

        query = query.order_by(None)
        order_clauses = [
            col.desc() if effective_order == "desc" else col.asc() for col in keyset_cols
        ]
        query = query.order_by(*order_clauses)

        paginated_query = query.limit(size + 1)
        items_result = await session.execute(paginated_query)
        items = list(items_result.scalars().all())

        has_more = len(items) > size
        next_cursor = None

        if has_more:
            items = items[:size]
            next_cursor = self._encode_cursor(items[-1], effective_cursor_field, pk_cols)

        meta = {"next_cursor": next_cursor, "has_more": has_more, "size": size}
        return PaginatedResult(data=items, meta=meta)