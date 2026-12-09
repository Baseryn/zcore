"""ZCore Core Business Service Layer.

This module provides structural base service abstractions and mixins for orchestration
of domain logic in the ZCore framework. It coordinates transactional operations, integrates
lifecycle hooks (pre- and post-execution stages), and facilitates safe unit-of-work
commits to prevent premature transactional boundaries from breaking transaction atomicity.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    TypeVar,
)

from pydantic import BaseModel
from sqlalchemy.orm.interfaces import ExecutableOption

from zcore.db.search import SearchRequest
from zcore.db.setup import Base
from zcore.exceptions.base import EntityNotFound

if TYPE_CHECKING:
    from zcore.db.repository import BaseRepository

ModelType = TypeVar("ModelType", bound=Base)
R = TypeVar("R")


class AbstractService(Generic[ModelType]):
    """Abstract base service interface enforcing a standard structure for domain services.

    Attributes:
        repository: The bound data persistence repository.
        model: The declarative SQLAlchemy model class matching this service domain.
    """

    repository: "BaseRepository"
    model: type[ModelType]

    async def get(
        self,
        *criterion: Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        **filters: Any,
    ) -> ModelType:
        """Fetch a single domain entity by dynamic filters.

        Args:
            *criterion: Dynamic positional conditions.
            fields: Selective list of model fields to return. Defaults to None.
            options: Execution configurations such as load options. Defaults to None.
            **filters: Dynamic keyword filters.

        Returns:
            The retrieved model instance.
        """
        raise NotImplementedError

    async def get_by_pk(
        self,
        target: ModelType | Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> ModelType:
        """Fetch a single domain entity by its single or composite primary key.

        Args:
            target: Model instance, scalar key, composite key tuple/list, or key mapping.
            fields: Selective list of model fields to return. Defaults to None.
            options: Execution configurations such as load options. Defaults to None.

        Returns:
            The retrieved model instance.
        """
        raise NotImplementedError

    async def get_by_ids(
        self,
        ids: Sequence[Any],
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Sequence[ModelType]:
        """Fetch a sequence of domain entities matching the sequence of keys.

        Args:
            ids: Sequence of target entity keys to retrieve.
            fields: Selective list of model fields to return. Defaults to None.
            options: Execution configurations such as load options. Defaults to None.

        Returns:
            A sequence of retrieved database model instances.
        """
        raise NotImplementedError


class ReadServiceMixin(AbstractService[ModelType]):
    """Mixin implementing standardized read-only orchestration routines."""

    async def post_get(self, model: ModelType) -> ModelType:
        """Extension interceptor executed after a single entity is retrieved."""
        return model

    async def post_get_multi(self, models: Sequence[ModelType]) -> Sequence[ModelType]:
        """Extension interceptor executed after a batch sequence is retrieved."""
        return models

    async def exist(self, *criterion: Any, **filters: Any) -> bool:
        """Verify the existence of a target entity in the database."""
        return await self.repository.exist(*criterion, **filters)

    async def exist_by_pk(self, target: ModelType | Any) -> bool:
        """Verify the existence of an entity by its single or composite primary key."""
        return await self.repository.exist_by_pk(target)

    async def get(
        self,
        *criterion: Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        **filters: Any,
    ) -> ModelType:
        """Fetch a single domain entity, applying post-retrieval hooks.

        Args:
            *criterion: Dynamic positional conditions.
            fields: Selective list of model fields to load. Defaults to None.
            options: Additional execution options. Defaults to None.
            **filters: Dynamic keyword filters.

        Returns:
            The processed database model instance.

        Raises:
            EntityNotFound: If the target entity identifier is not found in the database.
        """
        result = await self.repository.get(*criterion, fields=fields, options=options, **filters)
        if not result:
            raise EntityNotFound(message=f"{self.model.__name__} not found.")
        return await self.post_get(result)

    async def get_by_pk(
        self,
        target: ModelType | Any,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> ModelType:
        """Fetch a single domain entity by primary key, applying post-retrieval hooks.

        Args:
            target: Model instance, scalar key, composite key tuple/list, or key mapping.
            fields: Selective list of model fields to load. Defaults to None.
            options: Additional execution options. Defaults to None.

        Returns:
            The processed database model instance.

        Raises:
            EntityNotFound: If the target entity is not found in the database.
        """
        result = await self.repository.get_by_pk(target, fields=fields, options=options)
        if not result:
            raise EntityNotFound(message=f"{self.model.__name__} not found.")
        return await self.post_get(result)

    async def get_by_ids(
        self,
        ids: Sequence[Any],
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Sequence[ModelType]:
        """Fetch multiple domain entities by their identifiers, applying post-retrieval hooks."""
        result = await self.repository.get_by_ids(ids, fields, options)
        return await self.post_get_multi(result)

    async def get_list(
        self,
        *criterion: Any,
        pagination: Any = None,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
        **filters: Any,
    ) -> Any:
        """Fetch a paginated or complete listing of entities, applying post-retrieval hooks.

        Args:
            *criterion: Positional binary SQLAlchemy filter expressions.
            pagination: Pagination parameters. Defaults to None.
            fields: Selective list of model fields to return. Defaults to None.
            options: Additional execution options. Defaults to None.
            **filters: Dynamic keyword filters.

        Returns:
            A list of matching records, or a paginated response container.
        """
        result = await self.repository.get_list(
            *criterion, pagination=pagination, fields=fields, options=options, **filters
        )
        if pagination is None:
            return await self.post_get_multi(result)
        result.data = await self.post_get_multi(result.data)
        return result

    async def count(self, *criterion: Any, **filters: Any) -> int:
        """Count the volume of entities matching dynamic criteria."""
        return await self.repository.count(*criterion, **filters)


class WriteServiceMixin(Generic[ModelType], AbstractService[ModelType]):
    """Mixin implementing standardized mutation, persistence, and deletion orchestration routines."""

    auto_resolve_target: bool = True

    async def _resolve_target(
        self,
        target: ModelType | Any,
        *,
        include_deleted: bool = False,
    ) -> ModelType | None:
        """Resolve a primary key target into a persisted database model instance."""
        if isinstance(target, self.model):
            return target
        return await self.repository.get_by_pk(target, include_deleted=include_deleted)

    async def pre_create(self, schema: BaseModel) -> dict[str, Any] | None:
        """Hook triggered prior to single-record database insertion."""
        return None

    async def post_create(self, model: ModelType) -> None:
        """Hook triggered after single-record database insertion."""
        pass

    async def pre_create_multi(self, schemas: list[BaseModel]) -> None:
        """Hook triggered prior to batch database insertions."""
        pass

    async def post_create_multi(self, models: Sequence[ModelType]) -> None:
        """Hook triggered after batch database insertions."""
        pass

    async def pre_update(
        self, target: ModelType | Any, schema: BaseModel, partial: bool
    ) -> dict[str, Any] | None:
        """Hook triggered prior to modifying a record."""
        return None

    async def post_update(self, model: ModelType) -> None:
        """Hook triggered after modifying a single record."""
        pass

    async def pre_update_multi(self, data: dict[ModelType | Any, BaseModel], partial: bool) -> None:
        """Hook triggered prior to updating a batch of records."""
        pass

    async def post_update_multi(self, models: Sequence[ModelType]) -> None:
        """Hook triggered after updating a batch of records."""
        pass

    async def pre_delete(self, target: ModelType | Any, force: bool = False) -> None:
        """Hook triggered prior to deleting a single record."""
        pass

    async def post_delete(self, model: ModelType, force: bool = False) -> None:
        """Hook triggered after deleting a single record."""
        pass

    async def pre_delete_multi(self, ids: Sequence[Any], force: bool = False) -> None:
        """Hook triggered prior to deleting a batch of records."""
        pass

    async def post_delete_multi(self, models: Sequence[ModelType], force: bool = False) -> None:
        """Hook triggered after deleting a batch of records."""
        pass

    async def pre_restore(self, target: ModelType | Any) -> None:
        """Hook triggered prior to restoring a single soft-deleted record."""
        pass

    async def post_restore(self, model: ModelType) -> None:
        """Hook triggered after restoring a single soft-deleted record."""
        pass

    async def pre_restore_multi(self, ids: Sequence[Any]) -> None:
        """Hook triggered prior to restoring a batch of soft-deleted records."""
        pass

    async def post_restore_multi(self, models: Sequence[ModelType]) -> None:
        """Hook triggered after restoring a batch of soft-deleted records."""
        pass

    def _is_uow_managed(self) -> bool:
        """Check whether the active database session is managed by an external UnitOfWork."""
        session_info = getattr(self.repository.db, "info", None)
        return isinstance(session_info, Mapping) and bool(session_info.get("uow_managed", False))

    async def _safe_rollback(self) -> None:
        """Execute a session rollback if transaction state is not managed externally."""
        if not self._is_uow_managed():
            await self.repository.db.rollback()

    async def _safe_commit(self) -> None:
        """Execute a session commit if transaction state is not managed externally."""
        if not self._is_uow_managed():
            try:
                await self.repository.db.commit()
            except Exception:
                await self._safe_rollback()
                raise

    async def _execute_write(self, operation: Callable[[], Awaitable[R]]) -> R:
        """Execute a write lifecycle block with safe rollback on error and unit-of-work-aware commit."""
        try:
            result = await operation()
        except Exception:
            await self._safe_rollback()
            raise
        await self._safe_commit()
        return result

    async def on_create(self, schema: BaseModel, **extra_data: Any) -> ModelType:
        """Execute core single-record creation in database."""
        return await self.repository.create(schema, **extra_data)

    async def on_create_multi(
        self, schemas: list[BaseModel], refresh: bool = False
    ) -> Sequence[ModelType]:
        """Execute core batch-record creation in database."""
        return await self.repository.create_multi(schemas, refresh=refresh)

    async def on_update(
        self,
        target: ModelType | Any,
        schema: BaseModel,
        partial: bool = False,
        **extra_data: Any,
    ) -> ModelType | None:
        """Execute core single-record update in database."""
        record = await self._resolve_target(target)
        if not record:
            return None
        return await self.repository.update(record, schema, partial, **extra_data)

    async def on_update_multi(
        self,
        data: dict[ModelType | Any, BaseModel],
        partial: bool = False,
        refresh: bool = False,
    ) -> Sequence[ModelType]:
        """Execute core batch-record updates in database."""
        return await self.repository.update_multi(data, partial, refresh=refresh)

    async def on_delete(self, target: ModelType | Any, force: bool = False) -> ModelType | None:
        """Execute core single-record deletion in database."""
        record = await self._resolve_target(target, include_deleted=force)
        if not record:
            return None
        return await self.repository.delete(record, force=force)

    async def on_delete_multi(
        self, ids: Sequence[Any], force: bool = False
    ) -> Sequence[ModelType]:
        """Execute core batch-record deletions in database."""
        return await self.repository.delete_multi(ids, force=force)

    async def on_restore(self, target: ModelType | Any) -> ModelType | None:
        """Execute core single-record restoration in database."""
        if not self.repository._supports_soft_delete():
            return None
        record = await self._resolve_target(target, include_deleted=True)
        if not record:
            return None
        return await self.repository.restore(record)

    async def on_restore_multi(self, ids: Sequence[Any]) -> Sequence[ModelType]:
        """Execute core batch-record restorations in database."""
        return await self.repository.restore_multi(ids)

    async def create(self, schema: BaseModel, **extra_data: Any) -> ModelType:
        """Orchestrate the creation and persistence of a new domain entity."""

        async def _op() -> ModelType:
            hook_data = await self.pre_create(schema) or {}
            combined_extra = {**hook_data, **extra_data}
            result = await self.on_create(schema, **combined_extra)
            await self.post_create(result)
            return result

        return await self._execute_write(_op)

    async def create_multi(
        self, schemas: list[BaseModel], refresh: bool = False
    ) -> Sequence[ModelType]:
        """Orchestrate the batch creation and persistence of multiple domain entities."""

        async def _op() -> Sequence[ModelType]:
            await self.pre_create_multi(schemas)
            result = await self.on_create_multi(schemas, refresh=refresh)
            await self.post_create_multi(result)
            return result

        return await self._execute_write(_op)

    async def update(
        self,
        target: ModelType | Any,
        schema: BaseModel,
        partial: bool = False,
        **extra_data: Any,
    ) -> ModelType:
        """Orchestrate modifications to an existing domain entity."""

        async def _op() -> ModelType:
            resolved_target: ModelType | Any = target
            if self.auto_resolve_target:
                resolved_target = await self._resolve_target(target)
                if not resolved_target:
                    raise EntityNotFound(message=f"{self.model.__name__} not found.")
            hook_data = await self.pre_update(resolved_target, schema, partial) or {}
            combined_extra = {**hook_data, **extra_data}
            result = await self.on_update(resolved_target, schema, partial, **combined_extra)
            if not result:
                raise EntityNotFound(message=f"{self.model.__name__} not found.")
            await self.post_update(result)
            return result

        return await self._execute_write(_op)

    async def update_multi(
        self,
        data: dict[ModelType | Any, BaseModel],
        partial: bool = False,
        refresh: bool = False,
    ) -> Sequence[ModelType]:
        """Orchestrate batch modifications to multiple existing domain entities."""

        async def _op() -> Sequence[ModelType]:
            await self.pre_update_multi(data, partial)
            result = await self.on_update_multi(data, partial, refresh=refresh)
            await self.post_update_multi(result)
            return result

        return await self._execute_write(_op)

    async def delete(self, target: ModelType | Any, force: bool = False) -> ModelType:
        """Orchestrate the deletion and cleanup of a single domain entity."""

        async def _op() -> ModelType:
            resolved_target: ModelType | Any = target
            if self.auto_resolve_target:
                resolved_target = await self._resolve_target(target, include_deleted=force)
                if not resolved_target:
                    raise EntityNotFound(message=f"{self.model.__name__} not found.")
            await self.pre_delete(resolved_target, force=force)
            result = await self.on_delete(resolved_target, force=force)
            if not result:
                raise EntityNotFound(message=f"{self.model.__name__} not found.")
            await self.post_delete(result, force=force)
            return result

        return await self._execute_write(_op)

    async def delete_multi(self, ids: Sequence[Any], force: bool = False) -> Sequence[ModelType]:
        """Orchestrate batch deletions of multiple database records."""

        async def _op() -> Sequence[ModelType]:
            await self.pre_delete_multi(ids, force=force)
            result = await self.on_delete_multi(ids, force=force)
            await self.post_delete_multi(result, force=force)
            return result

        return await self._execute_write(_op)

    async def restore(self, target: ModelType | Any) -> ModelType:
        """Orchestrate the restoration of a soft-deleted domain entity."""

        async def _op() -> ModelType:
            resolved_target: ModelType | Any = target
            if self.auto_resolve_target:
                if not self.repository._supports_soft_delete():
                    raise EntityNotFound(
                        message=f"{self.model.__name__} not found or not soft-deleted."
                    )
                resolved_target = await self._resolve_target(target, include_deleted=True)
                if not resolved_target:
                    raise EntityNotFound(
                        message=f"{self.model.__name__} not found or not soft-deleted."
                    )
            await self.pre_restore(resolved_target)
            result = await self.on_restore(resolved_target)
            if not result:
                raise EntityNotFound(
                    message=f"{self.model.__name__} not found or not soft-deleted."
                )
            await self.post_restore(result)
            return result

        return await self._execute_write(_op)

    async def restore_multi(self, ids: Sequence[Any]) -> Sequence[ModelType]:
        """Orchestrate batch restorations of multiple soft-deleted database records."""

        async def _op() -> Sequence[ModelType]:
            await self.pre_restore_multi(ids)
            result = await self.on_restore_multi(ids)
            await self.post_restore_multi(result)
            return result

        return await self._execute_write(_op)


class SearchServiceMixin(AbstractService[ModelType]):
    """Mixin implementing dynamic, policy-validated search operations."""

    async def pre_search(self, search_in: SearchRequest) -> None:
        """Hook triggered prior to dynamic search query compilation."""
        pass

    async def post_search(self, models: Sequence[ModelType]) -> None:
        """Hook triggered after processing dynamic search queries."""
        pass

    async def on_search(
        self,
        search_in: SearchRequest,
        pagination: Any = None,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Any:
        """Execute core search queries in database."""
        return await self.repository.search(
            search_in, pagination=pagination, fields=fields, options=options
        )

    async def search(
        self,
        search_in: SearchRequest,
        pagination: Any = None,
        fields: list[Any] | None = None,
        options: list[ExecutableOption] | None = None,
    ) -> Any:
        """Build and execute dynamic filters, pre-loading patterns, and sorting paths.

        Args:
            search_in: The system-wide dynamic search request model.
            pagination: Pagination settings (cursor or offset models). Defaults to None.
            fields: Specific entity fields to selectively load. Defaults to None.
            options: Additional execution options. Defaults to None.

        Returns:
            A paginated wrapper envelope containing post-search processed records,
            or an unpaginated sequence of processed database model instances.
        """
        await self.pre_search(search_in)
        result = await self.on_search(
            search_in, pagination=pagination, fields=fields, options=options
        )
        if pagination is None:
            await self.post_search(result)
            return result
        await self.post_search(result.data)
        return result


class BaseService(
    Generic[ModelType],
    ReadServiceMixin[ModelType],
    WriteServiceMixin[ModelType],
    SearchServiceMixin[ModelType],
):
    """The default business service implementation."""

    def __init__(self, model: type[ModelType], repository: "BaseRepository") -> None:
        """Initialize the BaseService.

        Args:
            model: The declarative database model linked to this service.
            repository: The data persistence layer coordinating model access.
        """
        self.model = model
        self.repository = repository
