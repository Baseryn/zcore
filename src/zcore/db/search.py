"""Dynamic Database Search and Filtering Engine.

This module provides a dynamic query-builder that parses client-supplied filters,
sorting criteria, and relation-preload requests. Crucially, the system coordinates
with security context restrictions, intercepting and blocking queries that target
unauthorized fields or database relations, safely handles type conversions, and supports
advanced boolean grouping and inverted filter operations.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import String, and_, asc, cast, desc, inspect, not_, or_, select, tuple_
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.sql import Select

from zcore.config import settings
from zcore.context.context import ctx
from zcore.db.setup import Base
from zcore.db.utils import coerce_column_value, get_valid_column_keys, is_field_restricted
from zcore.exceptions.base import ForbiddenError, ValidationError

ModelType = TypeVar("ModelType", bound=Base)


class FilterItem(BaseModel):
    """Pydantic model representing a single, structured filtering condition.

    Can model simple comparisons, composite tuple comparisons, case-sensitive/insensitive
    text matching, inverted operators, or nested relational logical groups ('and', 'or', 'not').

    Attributes:
        field: The dotted path representation of the field to filter (e.g., "owner.email").
            Defaults to None.
        fields: Ordered list of direct column names for composite tuple comparisons
            (e.g., ["tenant_id", "id"]). Defaults to None.
        op: The logical comparison, negation, or grouping operator to evaluate.
        value: The parameter value used during evaluation. Defaults to None.
        items: Nested list of sub-filters to evaluate when the operator is 'or', 'and', or 'not'.
            Defaults to None.
    """

    field: str | None = None
    fields: list[str] | None = None
    op: Literal[
        "eq",
        "ne",
        "gt",
        "lt",
        "ge",
        "le",
        "like",
        "not_like",
        "ilike",
        "not_ilike",
        "contains",
        "not_contains",
        "startswith",
        "not_startswith",
        "endswith",
        "not_endswith",
        "in",
        "not_in",
        "between",
        "not_between",
        "is_null",
        "is_not_null",
        "or",
        "and",
        "not",
    ]
    value: Any | None = None
    items: list[FilterItem] | None = None

    @model_validator(mode="after")
    def _validate_field_targeting(self) -> FilterItem:
        if self.field is not None and self.fields is not None:
            raise ValueError("Cannot specify both 'field' and 'fields' on the same FilterItem.")
        if self.fields is not None and len(self.fields) == 0:
            raise ValueError("'fields' cannot be an empty list.")
        return self


class SortItem(BaseModel):
    """Pydantic model mapping explicit sorting configurations.

    Attributes:
        field: The dotted target field path on the model.
        order: The direction to apply, either 'asc' (ascending) or 'desc' (descending).
            Defaults to "asc".
    """

    field: str
    order: Literal["asc", "desc"] = "asc"


class SearchRequest(BaseModel):
    """Comprehensive request model containing dynamic search parameters.

    Attributes:
        filters: A recursive collection of filter constraints. Defaults to an empty list.
        include: Relationship attributes or dot-paths indicating database relationships
            to eager load. Defaults to an empty list.
        sort: Explicit ordering instructions. Defaults to an empty list.
        size: The limit on retrieved records.
        page: The target page offset index. Defaults to 1.
        cursor: Keyset pagination indicator. Defaults to None.
    """

    filters: list[FilterItem] | None = Field(default_factory=list)
    include: list[str] | None = Field(default_factory=list)
    sort: list[SortItem] | None = Field(default_factory=list)
    size: int | None = None
    page: int = Field(default=1, ge=1)
    cursor: str | None = None

    @model_validator(mode="after")
    def _validate_and_bound_size(self) -> SearchRequest:
        if self.cursor and self.cursor.strip() and self.page > 1:
            raise ValueError(
                "Cannot combine 'cursor' with 'page' > 1. Choose either keyset (cursor) or offset (page) pagination."
            )

        if self.size is not None and self.size < 1:
            self.size = 1

        return self


class SearchEngine:
    """The central query coordinator translating SearchRequests into secure SQLAlchemy queries.

    This engine parses nested criteria structures, safely coerces incoming parameter types,
    supports custom field handlers, and cross-references active context restriction definitions
    to prevent unauthorized data exposure.

    Attributes:
        model: The root database model bound to this search instance.
        mapper: The SQLAlchemy mapper interface for the model.
        custom_handlers: Custom translation callbacks registered for specific fields.
        max_depth: Maximum allowable depth for relational query expansions.
    """

    def __init__(self, model: type[ModelType]):
        """Initialize the SearchEngine.

        Args:
            model: The core SQLAlchemy Base class this engine will query.
        """
        self.model = model
        self.mapper = inspect(model)
        self.custom_handlers: dict[str, Callable[[Any], Any]] = {}
        self.max_depth: int = getattr(
            model,
            "__max_search_depth__",
            getattr(settings, "SEARCH_MAX_DEPTH", 3),
        )

    def register_handler(self, field_name: str, handler: Callable[[Any], Any]) -> SearchEngine:
        """Bind a custom callback handler to parse a specific field's values dynamically.

        Args:
            field_name: The attribute name to register the handler for.
            handler: A callback accepting raw filter values and returning computed expressions.

        Returns:
            The current active instance of the SearchEngine for chaining.
        """
        self.custom_handlers[field_name] = handler
        return self

    def _is_path_restricted(self, path: str, restricted_set: set[str]) -> bool:
        """Assess if a specific database dot-path is restricted by security policies.

        Args:
            path: The relative dot-path of the field or relationship to verify.
            restricted_set: The system-reported set of restricted fields in the active context.

        Returns:
            True if the target path matches or falls within a restricted prefix, False otherwise.
        """
        return is_field_restricted(path, self.model, restricted_set, action=ctx.get("action"))

    def _validate_request(self, search_in: SearchRequest) -> None:
        """Validate search inputs against depth limits and context security policies.

        Args:
            search_in: The SearchRequest input model containing requested parameters.

        Raises:
            ForbiddenError: If access to a requested column or relation is restricted.
            ValidationError: If inclusion depth exceeds limits or if a requested path
                does not exist on the target schemas.
        """
        restricted = set(ctx.restricted_fields)
        valid_columns = get_valid_column_keys(self.mapper)
        max_depth = self.max_depth
        current_action = ctx.get("action")

        if search_in.include:
            for path in search_in.include:
                if self._is_path_restricted(path, restricted):
                    raise ForbiddenError(
                        message=f"Access to relation path '{path}' is restricted due to security policies."
                    )

                parts = path.split(".")
                if len(parts) > max_depth:
                    raise ValidationError(
                        message=f"Relation inclusion depth of '{path}' exceeds the maximum limit of {max_depth}."
                    )

                accumulated_path: list[str] = []
                current_model = self.model
                for i, part in enumerate(parts):
                    accumulated_path.append(part)
                    current_path = ".".join(accumulated_path)
                    remaining_path = ".".join(parts[i:])
                    if (
                        self._is_path_restricted(current_path, restricted)
                        or is_field_restricted(
                            part, current_model, restricted, action=current_action
                        )
                        or is_field_restricted(
                            remaining_path, current_model, restricted, action=current_action
                        )
                    ):
                        raise ForbiddenError(
                            message=f"Access to relation path '{current_path}' is restricted."
                        )

                    rel = inspect(current_model).relationships.get(part)
                    if not rel:
                        raise ValidationError(message=f"Invalid include relation path: '{path}'")
                    current_model = rel.mapper.class_

        if search_in.sort:
            for s in search_in.sort:
                if self._is_path_restricted(s.field, restricted):
                    raise ForbiddenError(
                        message=f"Sorting by restricted field '{s.field}' is forbidden."
                    )
                if s.field not in valid_columns:
                    raise ValidationError(
                        message=f"Invalid sort field: '{s.field}' on {self.model.__name__}"
                    )

        if search_in.filters:
            self._validate_filters_recursive(
                search_in.filters,
                valid_columns,
                restricted,
                current_depth=1,
                max_depth=max_depth,
            )

    def _validate_filter_field(self, field_path: str, restricted: set[str]) -> None:
        """Ensure a single filter field path exists and does not violate access policies.

        Args:
            field_path: The dot-path of the field to check.
            restricted: The list of restricted dot-paths in the active security context.

        Raises:
            ForbiddenError: If the filter path is restricted by security policies.
            ValidationError: If the field path is invalid or references an invalid relation.
        """
        parts = field_path.split(".")
        current_model = self.model
        current_action = ctx.get("action")

        accumulated_path: list[str] = []
        for i, part in enumerate(parts):
            accumulated_path.append(part)
            current_path = ".".join(accumulated_path)
            remaining_path = ".".join(parts[i:])

            if (
                self._is_path_restricted(current_path, restricted)
                or is_field_restricted(part, current_model, restricted, action=current_action)
                or is_field_restricted(
                    remaining_path, current_model, restricted, action=current_action
                )
            ):
                raise ForbiddenError(
                    message=f"Filtering by restricted path '{current_path}' is forbidden."
                )

            if i == len(parts) - 1:
                valid_columns = get_valid_column_keys(inspect(current_model))
                if part not in valid_columns:
                    raise ValidationError(
                        message=f"Invalid filter field: '{part}' on {current_model.__name__}"
                    )
            else:
                rel = inspect(current_model).relationships.get(part)
                if not rel:
                    raise ValidationError(
                        message=f"Invalid filter relation: '{part}' on {current_model.__name__}"
                    )
                current_model = rel.mapper.class_

    def _validate_tuple_filter(self, f: FilterItem, restricted: set[str]) -> None:
        """Validate a composite tuple filter item against model columns and security policies.

        Args:
            f: The FilterItem defining `fields` for tuple comparison.
            restricted: Fields restricted in the active security context.

        Raises:
            ForbiddenError: If any field in the tuple is restricted.
            ValidationError: If the operator is unsupported for tuple filters or if
                any field path is invalid or spans across relationships.
        """
        if not f.fields:
            return

        allowed_tuple_ops = ("in", "not_in", "eq", "ne", "not")
        if f.op not in allowed_tuple_ops:
            raise ValidationError(
                message=f"Operator '{f.op}' is not supported for composite 'fields' filters. "
                f"Allowed operators are: {', '.join(allowed_tuple_ops)}."
            )

        for field_path in f.fields:
            if "." in field_path:
                raise ValidationError(
                    message=f"Composite 'fields' filter only supports direct model columns, received: '{field_path}'."
                )
            self._validate_filter_field(field_path, restricted)

    def _validate_filters_recursive(
        self,
        filters: list[FilterItem],
        valid_columns: set[str],
        restricted: set[str],
        current_depth: int,
        max_depth: int,
    ) -> None:
        """Recursively validate a list of search filters.

        Args:
            filters: The collection of filters to evaluate.
            valid_columns: Valid columns mapped directly to the root model.
            restricted: Fields restricted in the active security context.
            current_depth: The current recursion level.
            max_depth: The maximum allowable nesting depth.

        Raises:
            ValidationError: If the query filter structure exceeds nesting thresholds
                or logical operators omit required targets.
        """
        if current_depth > max_depth:
            raise ValidationError(message="Search query filter structure is too complex.")

        for f in filters:
            if f.op in ("or", "and"):
                if not f.items:
                    raise ValidationError(
                        message=f"Logical operator '{f.op}' requires a non-empty 'items' list."
                    )
                self._validate_filters_recursive(
                    f.items,
                    valid_columns,
                    restricted,
                    current_depth + 1,
                    max_depth,
                )
            elif f.op == "not":
                if f.items:
                    self._validate_filters_recursive(
                        f.items,
                        valid_columns,
                        restricted,
                        current_depth + 1,
                        max_depth,
                    )
                elif f.fields:
                    self._validate_tuple_filter(f, restricted)
                elif f.field:
                    self._validate_filter_field(f.field, restricted)
                else:
                    raise ValidationError(
                        message="Logical operator 'not' requires 'items', 'field', or 'fields'."
                    )
            else:
                if f.fields:
                    self._validate_tuple_filter(f, restricted)
                elif f.field:
                    self._validate_filter_field(f.field, restricted)
                else:
                    raise ValidationError(
                        message=f"Filter operator '{f.op}' requires 'field' or 'fields'."
                    )

    @staticmethod
    def _escape_like_wildcards(val: Any) -> str:
        """Sanitize SQL wildcards (e.g. %, _) from search query strings.

        Args:
            val: The input query string value.

        Returns:
            The sanitized string safe for LIKE searches.
        """
        if not isinstance(val, str):
            return str(val)
        return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _extract_tuple_row(self, entry: Any, fields: list[str]) -> list[Any]:
        """Extract ordered scalar values from a sequence or mapping for composite filters.

        Args:
            entry: A sequence of values or dictionary mapping field names to values.
            fields: Ordered list of target field names.

        Returns:
            List of raw scalar values ordered according to `fields`.

        Raises:
            ValidationError: If the entry structure or length does not match `fields`.
        """
        if isinstance(entry, dict):
            missing = [fp for fp in fields if fp not in entry]
            if missing:
                raise ValidationError(
                    message=f"Composite filter entry is missing required fields: {missing}."
                )
            return [entry[fp] for fp in fields]

        if isinstance(entry, (list, tuple)):
            if len(entry) != len(fields):
                raise ValidationError(
                    message=f"Composite filter tuple requires {len(fields)} values ({fields}), received {len(entry)}."
                )
            return list(entry)

        raise ValidationError(
            message=f"Composite filter entry must be a list, tuple, or dict matching {fields}."
        )

    def _build_tuple_expression(self, fields: list[str], op: str, value: Any) -> Any:
        """Build a composite tuple SQLAlchemy comparison expression.

        Args:
            fields: Ordered list of model column names.
            op: Comparison operator ('in', 'not_in', 'eq', 'ne').
            value: Target tuple value or list of tuple values.

        Returns:
            A SQLAlchemy binary or tuple comparison expression.

        Raises:
            ValidationError: If target values are malformed or fail type coercion.
        """
        cols = [getattr(self.model, fp) for fp in fields]

        if op in ("in", "not_in"):
            if not isinstance(value, (list, tuple, set)):
                raise ValidationError(
                    message=f"Operator '{op}' with composite fields {fields} requires a list of tuples/mappings."
                )

            coerced_tuples: list[tuple[Any, ...]] = []
            for entry in value:
                raw_row = self._extract_tuple_row(entry, fields)
                coerced_tuples.append(
                    tuple(
                        self._coerce_value(col, val) for col, val in zip(cols, raw_row, strict=True)
                    )
                )

            tuple_in_expr = tuple_(*cols).in_(coerced_tuples)
            return not_(tuple_in_expr) if op == "not_in" else tuple_in_expr

        raw_row = self._extract_tuple_row(value, fields)
        coerced_row = [self._coerce_value(col, val) for col, val in zip(cols, raw_row, strict=True)]
        eq_expr = and_(*[col == val for col, val in zip(cols, coerced_row, strict=True)])
        return not_(eq_expr) if op == "ne" else eq_expr

    def _get_operator_expression(self, f: FilterItem) -> Any:
        """Translate a single filter block or logical group into a SQLAlchemy comparison expression.

        Args:
            f: The FilterItem configuration to parse.

        Returns:
            An SQL-coerced comparison expression, or None.
        """
        if f.op in ("or", "and") and f.items:
            sub_exprs = [self._get_operator_expression(item) for item in f.items]
            sub_exprs = [e for e in sub_exprs if e is not None]
            if not sub_exprs:
                return None
            return or_(*sub_exprs) if f.op == "or" else and_(*sub_exprs)

        if f.op == "not":
            if f.items:
                sub_exprs = [self._get_operator_expression(item) for item in f.items]
                sub_exprs = [e for e in sub_exprs if e is not None]
                if not sub_exprs:
                    return None
                return not_(and_(*sub_exprs))
            if f.fields:
                not_tuple_expr = self._build_tuple_expression(f.fields, "eq", f.value)
                return not_(not_tuple_expr)
            if f.field:
                not_field_expr = self._build_expression_for_field(
                    self.model, f.field, "eq", f.value
                )
                return not_(not_field_expr) if not_field_expr is not None else None

        if f.fields:
            return self._build_tuple_expression(f.fields, f.op, f.value)

        if f.field in self.custom_handlers:
            return self.custom_handlers[f.field](f.value)

        if not f.field:
            return None

        return self._build_expression_for_field(self.model, f.field, f.op, f.value)

    def _build_expression_for_field(
        self, current_model: Any, field_path: str, op: str, value: Any
    ) -> Any:
        """Recursively resolve comparison expressions for single or dot-path relations.

        Args:
            current_model: The SQLAlchemy model class context for resolution.
            field_path: The remaining dot-path segment.
            op: The filter comparison operator.
            value: The query filter parameter value.

        Returns:
            The resolved SQL comparison clause, or None.
        """
        parts = field_path.split(".")
        current_mapper = inspect(current_model)

        if len(parts) == 1:
            col = getattr(current_model, parts[0], None)
            if col is None:
                return None
            return self._compare_column(col, op, value)

        rel_name = parts[0]
        rel = current_mapper.relationships.get(rel_name)
        if not rel:
            return None

        target_model = rel.mapper.class_
        remaining_path = ".".join(parts[1:])

        sub_expr = self._build_expression_for_field(target_model, remaining_path, op, value)
        if sub_expr is None:
            return None

        rel_attr = getattr(current_model, rel_name)
        if rel.uselist:
            return rel_attr.any(sub_expr)
        else:
            return rel_attr.has(sub_expr)

    def _coerce_value(self, col: Any, value: Any) -> Any:
        """Coerce incoming payload types to match target database column types.

        Args:
            col: The target database model column.
            value: The raw parameter value to coerce.

        Returns:
            The coerced python value.

        Raises:
            ValidationError: If type conversion fails due to malformed input values.
        """
        if value is None:
            return value

        if isinstance(value, (list, tuple, set)):
            return [self._coerce_value(col, v) for v in value]

        return coerce_column_value(col, value)

    def _compare_column(self, col: Any, op: str, value: Any) -> Any:
        """Build database comparison clauses matching standard and inverted operators.

        Args:
            col: The active comparison column.
            op: The filter comparison operator string.
            value: The parameter value.

        Returns:
            The generated comparison clause, or None if unsupported.

        Raises:
            ValidationError: If operator constraints or value structures are violated.
        """
        if op == "is_null":
            return col.is_(None) if (value is True or value is None) else col.isnot(None)

        if op == "is_not_null":
            return col.isnot(None) if (value is True or value is None) else col.is_(None)

        is_negated = op.startswith("not_")
        base_op = op[4:] if is_negated else op

        if base_op in ("like", "ilike", "contains", "startswith", "endswith"):
            escaped_value = self._escape_like_wildcards(str(value) if value is not None else "")

            try:
                is_str = hasattr(col.type, "python_type") and col.type.python_type is str
            except (NotImplementedError, AttributeError):
                is_str = False

            target_col = col if is_str else cast(col, String)

            if base_op in ("like", "not_like"):
                pattern = f"%{escaped_value}%"
                like_expr = target_col.like(pattern, escape="\\")
            elif base_op in ("ilike", "contains"):
                pattern = f"%{escaped_value}%"
                like_expr = target_col.ilike(pattern, escape="\\")
            elif base_op == "startswith":
                pattern = f"{escaped_value}%"
                like_expr = target_col.ilike(pattern, escape="\\")
            elif base_op == "endswith":
                pattern = f"%{escaped_value}"
                like_expr = target_col.ilike(pattern, escape="\\")
            else:
                like_expr = target_col.ilike(f"%{escaped_value}%", escape="\\")

            return not_(like_expr) if is_negated else like_expr

        if op in ("between", "not_between"):
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                col_name = getattr(col, "key", str(col))
                raise ValidationError(
                    message=f"Operator '{op}' requires a list of exactly 2 items for column '{col_name}', received: {value}"
                )
            lower = self._coerce_value(col, value[0])
            upper = self._coerce_value(col, value[1])
            between_expr = col.between(lower, upper)
            return not_(between_expr) if op == "not_between" else between_expr

        if op in ("in", "not_in"):
            if not isinstance(value, (list, tuple, set)):
                value = [value]
            coerced_list = [self._coerce_value(col, v) for v in value]
            in_expr = col.in_(coerced_list)
            return not_(in_expr) if op == "not_in" else in_expr

        coerced_value = self._coerce_value(col, value)

        if op == "eq":
            return col == coerced_value
        if op == "ne":
            return col != coerced_value
        if op == "gt":
            return col > coerced_value
        if op == "lt":
            return col < coerced_value
        if op == "ge":
            return col >= coerced_value
        if op == "le":
            return col <= coerced_value

        return None

    def _apply_includes(self, query: Select, include_paths: list[str]) -> Select:
        """Configure relation loader strategies on the Select query.

        Args:
            query: The active SQLAlchemy SELECT query.
            include_paths: Dot-paths denoting relationships to eager load.

        Returns:
            The query configured with appropriate relation loader options.
        """
        unique_paths = sorted(list(set(include_paths)), key=len)

        for path in unique_paths:
            parts = path.split(".")
            loader = None
            current_model = self.model

            for i, part in enumerate(parts):
                rel = inspect(current_model).relationships.get(part)
                if not rel:
                    break

                load_method_name = selectinload if rel.uselist else joinedload
                if i == 0:
                    load_func = selectinload if rel.uselist else joinedload
                    loader = load_func(getattr(current_model, part))
                else:
                    loader = getattr(loader, load_method_name.__name__)(
                        getattr(current_model, part)
                    )

                current_model = rel.mapper.class_

            if loader:
                query = query.options(loader)
        return query

    def build_base_query(
        self, search_in: SearchRequest, base_query: Select | None = None
    ) -> Select:
        """Parse search inputs, validate policies, and construct the base Select statement.

        Args:
            search_in: The user-supplied search and filter request model.
            base_query: Optional base Select query statement to extend. Defaults to None.

        Returns:
            A secure, compiled SQLAlchemy SELECT statement complete with filtering,
            eager loading joins, and sorting options.
        """
        self._validate_request(search_in)

        query = base_query if base_query is not None else select(self.model)

        if search_in.include:
            query = self._apply_includes(query, search_in.include)

        if search_in.filters:
            expressions = [self._get_operator_expression(f) for f in search_in.filters]
            expressions = [e for e in expressions if e is not None]
            if expressions:
                query = query.where(and_(*expressions))

        if search_in.sort:
            for s in search_in.sort:
                col = getattr(self.model, s.field, None)
                if col:
                    query = query.order_by(asc(col) if s.order == "asc" else desc(col))

        return query

    def build_query(self, search_in: SearchRequest) -> Select:
        """Construct the base Select query and apply limit and offset boundaries.

        Args:
            search_in: The search and filter request model containing pagination parameters.

        Returns:
            A securely configured, size-bounded SQLAlchemy SELECT statement.
        """
        query = self.build_base_query(search_in)
        default_size = getattr(settings, "PAGINATION_DEFAULT_SIZE", 20)
        max_size = getattr(settings, "PAGINATION_MAX_SIZE", 100)
        raw_size = search_in.size if search_in.size is not None else default_size
        page_size = min(max(int(raw_size), 1), int(max_size))
        offset = (search_in.page - 1) * page_size
        return query.offset(offset).limit(page_size)
