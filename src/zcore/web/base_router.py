"""Automated Web Router Scaffolding.

This module provides the generic `BaseRouter` interface, which scaffolds
standard security-aware CRUD, lookup, and schema introspection endpoints
(POST, GET, GET_ALL, SEARCH, LOOKUP, UPDATE, PATCH, DELETE, SCHEMA)
and integrates them with services, schemas, dependency requirements, and pagination handlers,
with clean declarative syntax, single and composite primary key auto-detection, optional
authentication, and weighted route specificity sorting.
"""

import contextlib
import inspect as py_inspect
import re
import types
import uuid
from collections.abc import Sequence
from enum import StrEnum
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Generic,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)

from fastapi import APIRouter, Depends, status
from fastapi.params import Depends as DependsClass
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy import inspect, select
from sqlalchemy.orm import joinedload, selectinload

from zcore.config import settings
from zcore.context.context import ctx
from zcore.db.search import SearchRequest
from zcore.db.utils import (
    coerce_column_value,
    get_orm_attr_key,
    get_valid_column_keys,
    register_model_aliases,
)
from zcore.exceptions.base import DuplicateEntity, EntityNotFound, ValidationError
from zcore.kernel.di import Injector
from zcore.security.dependencies import get_optional_user_stub
from zcore.security.permissions import HasScopes
from zcore.service.base import BaseService
from zcore.web.api_router import ZCoreAPIRoute
from zcore.web.response import ResponseWrapper

if TYPE_CHECKING:
    from zcore.db.pagination import BasePagination

CreateSchemaType = TypeVar("CreateSchemaType", bound=BaseModel)
UpdateSchemaType = TypeVar("UpdateSchemaType", bound=BaseModel)


class RouteKey(StrEnum):
    """Enumeration of standard HTTP endpoints managed by the scaffolded router."""

    POST = "POST"
    GET = "GET"
    GET_ALL = "GET_ALL"
    SEARCH = "SEARCH"
    LOOKUP = "LOOKUP"
    UPDATE = "UPDATE"
    PATCH = "PATCH"
    DELETE = "DELETE"
    SCHEMA = "SCHEMA"


class BaseRouter(Generic[CreateSchemaType, UpdateSchemaType]):
    """Declarative web router orchestrator.

    Automatically maps CRUD, lookup, and schema introspection operations to matching database
    model dependencies and handles dependency injections, schema validations, dynamic single
    and composite primary key route resolution, and hierarchical route ordering based on
    path specificity.

    Attributes:
        model: The database declarative model class.
        create_schema: Schema class for validating entity creations.
        update_schema: Schema class for validating entity updates.
        schema_out: Schema class representing responses.
        lookup_schema: Minimal schema class representing relational reference lookups.
        allowed_lookup_fields: Explicit whitelist of filterable/sortable fields for lookup queries.
        lookup_use_projection: Whether `/lookup` optimizes queries with `load_only` column
            projections derived from `lookup_schema`. Defaults to True.
        partition_keys: Optional explicit partition column keys for partitioned models.
        primary_pk: Optional explicit primary identifier column key for composite PK models.
        max_lookup_size: Maximum records threshold allowed in lookup responses.
        max_page_size: Maximum records threshold allowed across general list queries.
        default_page_size: Fallback record count when not specified in query requests.
        search_include_count: Whether search endpoint pagination executes a total count query.
        lookup_include_count: Whether lookup endpoint pagination executes a total count query.
        expose_restricted_meta: Whether `/_schema` includes resource-scoped restricted field names
            in response metadata. Defaults to True.
        service: Business service callable class.
        pk_type: Optional explicit primary key type or sequence of types. If None, auto-resolved
            from model metadata.
        prefix: Path prefix representing the route.
        schema_path: Sub-path reserved for resource schema introspection. Defaults to "/_schema".
        tags: Endpoint group classification tags.
        exclude: Explicit endpoints to bypass during route scaffolding.
        pagination_class: Pagination engine class to construct list queries.
        route_class: Custom routing processing class. Defaults to ZCoreAPIRoute.
    """

    model: type[Any]
    create_schema: type[CreateSchemaType] | type[BaseModel] | None = None
    update_schema: type[UpdateSchemaType] | type[BaseModel] | None = None
    schema_out: type[BaseModel] | None = None
    lookup_schema: type[BaseModel] | None = None
    allowed_lookup_fields: set[str] | None = None
    lookup_use_projection: bool = True
    partition_keys: set[str] | list[str] | tuple[str, ...] | None = None
    primary_pk: str | None = None
    max_lookup_size: int | None = None
    max_page_size: int | None = None
    default_page_size: int | None = None
    search_include_count: bool = True
    lookup_include_count: bool = False
    expose_restricted_meta: bool = True
    service: Any = None
    pk_type: type[Any] | tuple[type[Any], ...] | None = None

    prefix: str = ""
    schema_path: str = "/_schema"
    tags: list[str] | None = None
    exclude: set[RouteKey] | None = None
    pagination_class: type["BasePagination"] | None = None
    route_class: type[APIRoute] = ZCoreAPIRoute

    def __init__(self) -> None:
        """Initialize the BaseRouter.

        Performs fail-fast configuration checks, registers schema domain aliases on the bound
        model, registers configured CRUD endpoints, and binds auto-sorting hooks for subsequent
        custom routes.

        Raises:
            ValueError: If the required service parameter is not configured.
        """
        if not self.service:
            raise ValueError(f"Service class must be defined in '{self.__class__.__name__}'.")

        if getattr(self, "model", None) is not None:
            schema_aliases: list[str] = []
            for schema_cls in (
                self.create_schema,
                self.update_schema,
                self.schema_out,
                self.lookup_schema,
            ):
                model_alias = getattr(schema_cls, "__model__", None)
                if isinstance(model_alias, str) and model_alias.strip():
                    schema_aliases.append(model_alias)
            if schema_aliases:
                register_model_aliases(self.model, schema_aliases)

        self.router = APIRouter(
            prefix=self.prefix,
            tags=cast(Any, self.tags or []),
            route_class=self.route_class,
        )
        self.exclude = self.exclude or set()
        self._validate_schema_configurations()
        self._register_routes()
        self._bind_router_sorting_hooks()

    def _resolve_int_setting(self, configured: int | None, setting_name: str, fallback: int) -> int:
        """Resolve an integer pagination boundary from router overrides or active settings."""
        raw_val = (
            configured if configured is not None else getattr(settings, setting_name, fallback)
        )
        return int(raw_val) if raw_val is not None else fallback

    def _build_response_model(self, schema: type[BaseModel] | None, *, many: bool = False) -> Any:
        """Construct a ResponseWrapper generic response model cleanly for FastAPI routes."""
        if schema is None:
            return ResponseWrapper
        wrapper_cls: Any = ResponseWrapper
        list_cls: Any = list
        inner: Any = list_cls[schema] if many else schema
        return wrapper_cls[inner]

    def _bind_router_sorting_hooks(self) -> None:
        """Bind hooks to auto-sort routes whenever new endpoints are registered."""
        original_add_api_route = self.router.add_api_route
        original_add_route = self.router.add_route

        def wrapped_add_api_route(*args: Any, **kwargs: Any) -> Any:
            result = original_add_api_route(*args, **kwargs)
            self._sort_routes()
            return result

        def wrapped_add_route(*args: Any, **kwargs: Any) -> Any:
            result = original_add_route(*args, **kwargs)
            self._sort_routes()
            return result

        self.router.add_api_route = wrapped_add_api_route  # type: ignore[method-assign]
        self.router.add_route = wrapped_add_route  # type: ignore[method-assign]

    def _resolve_pk_type(self) -> type[Any]:
        """Resolve the primary key Python type for single primary key models.

        Returns:
            The resolved Python type class for the first primary key column.
        """
        explicit_pk_type = self.pk_type
        if explicit_pk_type is not None:
            if isinstance(explicit_pk_type, tuple):
                return explicit_pk_type[0]
            return explicit_pk_type

        if getattr(self, "model", None) is not None:
            try:
                mapper = inspect(self.model)
                if mapper.primary_key:
                    pk_col = mapper.primary_key[0]
                    python_type = getattr(pk_col.type, "python_type", None)
                    if python_type is not None:
                        return python_type
            except Exception:
                pass

        return uuid.UUID

    def _resolve_pk_specs(self) -> list[tuple[str, type[Any]]]:
        """Resolve ordered `(column_key, python_type)` pairs for all primary key columns.

        Returns:
            A list of tuples mapping each primary key ORM attribute key to its Python type.
        """
        explicit_pk_type = self.pk_type

        if getattr(self, "model", None) is not None:
            try:
                mapper = inspect(self.model)
                if mapper.primary_key:
                    specs: list[tuple[str, type[Any]]] = []
                    for idx, pk_col in enumerate(mapper.primary_key):
                        resolved_type: type[Any] | None = None
                        if isinstance(explicit_pk_type, tuple) and idx < len(explicit_pk_type):
                            resolved_type = explicit_pk_type[idx]
                        elif (
                            explicit_pk_type is not None
                            and not isinstance(explicit_pk_type, tuple)
                            and len(mapper.primary_key) == 1
                        ):
                            resolved_type = explicit_pk_type

                        if resolved_type is None:
                            try:
                                resolved_type = getattr(pk_col.type, "python_type", None)
                            except (NotImplementedError, AttributeError):
                                resolved_type = None

                        specs.append((get_orm_attr_key(mapper, pk_col), resolved_type or str))
                    return specs
            except Exception:
                pass

        if isinstance(explicit_pk_type, tuple):
            return [(f"pk_{i}", t) for i, t in enumerate(explicit_pk_type)]
        if explicit_pk_type is not None:
            return [("id", explicit_pk_type)]
        return [("id", uuid.UUID)]

    def _get_partition_keys(self) -> set[str]:
        """Resolve partition column keys from router config or PostgreSQL table options.

        Returns:
            A set of ORM attribute keys corresponding to table partition columns.
        """
        keys: set[str] = set(self.partition_keys) if self.partition_keys else set()
        if not getattr(self, "model", None):
            return keys

        try:
            mapper = inspect(self.model)
            table = getattr(self.model, "__table__", None)
            if table is None:
                return keys

            pg_opts = table.dialect_options.get("postgresql", {})
            partition_by = pg_opts.get("partition_by") if isinstance(pg_opts, dict) else None
            if isinstance(partition_by, str):
                match = re.search(r"\(([^)]+)\)", partition_by)
                if match:
                    col_name_to_key = {
                        col.name: get_orm_attr_key(mapper, col) for col in mapper.columns
                    }
                    valid_keys = get_valid_column_keys(mapper)
                    for raw_col in match.group(1).split(","):
                        cleaned = raw_col.strip().strip('"').strip("'")
                        if cleaned in col_name_to_key:
                            keys.add(col_name_to_key[cleaned])
                        elif cleaned in valid_keys:
                            keys.add(cleaned)
        except Exception:
            pass

        return keys

    def _choose_primary_pk_spec(
        self, pk_specs: list[tuple[str, type[Any]]], partition_keys: set[str]
    ) -> tuple[str, type[Any]]:
        """Select the primary identifier PK column for single-segment routes on composite models.

        Args:
            pk_specs: Ordered primary key `(key, type)` pairs.
            partition_keys: Detected or declared partition column keys.

        Returns:
            The selected `(key, type)` primary identifier pair.

        Raises:
            ValueError: If `self.primary_pk` is specified but does not exist in `pk_specs`.
        """
        if self.primary_pk:
            for spec in pk_specs:
                if spec[0] == self.primary_pk:
                    return spec
            raise ValueError(
                f"Configured primary_pk '{self.primary_pk}' is not a primary key on '{self.model.__name__}'."
            )

        if len(pk_specs) == 1:
            return pk_specs[0]

        non_partition_specs = [spec for spec in pk_specs if spec[0] not in partition_keys]
        for spec in non_partition_specs:
            if spec[0] == "id":
                return spec
        if non_partition_specs:
            return non_partition_specs[0]

        for spec in pk_specs:
            if spec[0] == "id":
                return spec
        return pk_specs[-1]

    def _format_pk_segment(self, name: str, pk_type: type[Any]) -> str:
        """Format a single Starlette path parameter segment for a primary key column.

        Args:
            name: The ORM attribute key name for the parameter.
            pk_type: The Python type of the primary key column.

        Returns:
            A path segment string with Starlette type converters when applicable.
        """
        if pk_type is int:
            return f"{{{name}:int}}"
        if pk_type is uuid.UUID:
            return f"{{{name}:uuid}}"
        return f"{{{name}}}"

    def _get_pk_path(self, pk_type_or_specs: type[Any] | list[tuple[str, type[Any]]]) -> str:
        """Construct the URL path segment(s) matching single or composite primary keys.

        Args:
            pk_type_or_specs: Either a single Python type (legacy) or a list of
                `(key, type)` specifications.

        Returns:
            The formatted route path string.
        """
        if isinstance(pk_type_or_specs, list):
            return "/" + "/".join(
                self._format_pk_segment(name, pk_type) for name, pk_type in pk_type_or_specs
            )
        return "/" + self._format_pk_segment("id", pk_type_or_specs)

    def _is_full_pk(self, target: Any) -> bool:
        """Determine whether a target identifier supplies all primary key components.

        Args:
            target: Scalar identifier, tuple, model instance, or mapping of PK fields.

        Returns:
            True if all primary key components are present and non-None, False otherwise.
        """
        pk_specs = self._resolve_pk_specs()
        if len(pk_specs) == 1:
            return True
        if isinstance(target, dict):
            return all(key in target and target[key] is not None for key, _ in pk_specs)
        if isinstance(target, (tuple, list)):
            return len(target) == len(pk_specs)
        return bool(getattr(self, "model", None) is not None and isinstance(target, self.model))

    def _validate_schema_configurations(self) -> None:
        """Perform validation checks on configured route schema definitions.

        Raises:
            ValueError: If an active endpoint lacks required schema configurations.
        """
        excluded = self.exclude or set()
        if RouteKey.POST not in excluded and self.create_schema is None:
            raise ValueError(
                f"POST route is enabled in '{self.__class__.__name__}', but 'create_schema' is None."
            )
        if (
            RouteKey.UPDATE not in excluded or RouteKey.PATCH not in excluded
        ) and self.update_schema is None:
            raise ValueError(
                f"UPDATE/PATCH route is enabled in '{self.__class__.__name__}', but 'update_schema' is None."
            )

        if not getattr(self, "model", None):
            active_standard_routes = set(RouteKey) - excluded
            if active_standard_routes:
                raise ValueError(
                    f"Model class must be defined in '{self.__class__.__name__}' to resolve route actions."
                )

    def _normalize_dependencies(self, raw_deps: list[Any] | Any) -> list[DependsClass]:
        """Normalize raw classes or parameters into FastAPI Depends structures.

        Args:
            raw_deps: Single dependencies or lists of security dependencies.

        Returns:
            A list containing standardized Depends wrappers.
        """
        if raw_deps is None:
            return []

        deps_list = raw_deps if isinstance(raw_deps, list) else [raw_deps]
        normalized: list[DependsClass] = []

        for dep in deps_list:
            if isinstance(dep, DependsClass):
                normalized.append(dep)
            else:
                normalized.append(Depends(dep))

        return normalized

    def get_route_action(self, route_key: RouteKey) -> str:
        """Retrieve the database/permission action name for a given route key.

        Args:
            route_key: The target operational key.

        Returns:
            The calculated permission action identifier string, or an empty string.
        """
        if not self.model:
            raise ValueError(
                f"Model class must be defined in {self.__class__.__name__} to resolve route actions."
            )

        action_map = {
            RouteKey.POST: self.model.actions().CREATE,
            RouteKey.GET: self.model.actions().VIEW,
            RouteKey.GET_ALL: self.model.actions().LISTVIEW,
            RouteKey.SEARCH: self.model.actions().LISTVIEW,
            RouteKey.LOOKUP: self.model.actions().LOOKUP,
            RouteKey.UPDATE: self.model.actions().UPDATE,
            RouteKey.PATCH: self.model.actions().UPDATE,
            RouteKey.DELETE: self.model.actions().DELETE,
        }
        return action_map.get(route_key, "")

    def get_route_dependencies(self, route_key: RouteKey, action: str) -> list[Any]:
        """Generate route dependencies supporting mandatory or optional authorization.

        Args:
            route_key: The target operational route key.
            action: The computed database/permission action identifier.

        Returns:
            A list of dependencies.
        """
        if route_key == RouteKey.SCHEMA:
            return [get_optional_user_stub]

        if not action:
            return []
        return [HasScopes(action)]

    def _get_route_dependencies(self, route_key: RouteKey) -> list[DependsClass]:
        """Internal helper to resolve and normalize route dependencies.

        Args:
            route_key: The target operational route key.

        Returns:
            A normalized list of FastAPI dependency parameters.
        """
        try:
            action = self.get_route_action(route_key)
        except (ValueError, AttributeError):
            action = ""

        dependencies = self.get_route_dependencies(route_key, action)
        return self._normalize_dependencies(dependencies)

    @classmethod
    def _unwrap_pydantic_models(cls, annotation: Any) -> list[type[BaseModel]]:
        """Extract nested Pydantic BaseModel subclasses from type annotations.

        Args:
            annotation: Field annotation which may be wrapped in Annotated, Union, or containers.

        Returns:
            A list of extracted Pydantic BaseModel subclasses.
        """
        if annotation is None:
            return []

        if py_inspect.isclass(annotation) and issubclass(annotation, BaseModel):
            return [annotation]

        origin = get_origin(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            return cls._unwrap_pydantic_models(args[0]) if args else []

        is_union = origin is Union or origin is types.UnionType
        if is_union or origin in (list, set, tuple, Sequence, frozenset):
            models: list[type[BaseModel]] = []
            for arg in get_args(annotation):
                if arg is not type(None):
                    models.extend(cls._unwrap_pydantic_models(arg))
            return models

        return []

    @classmethod
    def _extract_schema_field_paths(
        cls,
        schema_cls: type[BaseModel],
        prefix: str = "",
        visited: set[type[BaseModel]] | None = None,
    ) -> set[str]:
        """Recursively collect declared field and nested dot-path names from a schema.

        Args:
            schema_cls: The Pydantic model class to inspect.
            prefix: Accumulated parent path prefix for nested models.
            visited: Cycle-prevention set of already visited model classes.

        Returns:
            A set of field and dot-path names declared on the schema.
        """
        visited_set = visited or set()
        if schema_cls in visited_set:
            return set()
        next_visited = visited_set | {schema_cls}

        paths: set[str] = set()
        model_fields = getattr(schema_cls, "model_fields", {})
        for field_name, field_info in model_fields.items():
            full_path = f"{prefix}.{field_name}" if prefix else field_name
            paths.add(full_path)
            for nested in cls._unwrap_pydantic_models(field_info.annotation):
                paths.update(cls._extract_schema_field_paths(nested, full_path, next_visited))
        return paths

    def _get_effective_lookup_fields(self) -> set[str]:
        """Resolve the effective whitelist of filterable and sortable fields for lookup queries.

        When `allowed_lookup_fields` is not explicitly configured, derives paths from
        `lookup_schema` and includes model primary key and partition keys to preserve
        PostgreSQL partition pruning.

        Returns:
            A set of allowed field names and dot-paths.
        """
        if self.allowed_lookup_fields is not None:
            return set(self.allowed_lookup_fields)

        allowed: set[str] = set()
        if self.lookup_schema is not None and hasattr(self.lookup_schema, "model_fields"):
            allowed.update(self._extract_schema_field_paths(self.lookup_schema))

        if getattr(self, "model", None) is not None:
            try:
                mapper = inspect(self.model)
                allowed.update(get_orm_attr_key(mapper, col) for col in mapper.primary_key)
            except Exception:
                pass
            allowed.update(self._get_partition_keys())

        return allowed

    def _resolve_lookup_projections(self) -> tuple[list[Any] | None, list[Any] | None]:
        """Resolve database columns and relationship loader strategies required by the lookup schema.

        Returns:
            A tuple containing the list of column attributes to load and executable loader options.
        """
        if not self.lookup_schema or not self.model:
            return None, None

        schema_fields = (
            set(self.lookup_schema.model_fields.keys())
            if hasattr(self.lookup_schema, "model_fields")
            else set()
        )
        if not schema_fields:
            return None, None

        try:
            mapper = inspect(self.model)
        except Exception:
            return None, None

        column_keys = get_valid_column_keys(mapper)
        relationship_map = {rel.key: rel for rel in mapper.relationships}

        load_columns: list[Any] = []
        seen_column_keys: set[str] = set()
        for pk_col in mapper.primary_key:
            pk_key = get_orm_attr_key(mapper, pk_col)
            pk_attr = getattr(self.model, pk_key, None)
            if pk_attr is not None and pk_key not in seen_column_keys:
                load_columns.append(pk_attr)
                seen_column_keys.add(pk_key)

        loader_options: list[Any] = []

        for field_name in schema_fields:
            if field_name in column_keys:
                col_attr = getattr(self.model, field_name, None)
                if col_attr is not None and field_name not in seen_column_keys:
                    load_columns.append(col_attr)
                    seen_column_keys.add(field_name)
            elif field_name in relationship_map:
                rel = relationship_map[field_name]
                rel_attr = getattr(self.model, field_name, None)
                if rel_attr is not None:
                    loader_options.append(
                        selectinload(rel_attr) if rel.uselist else joinedload(rel_attr)
                    )

        return (
            load_columns if load_columns else None,
            loader_options if loader_options else None,
        )

    def _validate_lookup_request(self, search_in: SearchRequest, allowed_fields: set[str]) -> None:
        """Validate that lookup filters, sorts, and includes conform to allowed fields.

        Args:
            search_in: Client-supplied SearchRequest.
            allowed_fields: Whitelist of allowed field names and dot-paths.

        Raises:
            ValidationError: If an unapproved field or relation is targeted by filters,
                sorting rules, or relation includes.
        """

        def _is_allowed(path: str) -> bool:
            return path in allowed_fields

        def _check_filters(items: list[Any] | None) -> None:
            for f in items or []:
                if f.field and not _is_allowed(f.field):
                    raise ValidationError(
                        message=f"Field '{f.field}' is not permitted in lookup queries."
                    )
                if f.fields:
                    for fp in f.fields:
                        if not _is_allowed(fp):
                            raise ValidationError(
                                message=f"Field '{fp}' is not permitted in lookup queries."
                            )
                if f.items:
                    _check_filters(f.items)

        _check_filters(search_in.filters)

        if search_in.sort:
            for s in search_in.sort:
                if not _is_allowed(s.field):
                    raise ValidationError(
                        message=f"Sort field '{s.field}' is not permitted in lookup queries."
                    )

        if search_in.include:
            for inc in search_in.include:
                if not _is_allowed(inc):
                    raise ValidationError(
                        message=f"Include relation '{inc}' is not permitted in lookup queries."
                    )

    def sort_routes(self) -> None:
        """Sort routes using hierarchical specificity scoring to avoid path shadowing."""
        self._sort_routes()

    def _sort_routes(self) -> None:
        """Sort routes using hierarchical specificity scoring to avoid path shadowing."""

        def _route_specificity_key(route: Any) -> tuple[int, int, list[int], int]:
            path = getattr(route, "path", "")
            segments = [seg for seg in path.strip("/").split("/") if seg]

            segment_scores: list[int] = []
            for seg in segments:
                if seg.startswith("{") and seg.endswith("}"):
                    if ":path}" in seg:
                        segment_scores.append(2)
                    else:
                        segment_scores.append(1)
                else:
                    segment_scores.append(0)

            has_dynamic = 1 if any(s > 0 for s in segment_scores) else 0
            total_dynamic = sum(segment_scores)
            return (has_dynamic, total_dynamic, segment_scores, -len(segments))

        self.router.routes.sort(key=_route_specificity_key)

    def register_custom_routes(self) -> None:
        """Hook for subclasses to register custom domain endpoints before initial route sorting."""
        pass

    def _make_pk_parameters(
        self,
        pk_specs: list[tuple[str, type[Any]]],
        *,
        optional_specs: list[tuple[str, type[Any]]] | None = None,
    ) -> tuple[list[py_inspect.Parameter], list[py_inspect.Parameter]]:
        """Construct inspect.Parameter lists for path and optional query PK arguments.

        Args:
            pk_specs: Required path primary key specifications.
            optional_specs: Optional query primary key specifications for partition keys.

        Returns:
            Tuple of `(positional_path_params, optional_query_params)`.
        """
        path_params = [
            py_inspect.Parameter(
                name=name,
                kind=py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=pk_type,
            )
            for name, pk_type in pk_specs
        ]
        query_params = [
            py_inspect.Parameter(
                name=name,
                kind=py_inspect.Parameter.KEYWORD_ONLY,
                default=None,
                annotation=pk_type | None,
            )
            for name, pk_type in (optional_specs or [])
        ]
        return path_params, query_params

    def _extract_target_from_kwargs(
        self,
        kwargs: dict[str, Any],
        pk_specs: list[tuple[str, type[Any]]],
        optional_specs: list[tuple[str, type[Any]]] | None = None,
    ) -> Any:
        """Build a scalar or dict primary key target from bound endpoint keyword arguments.

        Args:
            kwargs: Captured route path and query arguments.
            pk_specs: Primary path parameter specifications.
            optional_specs: Optional query parameter specifications.

        Returns:
            Scalar key for single PK models, or dictionary of provided PK components
            for composite PK models.
        """
        if len(pk_specs) == 1 and not optional_specs:
            return kwargs[pk_specs[0][0]]

        target: dict[str, Any] = {}
        for name, _ in pk_specs:
            if name in kwargs and kwargs[name] is not None:
                target[name] = kwargs[name]
        for name, _ in optional_specs or []:
            if name in kwargs and kwargs[name] is not None:
                target[name] = kwargs[name]
        return target

    def _register_single_record_routes(
        self,
        *,
        path_specs: list[tuple[str, type[Any]]],
        query_specs: list[tuple[str, type[Any]]] | None,
        service_dependency: Any,
        name_suffix: str = "",
    ) -> None:
        """Register GET, PUT, PATCH, and DELETE routes for a specific PK path pattern.

        Args:
            path_specs: Ordered primary key specifications mapped into the URL path.
            query_specs: Remaining primary key specifications exposed as optional query params.
            service_dependency: FastAPI Depends wrapper resolving the domain service.
            name_suffix: Unique suffix appended to endpoint function names for OpenAPI safety.
        """
        excluded = self.exclude or set()
        pk_path = self._get_pk_path(path_specs)
        path_params, query_params = self._make_pk_parameters(path_specs, optional_specs=query_specs)
        single_response_model = self._build_response_model(self.schema_out)

        if RouteKey.GET not in excluded:

            async def _get_endpoint(
                service_inst: BaseService = service_dependency,
                **kwargs: Any,
            ) -> ResponseWrapper:
                target = self._extract_target_from_kwargs(kwargs, path_specs, query_specs)
                return await self.get_endpoint(target, service_inst)

            _get_endpoint.__name__ = f"_get_endpoint{name_suffix}"
            _get_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                parameters=[
                    *path_params,
                    *query_params,
                    py_inspect.Parameter(
                        name="service_inst",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=service_dependency,
                        annotation=BaseService,
                    ),
                ],
                return_annotation=ResponseWrapper,
            )

            self.router.add_api_route(
                path=pk_path,
                endpoint=_get_endpoint,
                methods=["GET"],
                dependencies=self._get_route_dependencies(RouteKey.GET),
                status_code=status.HTTP_200_OK,
                response_model=single_response_model,
                openapi_extra={"action": "view"},
            )

        if RouteKey.UPDATE not in excluded:
            u_schema = self.update_schema

            async def _update_endpoint(
                data_in: Any,
                service_inst: BaseService = service_dependency,
                **kwargs: Any,
            ) -> ResponseWrapper:
                target = self._extract_target_from_kwargs(kwargs, path_specs, query_specs)
                return await self.update_endpoint(target, data_in, service_inst)

            _update_endpoint.__name__ = f"_update_endpoint{name_suffix}"
            _update_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                parameters=[
                    *path_params,
                    py_inspect.Parameter(
                        name="data_in",
                        kind=py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=u_schema,
                    ),
                    *query_params,
                    py_inspect.Parameter(
                        name="service_inst",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=service_dependency,
                        annotation=BaseService,
                    ),
                ],
                return_annotation=ResponseWrapper,
            )

            self.router.add_api_route(
                path=pk_path,
                endpoint=_update_endpoint,
                methods=["PUT"],
                dependencies=self._get_route_dependencies(RouteKey.UPDATE),
                status_code=status.HTTP_200_OK,
                response_model=single_response_model,
                openapi_extra={"action": "update"},
            )

        if RouteKey.PATCH not in excluded:
            u_schema = self.update_schema

            async def _patch_endpoint(
                data_in: Any,
                service_inst: BaseService = service_dependency,
                **kwargs: Any,
            ) -> ResponseWrapper:
                target = self._extract_target_from_kwargs(kwargs, path_specs, query_specs)
                return await self.patch_endpoint(target, data_in, service_inst)

            _patch_endpoint.__name__ = f"_patch_endpoint{name_suffix}"
            _patch_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                parameters=[
                    *path_params,
                    py_inspect.Parameter(
                        name="data_in",
                        kind=py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=u_schema,
                    ),
                    *query_params,
                    py_inspect.Parameter(
                        name="service_inst",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=service_dependency,
                        annotation=BaseService,
                    ),
                ],
                return_annotation=ResponseWrapper,
            )

            self.router.add_api_route(
                path=pk_path,
                endpoint=_patch_endpoint,
                methods=["PATCH"],
                dependencies=self._get_route_dependencies(RouteKey.PATCH),
                status_code=status.HTTP_200_OK,
                response_model=single_response_model,
                openapi_extra={"action": "update"},
            )

        if RouteKey.DELETE not in excluded:

            async def _delete_endpoint(
                force: bool = False,
                service_inst: BaseService = service_dependency,
                **kwargs: Any,
            ) -> ResponseWrapper:
                target = self._extract_target_from_kwargs(kwargs, path_specs, query_specs)
                return await self.delete_endpoint(target, service_inst, force=force)

            _delete_endpoint.__name__ = f"_delete_endpoint{name_suffix}"
            _delete_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                parameters=[
                    *path_params,
                    *query_params,
                    py_inspect.Parameter(
                        name="force",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=False,
                        annotation=bool,
                    ),
                    py_inspect.Parameter(
                        name="service_inst",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=service_dependency,
                        annotation=BaseService,
                    ),
                ],
                return_annotation=ResponseWrapper,
            )

            self.router.add_api_route(
                path=pk_path,
                endpoint=_delete_endpoint,
                methods=["DELETE"],
                dependencies=self._get_route_dependencies(RouteKey.DELETE),
                status_code=status.HTTP_200_OK,
                response_model=ResponseWrapper,
                openapi_extra={"action": "delete"},
            )

    def _register_routes(self) -> None:
        """Dynamically generate and bind endpoints to the APIRouter."""
        excluded = self.exclude or set()
        service_callable = self.service
        service_dependency = Depends(Injector(service_callable))
        pk_specs = self._resolve_pk_specs()
        partition_keys = self._get_partition_keys()
        single_response_model = self._build_response_model(self.schema_out)
        list_response_model = self._build_response_model(self.schema_out, many=True)

        if RouteKey.SCHEMA not in excluded:

            async def _schema_endpoint(
                action: str | None = None,
            ) -> ResponseWrapper:
                return await self.schema_endpoint(action)

            self.router.add_api_route(
                path=self.schema_path,
                endpoint=_schema_endpoint,
                methods=["GET"],
                dependencies=self._get_route_dependencies(RouteKey.SCHEMA),
                status_code=status.HTTP_200_OK,
                response_model=ResponseWrapper,
            )

        if RouteKey.POST not in excluded:
            c_schema = self.create_schema

            async def _create_endpoint(
                data_in: Any,
                service_inst: BaseService = service_dependency,
            ) -> ResponseWrapper:
                return await self.create_endpoint(data_in, service_inst)

            _create_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                parameters=[
                    py_inspect.Parameter(
                        name="data_in",
                        kind=py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=c_schema,
                    ),
                    py_inspect.Parameter(
                        name="service_inst",
                        kind=py_inspect.Parameter.KEYWORD_ONLY,
                        default=service_dependency,
                        annotation=BaseService,
                    ),
                ],
                return_annotation=ResponseWrapper,
            )

            self.router.add_api_route(
                path="/",
                endpoint=_create_endpoint,
                methods=["POST"],
                dependencies=self._get_route_dependencies(RouteKey.POST),
                status_code=status.HTTP_201_CREATED,
                response_model=single_response_model,
                openapi_extra={"action": "create"},
            )

        if len(pk_specs) == 1:
            self._register_single_record_routes(
                path_specs=pk_specs,
                query_specs=None,
                service_dependency=service_dependency,
            )
        else:
            primary_spec = self._choose_primary_pk_spec(pk_specs, partition_keys)
            secondary_specs = [spec for spec in pk_specs if spec[0] != primary_spec[0]]
            self._register_single_record_routes(
                path_specs=[primary_spec],
                query_specs=secondary_specs,
                service_dependency=service_dependency,
            )
            self._register_single_record_routes(
                path_specs=pk_specs,
                query_specs=None,
                service_dependency=service_dependency,
                name_suffix="_composite",
            )

        if RouteKey.GET_ALL not in excluded:
            get_all_handler: Any
            if self.pagination_class:
                params_class = self.pagination_class.params_class

                async def _get_all_paginated_endpoint(
                    params: Any = Depends(),
                    service_inst: BaseService = service_dependency,
                ) -> ResponseWrapper:
                    return await self.get_all_endpoint(service_inst, params)

                _get_all_paginated_endpoint.__name__ = "_get_all_endpoint"
                _get_all_paginated_endpoint.__signature__ = py_inspect.Signature(  # type: ignore[attr-defined]
                    parameters=[
                        py_inspect.Parameter(
                            name="params",
                            kind=py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            default=Depends(),
                            annotation=params_class,
                        ),
                        py_inspect.Parameter(
                            name="service_inst",
                            kind=py_inspect.Parameter.KEYWORD_ONLY,
                            default=service_dependency,
                            annotation=BaseService,
                        ),
                    ],
                    return_annotation=ResponseWrapper,
                )
                get_all_handler = _get_all_paginated_endpoint
            else:

                async def _get_all_plain_endpoint(
                    service_inst: BaseService = service_dependency,
                ) -> ResponseWrapper:
                    return await self.get_all_endpoint(service_inst)

                _get_all_plain_endpoint.__name__ = "_get_all_endpoint"
                get_all_handler = _get_all_plain_endpoint

            self.router.add_api_route(
                path="/",
                endpoint=get_all_handler,
                methods=["GET"],
                dependencies=self._get_route_dependencies(RouteKey.GET_ALL),
                status_code=status.HTTP_200_OK,
                response_model=list_response_model,
                openapi_extra={"action": "listview"},
            )

        if RouteKey.SEARCH not in excluded:

            async def _search_endpoint(
                search_in: SearchRequest,
                service_inst: BaseService = service_dependency,
            ) -> ResponseWrapper:
                return await self.search_endpoint(search_in, service_inst)

            self.router.add_api_route(
                path="/search",
                endpoint=_search_endpoint,
                methods=["POST"],
                dependencies=self._get_route_dependencies(RouteKey.SEARCH),
                status_code=status.HTTP_200_OK,
                response_model=list_response_model,
                openapi_extra={"action": "listview"},
            )

        if RouteKey.LOOKUP not in excluded and self.lookup_schema is not None:

            async def _lookup_endpoint(
                search_in: SearchRequest,
                service_inst: BaseService = service_dependency,
            ) -> ResponseWrapper:
                return await self.lookup_endpoint(search_in, service_inst)

            self.router.add_api_route(
                path="/lookup",
                endpoint=_lookup_endpoint,
                methods=["POST"],
                dependencies=self._get_route_dependencies(RouteKey.LOOKUP),
                status_code=status.HTTP_200_OK,
                response_model=self._build_response_model(self.lookup_schema, many=True),
                openapi_extra={"action": "lookup"},
            )

        self.register_custom_routes()
        self._sort_routes()

    def _get_resource_restricted_fields(self) -> list[str]:
        """Filter active context restrictions to paths relevant to this router's resource."""
        restricted = ctx.restricted_fields
        if not restricted:
            return []

        prefixes: set[str] = set()
        field_names: set[str] = set()

        if getattr(self, "model", None) is not None:
            for attr in ("__tablename__", "__name__", "__model__"):
                val = getattr(self.model, attr, None)
                if isinstance(val, str) and val:
                    prefixes.add(val.lower())
            with contextlib.suppress(Exception):
                field_names.update(k.lower() for k in get_valid_column_keys(inspect(self.model)))

        for schema_cls in (
            self.create_schema,
            self.update_schema,
            self.schema_out,
            self.lookup_schema,
        ):
            if schema_cls is None:
                continue
            model_alias = getattr(schema_cls, "__model__", None)
            if isinstance(model_alias, str) and model_alias.strip():
                prefixes.add(model_alias.strip().lower())
            field_names.update(k.lower() for k in getattr(schema_cls, "model_fields", {}))

        matched: list[str] = []
        for entry in restricted:
            low = entry.lower()
            head = low.split(".", 1)[0]
            if head in prefixes or ("." not in low and head in field_names):
                matched.append(entry)
        return matched

    async def schema_endpoint(self, action: str | None = None) -> ResponseWrapper:
        """Resolve dynamic model JSON schemas pruned according to active security context.

        Args:
            action: Specific action schema identifier ('create', 'update', 'view', 'lookup').
                If omitted, returns all available schemas for this resource.

        Returns:
            ResponseWrapper containing the resolved schema or schema mapping.

        Raises:
            ValidationError: If an invalid action or unconfigured schema is requested.
        """
        schemas: dict[str, type[BaseModel] | None] = {
            "create": self.create_schema,
            "update": self.update_schema,
            "view": self.schema_out,
            "lookup": self.lookup_schema,
        }

        if action:
            normalized_action = action.lower().strip()
            if normalized_action not in schemas:
                allowed = ", ".join(sorted(schemas.keys()))
                raise ValidationError(
                    message=f"Invalid schema action '{action}'. Allowed actions are: {allowed}"
                )

            target_schema = schemas[normalized_action]
            if target_schema is None:
                raise ValidationError(
                    message=f"No schema configured for action '{action}' on {self.__class__.__name__}."
                )

            with ctx.scope(action=normalized_action):
                schema_data = target_schema.model_json_schema()
                was_pruned = bool(ctx.get("_schema_pruned"))

            if was_pruned:
                ctx.set("_schema_pruned", True)

            meta: dict[str, Any] = {"action": normalized_action}
            if self.expose_restricted_meta:
                meta["restricted_fields"] = self._get_resource_restricted_fields()

            return ResponseWrapper(data=schema_data, meta=meta)

        resolved_schemas: dict[str, Any] = {}
        was_pruned = False
        for act_name, schema_cls in schemas.items():
            if schema_cls is not None:
                with ctx.scope(action=act_name):
                    resolved_schemas[act_name] = schema_cls.model_json_schema()
                    was_pruned = was_pruned or bool(ctx.get("_schema_pruned"))

        if was_pruned:
            ctx.set("_schema_pruned", True)

        meta = (
            {"restricted_fields": self._get_resource_restricted_fields()}
            if self.expose_restricted_meta
            else {}
        )

        return ResponseWrapper(
            data=resolved_schemas,
            meta=meta or None,
        )

    async def _resolve_partial_pk_record(
        self,
        pk_filters: dict[str, Any],
        service: BaseService,
        *,
        include_deleted: bool = False,
        apply_post_get: bool = False,
    ) -> Any:
        """Resolve a unique record via partial primary key filters when partition keys are omitted.

        Fetches up to two matching rows to detect ambiguity and prevent arbitrary updates or
        deletions when multiple records share the partial primary key.

        Args:
            pk_filters: Mapping of provided primary key columns to raw or coerced values.
            service: Active business service instance.
            include_deleted: If True, bypasses soft-delete scoping during lookup.
            apply_post_get: If True and `include_deleted` is False, invokes `service.post_get`
                on the resolved record. Defaults to False.

        Returns:
            The uniquely resolved database model instance.

        Raises:
            EntityNotFound: If no matching record exists.
            DuplicateEntity: If multiple records match the partial primary key.
            ValidationError: If any filter value fails column type coercion.
        """
        coerced_filters = {
            k: coerce_column_value(getattr(self.model, k), v) if hasattr(self.model, k) else v
            for k, v in pk_filters.items()
        }
        base_query = select(self.model) if include_deleted else service.repository._get_base_query()
        query = base_query.filter_by(**coerced_filters).limit(2)
        result = await service.repository.db.execute(query)
        records = list(result.unique().scalars().all())
        if not records:
            raise EntityNotFound(message=f"{self.model.__name__} not found.")
        if len(records) > 1:
            raise DuplicateEntity(
                message=(
                    f"Multiple {self.model.__name__} records match partial primary key {pk_filters}. "
                    "Provide the complete composite primary key."
                )
            )
        record = records[0]
        if apply_post_get and not include_deleted:
            return await service.post_get(record)
        return record

    def _build_search_pagination(
        self,
        search_in: SearchRequest,
        *,
        default_size: int,
        max_size: int,
        include_count: bool,
    ) -> Any:
        """Build pagination parameters from router configuration and search input.

        Args:
            search_in: Validated SearchRequest payload.
            default_size: Effective default page size fallback.
            max_size: Effective maximum page size cap.
            include_count: Whether page-number pagination executes a total count query.

        Returns:
            Configured pagination parameters instance with `_max_size` bound.
        """
        from zcore.db.pagination import CursorParams, PageNumberParams

        raw_size = search_in.size if search_in.size is not None else default_size
        effective_size = min(max(raw_size, 1), max_size)
        params_cls = getattr(self.pagination_class, "params_class", None)

        if params_cls is CursorParams:
            sort_field = search_in.sort[0].field if search_in.sort else None
            sort_order = search_in.sort[0].order if search_in.sort else None
            pagination: Any = CursorParams(
                cursor=search_in.cursor,
                size=effective_size,
                cursor_field=sort_field,
                order=sort_order,
            )
        elif params_cls is not None and params_cls is not PageNumberParams:
            payload = {
                k: v
                for k, v in search_in.model_dump().items()
                if k in getattr(params_cls, "model_fields", {})
            }
            payload["size"] = effective_size
            pagination = params_cls.model_validate(payload)
        else:
            pagination = PageNumberParams(
                page=search_in.page,
                size=effective_size,
                include_count=include_count,
            )

        pagination._max_size = max_size
        return pagination

    async def create_endpoint(self, data_in: Any, service: BaseService) -> ResponseWrapper:
        """Execute the POST creation transaction.

        Args:
            data_in: Validated input schema containing creation properties.
            service: Active business service instance.

        Returns:
            The created entity wrapped in a ResponseWrapper.
        """
        data = await service.create(data_in)
        return ResponseWrapper(data=data)

    async def get_endpoint(self, id: Any, service: BaseService) -> ResponseWrapper:
        """Execute a single-record query lookup supporting single, composite, and partial PKs.

        Args:
            id: Scalar key, composite key dictionary, or partial key mapping.
            service: Active business service instance.

        Returns:
            The resolved model record wrapped in a ResponseWrapper.
        """
        if self._is_full_pk(id):
            data = await service.get_by_pk(id)
        else:
            data = await self._resolve_partial_pk_record(id, service, apply_post_get=True)
        return ResponseWrapper(data=data)

    async def get_all_endpoint(
        self, service: BaseService, pagination: Any = None
    ) -> ResponseWrapper:
        """Execute batch query listings, applying optional page boundaries.

        Args:
            service: Active business service instance.
            pagination: Optional offset or keyset cursor parameters. Defaults to None.

        Returns:
            The list of resolved model records wrapped in a ResponseWrapper.
        """
        from zcore.db.pagination import PaginatedResult

        if pagination is not None:
            default_size = self._resolve_int_setting(
                self.default_page_size, "PAGINATION_DEFAULT_SIZE", 20
            )
            max_size = self._resolve_int_setting(self.max_page_size, "PAGINATION_MAX_SIZE", 100)
            raw_size = getattr(pagination, "size", None)
            size_val = int(raw_size) if raw_size is not None else default_size
            effective_size = min(max(size_val, 1), max_size)
            pagination.size = effective_size
            pagination._max_size = max_size

        result = await service.get_list(pagination=pagination)
        if isinstance(result, PaginatedResult):
            return ResponseWrapper(data=result.data, meta=result.meta)
        return ResponseWrapper(data=result)

    async def search_endpoint(
        self, search_in: SearchRequest, service: BaseService
    ) -> ResponseWrapper:
        """Execute dynamic filter searches, applying mapped page limits.

        Args:
            search_in: Target filtering limits request parameters.
            service: Active business service instance.

        Returns:
            The matching model records wrapped in a ResponseWrapper.
        """
        from zcore.db.pagination import PaginatedResult

        default_size = self._resolve_int_setting(
            self.default_page_size, "PAGINATION_DEFAULT_SIZE", 20
        )
        max_size = self._resolve_int_setting(self.max_page_size, "PAGINATION_MAX_SIZE", 100)
        pagination = self._build_search_pagination(
            search_in,
            default_size=default_size,
            max_size=max_size,
            include_count=self.search_include_count,
        )

        result = await service.search(search_in, pagination)
        if isinstance(result, PaginatedResult):
            return ResponseWrapper(data=result.data, meta=result.meta)
        return ResponseWrapper(data=result)

    async def lookup_endpoint(
        self, search_in: SearchRequest, service: BaseService
    ) -> ResponseWrapper:
        """Execute lightweight, field-restricted relational lookup queries.

        Args:
            search_in: Filter criteria and pagination limits.
            service: Active business service instance.

        Returns:
            Optimized, projected entity records wrapped in a ResponseWrapper.
        """
        from zcore.db.pagination import PaginatedResult

        allowed_fields = self._get_effective_lookup_fields()
        self._validate_lookup_request(search_in, allowed_fields)

        max_limit = self._resolve_int_setting(
            self.max_lookup_size or self.max_page_size,
            "PAGINATION_MAX_SIZE",
            100,
        )
        default_limit = self._resolve_int_setting(
            self.default_page_size, "PAGINATION_DEFAULT_SIZE", 20
        )

        pagination = self._build_search_pagination(
            search_in,
            default_size=default_limit,
            max_size=max_limit,
            include_count=self.lookup_include_count,
        )
        search_in.size = pagination.size

        load_fields, loader_options = (
            self._resolve_lookup_projections() if self.lookup_use_projection else (None, None)
        )

        result = await service.search(
            search_in,
            pagination=pagination,
            fields=load_fields,
            options=loader_options,
        )
        if isinstance(result, PaginatedResult):
            return ResponseWrapper(data=result.data, meta=result.meta)
        return ResponseWrapper(data=result)

    async def update_endpoint(
        self,
        id: Any,
        data_in: Any,
        service: BaseService,
    ) -> ResponseWrapper:
        """Execute a full-record entity update transaction supporting single and composite PKs.

        Args:
            id: Target entity identifier, composite key mapping, or partial PK mapping.
            data_in: Validated schema containing updated properties.
            service: Active business service instance.

        Returns:
            The updated model record wrapped in a ResponseWrapper.
        """
        target = id if self._is_full_pk(id) else await self._resolve_partial_pk_record(id, service)
        data = await service.update(target, data_in)
        return ResponseWrapper(data=data)

    async def patch_endpoint(
        self,
        id: Any,
        data_in: Any,
        service: BaseService,
    ) -> ResponseWrapper:
        """Execute a partial record update (PATCH) transaction supporting single and composite PKs.

        Args:
            id: Target entity identifier, composite key mapping, or partial PK mapping.
            data_in: Validated schema containing partial changes.
            service: Active business service instance.

        Returns:
            The updated model record wrapped in a ResponseWrapper.
        """
        target = id if self._is_full_pk(id) else await self._resolve_partial_pk_record(id, service)
        data = await service.update(target, data_in, partial=True)
        return ResponseWrapper(data=data)

    async def delete_endpoint(
        self, id: Any, service: BaseService, force: bool = False
    ) -> ResponseWrapper:
        """Execute a single-record delete transaction supporting single and composite PKs.

        Args:
            id: Target entity identifier, composite key mapping, or partial PK mapping.
            service: Active business service instance.
            force: If True, triggers permanent hard deletion. Defaults to False.

        Returns:
            A success response wrapped in a ResponseWrapper.
        """
        target = (
            id
            if self._is_full_pk(id)
            else await self._resolve_partial_pk_record(id, service, include_deleted=force)
        )
        await service.delete(target, force=force)
        return ResponseWrapper(message="Deleted successfully")
