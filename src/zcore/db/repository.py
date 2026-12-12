"""ZCore Database Repository Pattern Layer.

This module provides a Repository pattern implementation for SQLAlchemy
2.0 and Pydantic V2. It decouples business logic from database interactions by exposing
highly specialized, reusable interfaces divided into read, write, and search capabilities.
It supports dynamic pagination, eager load optimization, field pruning, composite primary keys,
and full soft-delete lifecycles.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from pydantic import BaseModel
from sqlalchemy import Select, and_, delete, func, insert, inspect, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.orm.interfaces import ExecutableOption

from zcore.context.context import ctx
from zcore.db.pagination import (
    BasePagination,
    CursorPagination,
    CursorParams,
    PageNumberPagination,
)
from zcore.db.setup import Base
from zcore.db.utils import coerce_column_value, get_orm_attr_key, is_field_restricted
from zcore.utils.timezone import utc_now

if TYPE_CHECKING:
    from zcore.db.search import SearchRequest

ModelType = TypeVar("ModelType", bound=Base)


class AbstractRepository(Generic[ModelType]):
    """Abstract base repository class defining the fundamental schema interface.

    Any custom repository class implementation in ZCore must inherit from this abstraction or
    its mixins.

    Attributes:
        db: The active asynchronous database session.
        model: The SQLAlchemy model class bound to the repository instance.
        pks: Tuple of primary key column representations of the bound model.
        pk_keys: Tuple of primary key ORM attribute keys.
        pk_names: Tuple of primary key column names.
        is_composite_pk: Flag indicating if the model has a composite primary key.
    """

    db: AsyncSession
    model: type[ModelType]
    pks: tuple[Any, ...]
    pk_keys: tuple[str, ...]
    pk_names: tuple[str, ...]
    is_composite_pk: bool
    _cursor_field: str | None = None

    async def get_by_pk(
        self,
        target: ModelType | Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        include_deleted: bool = False,
    ) -> ModelType | None:
        """Fetch a single record by its single or composite primary key target.

        Args:
            target: Model instance, scalar key, tuple/list of composite key values,
                or mapping of key fields to values.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.
            include_deleted: If True, bypasses `scope_query` (e.g. soft-delete filtering)
                during lookup. Defaults to False.

        Returns:
            The retrieved model instance, or None if no matching record is found.
        """
        raise NotImplementedError

    async def get_by_ids(
        self,
        ids: Sequence[Any],
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Sequence[ModelType]:
        """Fetch a sequence of records matching a sequence of primary keys.

        Args:
            ids: A sequence of scalar primary keys or composite key tuples/mappings.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.

        Returns:
            A sequence of retrieved database model instances.
        """
        raise NotImplementedError

    @property
    def pk(self) -> Any:
        """Convenience property for single primary key models.

        Returns:
            The SQLAlchemy primary key column representation.

        Raises:
            AttributeError: If accessed on a composite primary key model.
        """
        if self.is_composite_pk:
            raise AttributeError(
                f"Model '{self.model.__name__}' has a composite primary key {self.pk_keys}. "
                "Access 'self.pks' instead of 'self.pk'."
            )
        return self.pks[0]

    @property
    def pk_key(self) -> str:
        """Convenience property for single primary key ORM attribute key.

        Returns:
            The Python ORM attribute key name of the primary key column.

        Raises:
            AttributeError: If accessed on a composite primary key model.
        """
        if self.is_composite_pk:
            raise AttributeError(
                f"Model '{self.model.__name__}' has a composite primary key {self.pk_keys}. "
                "Access 'self.pk_keys' instead of 'self.pk_key'."
            )
        return self.pk_keys[0]

    @property
    def pk_name(self) -> str:
        """Convenience property for single primary key database column name.

        Returns:
            The physical database column name of the primary key.

        Raises:
            AttributeError: If accessed on a composite primary key model.
        """
        if self.is_composite_pk:
            raise AttributeError(
                f"Model '{self.model.__name__}' has a composite primary key {self.pk_names}. "
                "Access 'self.pk_names' instead of 'self.pk_name'."
            )
        return self.pk_names[0]

    @property
    def cursor_field(self) -> str | None:
        """Resolve the default cursor coordinate field (ORM attribute key).

        Returns:
            The explicitly configured cursor field, the single primary key ORM attribute key,
            or None for composite primary key models to allow multi-column PK keyset pagination.
        """
        if self._cursor_field is not None:
            return self._cursor_field

        if self.is_composite_pk:
            return None

        return self.pk_keys[0]

    @cursor_field.setter
    def cursor_field(self, value: str | None) -> None:
        self._cursor_field = value

    def _get_dialect(self) -> Any:
        """Resolve the active SQLAlchemy dialect bound to the current session."""
        bind: Any
        try:
            bind = self.db.get_bind()
        except Exception:
            bind = getattr(self.db, "bind", None)
        return getattr(bind, "dialect", None)

    def _get_base_query(self) -> Select:
        """Construct the initial select statement for query operations.

        Enforces context security and soft-delete scoping by dynamically executing 'scope_query'
        if defined on the model layer.

        Returns:
            The base Select statement.
        """
        query = select(self.model)
        scoper = getattr(self.model, "scope_query", None)
        if scoper:
            return scoper(query)
        return query

    def _apply_filters(self, query: Select, *criterion: Any, **filters: Any) -> Select:
        """Apply dynamic criteria and keyword filters onto the Select query.

        Args:
            query: The active SQLAlchemy Select query.
            *criterion: Positional binary SQLAlchemy filter expressions.
            **filters: Keyword key-value arguments for standard equality filters.

        Returns:
            The configured Select query.
        """
        if criterion:
            query = query.where(*criterion)
        if filters:
            query = query.filter_by(**filters)
        return query

    def _normalize_pk_value(self, target: Any) -> Any:
        """Extract and type-coerce a single or composite primary key from any supported target.

        Args:
            target: Model instance, dict mapping column keys/names to values,
                tuple/list of values, or a scalar primary key.

        Returns:
            A coerced scalar value for single primary key models, or a tuple of coerced
            values ordered by `self.pks` for composite primary key models.

        Raises:
            ValueError: If target values do not conform to expected primary key structures.
            ValidationError: If type coercion fails for any primary key component.
        """
        if not self.is_composite_pk:
            col = self.pks[0]
            attr_key = self.pk_keys[0]
            if isinstance(target, self.model):
                raw_val = getattr(target, attr_key)
            elif isinstance(target, dict):
                if attr_key in target:
                    raw_val = target[attr_key]
                elif col.key in target:
                    raw_val = target[col.key]
                elif col.name in target:
                    raw_val = target[col.name]
                else:
                    raise ValueError(
                        f"Missing required primary key '{attr_key}' in mapping for '{self.model.__name__}'."
                    )
            elif isinstance(target, (tuple, list)):
                if len(target) != 1:
                    raise ValueError(
                        f"Single primary key sequence for '{self.model.__name__}' requires "
                        f"1 value ({attr_key}), received {len(target)}."
                    )
                raw_val = target[0]
            else:
                raw_val = target

            return coerce_column_value(col, raw_val)

        if isinstance(target, self.model):
            raw_values = tuple(getattr(target, attr_key) for attr_key in self.pk_keys)
        elif isinstance(target, dict):
            extracted: list[Any] = []
            missing: list[str] = []
            for col, attr_key in zip(self.pks, self.pk_keys, strict=True):
                if attr_key in target:
                    extracted.append(target[attr_key])
                elif col.key in target:
                    extracted.append(target[col.key])
                elif col.name in target:
                    extracted.append(target[col.name])
                else:
                    missing.append(attr_key)
            if missing:
                raise ValueError(
                    f"Incomplete composite primary key mapping for '{self.model.__name__}'. "
                    f"Missing required key fields: {missing}"
                )
            raw_values = tuple(extracted)
        elif isinstance(target, (tuple, list)):
            if len(target) != len(self.pks):
                raise ValueError(
                    f"Composite primary key tuple for '{self.model.__name__}' requires "
                    f"{len(self.pks)} values ({self.pk_keys}), received {len(target)}."
                )
            raw_values = tuple(target)
        else:
            raise ValueError(
                f"Model '{self.model.__name__}' has composite primary keys {self.pk_keys}. "
                f"Target lookup must be a model instance, mapping, or tuple/list, received scalar: {target!r}"
            )

        return tuple(
            coerce_column_value(col, val) for col, val in zip(self.pks, raw_values, strict=True)
        )

    def _build_pk_condition(self, target: Any) -> Any:
        """Build equality filter condition for single or composite primary key target.

        Args:
            target: Model instance, dict mapping column keys/names to values,
                tuple/list of values, or scalar.

        Returns:
            SQLAlchemy binary expression or compound `and_` expression matching target primary key.

        Raises:
            ValueError: If target values do not conform to expected primary key structures.
            ValidationError: If type coercion fails for any primary key component.
        """
        normalized = self._normalize_pk_value(target)
        if not self.is_composite_pk:
            return self.pks[0] == normalized
        return and_(*[col == val for col, val in zip(self.pks, normalized, strict=True)])

    def _build_ids_condition(self, ids: Sequence[Any]) -> Any:
        """Construct matching expression for sequences of scalar or composite primary keys.

        Args:
            ids: Sequence of scalars, tuples, dicts, or model instances.

        Returns:
            SQLAlchemy filter expression resolving scalar `in_` or composite `tuple_.in_`.

        Raises:
            ValueError: If items in ids do not conform to the model's primary key signature.
            ValidationError: If type coercion fails for any primary key component.
        """
        normalized = [self._normalize_pk_value(item) for item in ids]
        if not self.is_composite_pk:
            return self.pks[0].in_(normalized)
        return tuple_(*self.pks).in_(normalized)

    def _supports_soft_delete(self) -> bool:
        """Determine whether the underlying model supports soft deletion.

        Returns:
            True if the model implements soft-delete capabilities, False otherwise.
        """
        return hasattr(self.model, "deleted_at") and hasattr(self.model, "soft_delete")


class ReadRepositoryMixin(AbstractRepository[ModelType]):
    """Mixin implementing core query and retrieval operations for repositories.

    Provides common read capabilities including existence checks, single record fetches,
    multi-key batch retrievals, and paginated listings.
    """

    async def exist(self, *criterion: Any, **filters: Any) -> bool:
        """Check if records matching the filters exist in the database.

        Args:
            *criterion: Positional binary SQLAlchemy filter expressions.
            **filters: Keyword key-value arguments for standard equality filters.

        Returns:
            True if matching records are found, False otherwise.
        """
        query = select(*self.pks)
        scoper = getattr(self.model, "scope_query", None)
        if scoper:
            query = scoper(query)
        query = self._apply_filters(query, *criterion, **filters).limit(1)
        result = await self.db.execute(query)
        return result.first() is not None

    async def exist_by_pk(self, target: ModelType | Any, include_deleted: bool = False) -> bool:
        """Check if a record matching the single or composite primary key target exists.

        Args:
            target: Model instance, scalar key, tuple/list of composite key values,
                or mapping of key fields to values.
            include_deleted: If True, bypasses `scope_query` (e.g. soft-delete filtering)
                during lookup. Defaults to False.

        Returns:
            True if a matching record exists, False otherwise.
        """
        condition = self._build_pk_condition(target)
        query = select(*self.pks).where(condition)
        if not include_deleted:
            scoper = getattr(self.model, "scope_query", None)
            if scoper:
                query = scoper(query)
        query = query.limit(1)
        result = await self.db.execute(query)
        return result.first() is not None

    async def get(
        self,
        *criterion: Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        **filters: Any,
    ) -> ModelType | None:
        """Fetch a single record by dynamic filters.

        Args:
            *criterion: Positional binary SQLAlchemy filter expressions.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.
            **filters: Keyword key-value arguments for standard equality filters.

        Returns:
            The retrieved model instance, or None if no matching record is found.
        """
        query = self._get_base_query()
        query = self._apply_filters(query, *criterion, **filters)
        if fields:
            query = query.options(load_only(*fields))
        if options:
            query = query.options(*options) if isinstance(options, list) else query.options(options)
        result = await self.db.execute(query)
        return result.unique().scalars().first()

    async def get_by_pk(
        self,
        target: ModelType | Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        include_deleted: bool = False,
    ) -> ModelType | None:
        """Fetch a single record by its single or composite primary key target.

        Args:
            target: Model instance, scalar key, tuple/list of composite key values,
                or mapping of key fields to values.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.
            include_deleted: If True, bypasses `scope_query` (e.g. soft-delete filtering)
                during lookup. Defaults to False.

        Returns:
            The retrieved model instance, or None if no matching record is found.
        """
        condition = self._build_pk_condition(target)
        query = (
            select(self.model).where(condition)
            if include_deleted
            else self._get_base_query().where(condition)
        )
        if fields:
            query = query.options(load_only(*fields))
        if options:
            query = query.options(*options) if isinstance(options, list) else query.options(options)
        result = await self.db.execute(query)
        return result.unique().scalars().first()

    async def get_by_ids(
        self,
        ids: Sequence[Any],
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Sequence[ModelType]:
        """Fetch a sequence of records matching a sequence of primary keys.

        Args:
            ids: A sequence of scalar primary keys or composite key tuples/mappings.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.

        Returns:
            A sequence of retrieved database model instances.
        """
        if not ids:
            return []

        query = self._get_base_query().where(self._build_ids_condition(ids))
        if fields:
            query = query.options(load_only(*fields))
        if options:
            query = query.options(*options) if isinstance(options, list) else query.options(options)
        result = await self.db.execute(query)
        return result.unique().scalars().all()

    async def get_list(
        self,
        *criterion: Any,
        pagination: Any = None,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        **filters: Any,
    ) -> Any:
        """Fetch a paginated or complete list of records matching filters.

        Args:
            *criterion: Positional binary SQLAlchemy filter expressions.
            pagination: Pagination parameters. Defaults to None.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy execution options. Defaults to None.
            **filters: Keyword key-value arguments for standard equality filters.

        Returns:
            A list of matching records, or a paginated response container.
        """
        query = self._get_base_query()
        query = self._apply_filters(query, *criterion, **filters)
        if fields:
            query = query.options(load_only(*fields))
        if options:
            query = query.options(*options) if isinstance(options, list) else query.options(options)

        if pagination is None:
            result = await self.db.execute(query)
            return result.unique().scalars().all()

        paginator: BasePagination[ModelType] = (
            CursorPagination(
                cursor_field=getattr(pagination, "cursor_field", None) or self.cursor_field,
                order=getattr(pagination, "order", None) or "desc",
            )
            if isinstance(pagination, CursorParams)
            else PageNumberPagination()
        )
        return await paginator.paginate(self.db, query, pagination, self.model)

    async def count(self, *criterion: Any, **filters: Any) -> int:
        """Count records matching dynamic criteria.

        Args:
            *criterion: Positional binary SQLAlchemy filter expressions.
            **filters: Keyword key-value arguments for standard equality filters.

        Returns:
            The total volume of matching records.
        """
        base_query = self._get_base_query()
        query = self._apply_filters(base_query, *criterion, **filters)
        query = query.order_by(None)
        count_query = select(func.count()).select_from(query.subquery())
        result = await self.db.execute(count_query)
        return result.scalar_one()


class WriteRepositoryMixin(Generic[ModelType], AbstractRepository[ModelType]):
    """Mixin implementing data modification, persistence, and deletion lifecycles."""

    def _filter_unrestricted_data(self, schema: BaseModel, partial: bool) -> dict[str, Any]:
        """Dump schema payload while excluding fields restricted in the active context."""
        data = schema.model_dump(exclude_unset=partial)
        restricted = ctx.restricted_fields
        if not restricted:
            return data
        action = ctx.get("action")
        return {
            field: value
            for field, value in data.items()
            if not is_field_restricted(field, self.model, restricted, action=action)
        }

    async def create(self, schema: BaseModel, **extra_data: Any) -> ModelType:
        """Create a new database record from a validated creation schema and dynamic fields.

        Args:
            schema: The validated Pydantic model containing properties for the new record.
            **extra_data: Dynamic fields to merge with the primary payload.

        Returns:
            The created and refreshed database model instance.
        """
        data = self._filter_unrestricted_data(schema, partial=False)
        data.update(extra_data)
        record = self.model(**data)
        self.db.add(record)
        await self.db.flush()
        await self.db.refresh(record)
        return record

    async def create_multi(
        self, schemas: list[BaseModel], refresh: bool = False
    ) -> Sequence[ModelType]:
        """Create multiple database records with dialect-aware fallback for returning support.

        Args:
            schemas: A list of Pydantic schemas representing the new database objects.
            refresh: If True, executes an explicit database refresh on each record individually.
                Defaults to False.

        Returns:
            A sequence of created database model instances.
        """
        if not schemas:
            return []

        payloads = [self._filter_unrestricted_data(schema, partial=False) for schema in schemas]
        dialect = self._get_dialect()
        supports_returning = bool(getattr(dialect, "insert_returning", False))

        if supports_returning:
            stmt = insert(self.model).values(payloads).returning(self.model)
            result = await self.db.execute(stmt)
            await self.db.flush()
            records = list(result.scalars().all())
            if refresh:
                for r in records:
                    await self.db.refresh(r)
            return records

        records = [self.model(**p) for p in payloads]
        self.db.add_all(records)
        await self.db.flush()
        if refresh:
            for r in records:
                await self.db.refresh(r)
        return records

    async def update(
        self,
        target: ModelType | Any,
        schema: BaseModel,
        partial: bool = False,
        **extra_data: Any,
    ) -> ModelType | None:
        """Update an existing database record from a model instance, primary key, or composite mapping.

        Args:
            target: Model instance, primary key identifier, composite tuple, or composite mapping.
            schema: The Pydantic update schema containing modified parameters.
            partial: If True, applies modifications as a partial patch (ignoring unset fields).
                If False, updates the record using all unrestricted fields. Defaults to False.
            **extra_data: Dynamic fields to merge with the primary payload.

        Returns:
            The updated and refreshed database model instance, or None if the record was not found.
        """
        if isinstance(target, self.model):
            record = target
        else:
            found_record = await self.get_by_pk(target)
            if not found_record:
                return None
            record = found_record

        update_data = self._filter_unrestricted_data(schema, partial)
        update_data.update(extra_data)
        for field, value in update_data.items():
            setattr(record, field, value)
        await self.db.flush()
        await self.db.refresh(record)
        return record

    async def update_multi(
        self,
        data: dict[ModelType | Any, BaseModel],
        partial: bool = False,
        refresh: bool = False,
    ) -> Sequence[ModelType]:
        """Bulk update multiple scoped database records supporting single or composite keys.

        Fetches matching records through `_get_base_query` (respecting soft-delete and custom
        `scope_query` filters), applies partial or full unrestricted schema updates cleanly per instance,
        and flushes changes within the active transaction.

        Args:
            data: A mapping of model instances, scalar keys, tuples, or dicts to their update schemas.
            partial: If True, ignores unset schema fields. Defaults to False.
            refresh: If True, executes an explicit database refresh on each updated record.
                Defaults to False.

        Returns:
            A sequence containing the updated database model instances.
        """
        if not data:
            return []

        normalized_entries: list[tuple[Any, BaseModel]] = [
            (self._normalize_pk_value(key), schema) for key, schema in data.items()
        ]
        target_ids = [pk_val for pk_val, _ in normalized_entries]

        existing_records = await self.get_by_ids(ids=target_ids)
        if not existing_records:
            return []

        record_map = {self._normalize_pk_value(rec): rec for rec in existing_records}
        updated_map: dict[Any, ModelType] = {}

        for pk_val, schema in normalized_entries:
            record = record_map.get(pk_val)
            if record is None:
                continue

            update_data = self._filter_unrestricted_data(schema, partial)
            for field, value in update_data.items():
                setattr(record, field, value)
            updated_map[pk_val] = record

        if not updated_map:
            return []

        await self.db.flush()

        updated_records = list(updated_map.values())
        if refresh:
            for record in updated_records:
                await self.db.refresh(record)

        return updated_records

    async def delete(self, target: ModelType | Any, force: bool = False) -> ModelType | None:
        """Delete a single record supporting single and composite primary keys.

        Args:
            target: Model instance, primary key identifier, composite tuple, or composite mapping.
            force: If True, executes a permanent physical hard deletion. Defaults to False.

        Returns:
            The deleted or soft-deleted database model instance, or None if not found.
        """
        if isinstance(target, self.model):
            record = target
        else:
            found_record = await self.get_by_pk(target, include_deleted=force)
            if not found_record:
                return None
            record = found_record

        if not force and self._supports_soft_delete():
            cast(Any, record).soft_delete()
            await self.db.flush()
            await self.db.refresh(record)
            return record

        await self.db.delete(record)
        await self.db.flush()
        return record

    async def delete_multi(self, ids: Sequence[Any], force: bool = False) -> Sequence[ModelType]:
        """Delete multiple scoped records by primary keys supporting single and composite entities.

        Args:
            ids: Sequence of primary keys, composite tuples, mappings, or model instances.
            force: If True, executes permanent physical hard deletions. Defaults to False.

        Returns:
            A sequence containing the deleted or soft-deleted database model instances.
        """
        if not ids:
            return []

        dialect = self._get_dialect()
        supports_returning = bool(getattr(dialect, "delete_returning", False))
        ids_condition = self._build_ids_condition(ids)

        if not force:
            scoped_pk_query = (
                self._get_base_query().with_only_columns(*self.pks).where(ids_condition)
            )
            pk_rows = (await self.db.execute(scoped_pk_query)).all()
            if not pk_rows:
                return []
            target_pks = list(
                dict.fromkeys(row[0] if not self.is_composite_pk else tuple(row) for row in pk_rows)
            )
            effective_condition = self._build_ids_condition(target_pks)
        else:
            effective_condition = ids_condition

        if not force and self._supports_soft_delete():
            model_sd = cast(Any, self.model)
            supports_update_returning = bool(getattr(dialect, "update_returning", False))
            deletion_time = utc_now()
            soft_stmt = (
                update(self.model)
                .where(effective_condition, model_sd.deleted_at.is_(None))
                .values(deleted_at=deletion_time)
            )

            if supports_update_returning:
                soft_ret_stmt = soft_stmt.returning(self.model).execution_options(
                    populate_existing=True
                )
                soft_ret_res = await self.db.execute(soft_ret_stmt)
                await self.db.flush()
                return list(soft_ret_res.scalars().all())

            await self.db.execute(soft_stmt)
            await self.db.flush()
            soft_fb_query = (
                select(self.model)
                .where(effective_condition)
                .execution_options(populate_existing=True)
            )
            soft_fb_res = await self.db.execute(soft_fb_query)
            return list(soft_fb_res.scalars().all())

        if supports_returning:
            del_ret_stmt = delete(self.model).where(effective_condition).returning(self.model)
            del_ret_scalars = await self.db.scalars(del_ret_stmt)
            await self.db.flush()
            deleted_records = list(del_ret_scalars.all())
            for record in deleted_records:
                if record in self.db:
                    self.db.expunge(record)
            return deleted_records

        del_sel_query = select(self.model).where(effective_condition)
        del_sel_res = await self.db.execute(del_sel_query)
        hard_records = list(del_sel_res.scalars().all())
        if hard_records:
            del_stmt = delete(self.model).where(effective_condition)
            await self.db.execute(del_stmt)
            await self.db.flush()
            for record in hard_records:
                self.db.expunge(record)
        return hard_records

    async def restore(self, target: ModelType | Any) -> ModelType | None:
        """Restore a previously soft-deleted record supporting single and composite entities.

        Args:
            target: Model instance, primary key identifier, composite tuple, or composite mapping.

        Returns:
            The restored database model instance, or None if not found, not soft-deleted,
            or soft-delete is unsupported.
        """
        if not self._supports_soft_delete():
            return None

        if isinstance(target, self.model):
            record = target
        else:
            found_record = await self.get_by_pk(target, include_deleted=True)
            if not found_record:
                return None
            record = found_record

        record_sd = cast(Any, record)
        if not record_sd.is_deleted:
            return None

        record_sd.restore()
        await self.db.flush()
        await self.db.refresh(record)
        return record

    async def restore_multi(self, ids: Sequence[Any]) -> Sequence[ModelType]:
        """Restore multiple soft-deleted records supporting single and composite entities.

        Args:
            ids: Sequence of primary keys, composite tuples, mappings, or model instances.

        Returns:
            A sequence of restored database model instances.
        """
        if not ids or not self._supports_soft_delete():
            return []

        model_sd = cast(Any, self.model)
        dialect = self._get_dialect()
        supports_update_returning = bool(getattr(dialect, "update_returning", False))
        ids_condition = self._build_ids_condition(ids)

        if supports_update_returning:
            restore_ret_stmt = (
                update(self.model)
                .where(ids_condition, model_sd.deleted_at.is_not(None))
                .values(deleted_at=None)
                .returning(self.model)
                .execution_options(populate_existing=True)
            )
            restore_ret_res = await self.db.execute(restore_ret_stmt)
            await self.db.flush()
            return list(restore_ret_res.scalars().all())

        pk_query = select(*self.pks).where(ids_condition, model_sd.deleted_at.is_not(None))
        pk_rows = (await self.db.execute(pk_query)).all()
        if not pk_rows:
            return []
        target_pks = list(
            dict.fromkeys(row[0] if not self.is_composite_pk else tuple(row) for row in pk_rows)
        )
        target_condition = self._build_ids_condition(target_pks)

        restore_fb_stmt = update(self.model).where(target_condition).values(deleted_at=None)
        await self.db.execute(restore_fb_stmt)
        await self.db.flush()
        restore_fb_query = (
            select(self.model).where(target_condition).execution_options(populate_existing=True)
        )
        restore_fb_res = await self.db.execute(restore_fb_query)
        return list(restore_fb_res.scalars().all())


class SearchRepositoryMixin(AbstractRepository[ModelType]):
    """Mixin coordinating structured application search operations."""

    async def search(
        self,
        search_in: "SearchRequest",
        pagination: Any = None,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Any:
        """Search and filter database models dynamically with load optimization.

        Args:
            search_in: A SearchRequest parameter configuration representing constraints.
            pagination: Pagination settings. Defaults to None.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional SQLAlchemy executable options. Defaults to None.

        Returns:
            A paginated response object containing matches, or a complete list of
            unpaginated models.
        """
        from zcore.db.search import SearchEngine

        engine = SearchEngine(self.model)
        base_query = self._get_base_query()

        if fields:
            base_query = base_query.options(load_only(*fields))
        if options:
            base_query = (
                base_query.options(*options)
                if isinstance(options, list)
                else base_query.options(options)
            )

        query = engine.build_base_query(search_in, base_query=base_query)
        query = self._apply_filters(query)
        if pagination is None:
            result = await self.db.execute(query)
            return result.unique().scalars().all()

        paginator: BasePagination[ModelType]
        if isinstance(pagination, CursorParams):
            if pagination.cursor_field:
                sort_field: str | None = pagination.cursor_field
                sort_order = pagination.order or "desc"
            elif search_in.sort:
                sort_field = None
                sort_order = pagination.order or search_in.sort[0].order
            else:
                sort_field = self.cursor_field
                sort_order = pagination.order or "desc"
            paginator = CursorPagination(cursor_field=sort_field, order=sort_order)
        else:
            paginator = PageNumberPagination()

        return await paginator.paginate(self.db, query, pagination, self.model)


class BaseRepository(
    Generic[ModelType],
    ReadRepositoryMixin[ModelType],
    WriteRepositoryMixin[ModelType],
    SearchRepositoryMixin[ModelType],
):
    """The default implementation combining Read, Write, and Search capabilities."""

    def __init__(self, model: type[ModelType], db: AsyncSession):
        """Initialize the BaseRepository supporting single and composite primary keys.

        Args:
            model: The SQLAlchemy declarative model class linked to this repository.
            db: The active asynchronous SQLAlchemy session.
        """
        self.model = model
        self.db = db
        mapper = inspect(self.model)
        self.pks = tuple(mapper.primary_key)
        self.pk_keys = tuple(get_orm_attr_key(mapper, col) for col in self.pks)
        self.pk_names = tuple(col.name for col in self.pks)
        self.is_composite_pk = len(self.pks) > 1
        self._cursor_field = None
