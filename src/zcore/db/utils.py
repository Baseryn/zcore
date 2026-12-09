"""Shared Database Utility Helpers.

Provides reusable, framework-agnostic helpers for column type coercion,
SQLAlchemy mapper attribute resolution, schema-to-model alias registration,
and context-aware field restriction checks.
"""

import uuid
import weakref
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.sql.sqltypes import Date, DateTime

from zcore.exceptions.base import ValidationError

STANDARD_ACTIONS: frozenset[str] = frozenset(
    {"listview", "view", "create", "update", "delete", "lookup"}
)

_MODEL_ALIAS_REGISTRY: weakref.WeakKeyDictionary[Any, set[str]] = weakref.WeakKeyDictionary()


def register_model_aliases(model: Any, aliases: Iterable[str]) -> None:
    """Associate schema domain names (e.g. `Zchema.__model__`) with an ORM model class.

    Args:
        model: Target SQLAlchemy declarative model class.
        aliases: Collection of domain alias names to associate with `model`.
    """
    if model is None:
        return
    cleaned = {a.strip().lower() for a in aliases if isinstance(a, str) and a.strip()}
    if not cleaned:
        return
    try:
        existing = _MODEL_ALIAS_REGISTRY.get(model)
        if existing is None:
            _MODEL_ALIAS_REGISTRY[model] = cleaned
        else:
            existing.update(cleaned)
    except TypeError:
        pass


def get_orm_attr_key(mapper: Any, col: Any) -> str:
    """Resolve the Python ORM attribute key for a mapped SQLAlchemy column.

    Distinguishes between physical database column names (`col.name` / `col.key`)
    and Python declarative attribute names (e.g. `id = mapped_column("db_id")`).

    Args:
        mapper: Inspected SQLAlchemy Mapper for the declarative model.
        col: Target SQLAlchemy Column representation.

    Returns:
        The Python ORM attribute key mapped to the column.
    """
    try:
        return str(mapper.get_property_by_column(col).key)
    except Exception:
        return str(getattr(col, "key", getattr(col, "name", col)))


def get_valid_column_keys(mapper: Any) -> set[str]:
    """Retrieve all valid Python ORM attribute keys mapped to table columns.

    Args:
        mapper: Inspected SQLAlchemy Mapper for the declarative model.

    Returns:
        Set of Python ORM column attribute names on the model.
    """
    return {attr.key for attr in mapper.column_attrs}


def is_field_restricted(
    path: str,
    model: Any,
    restricted_fields: Iterable[str],
    action: str | None = None,
) -> bool:
    """Assess whether a field or dot-path is restricted under ZCore security policies.

    Supports both unprefixed paths (e.g. `"secret"`) and Zchema-style model/action
    prefixed paths matching `__tablename__`, `__name__`, `__model__`, or schema aliases
    registered via `register_model_aliases`.

    Args:
        path: Field or relational dot-path to evaluate.
        model: Target SQLAlchemy declarative model class.
        restricted_fields: Collection of restricted field rules from `ZContext`.
        action: Current operational action name (e.g. `"listview"`, `"view"`).
            Defaults to None.

    Returns:
        True if the target path is restricted by policy, False otherwise.
    """
    restricted_list = list(restricted_fields)
    if not restricted_list:
        return False

    normalized_path = path.lower()
    normalized_action = action.lower() if isinstance(action, str) and action else None

    model_names: set[str] = set()
    for attr in ("__tablename__", "__name__", "__model__"):
        val = getattr(model, attr, None)
        if isinstance(val, str) and val:
            model_names.add(val.lower())

    if model is not None:
        try:
            registered_aliases = _MODEL_ALIAS_REGISTRY.get(model)
            if registered_aliases:
                model_names.update(registered_aliases)
        except TypeError:
            pass

    model_attrs_lower: set[str] = set()
    if model is not None:
        try:
            mapper = inspect(model)
            model_attrs_lower = {k.lower() for k in get_valid_column_keys(mapper)} | {
                rel.lower() for rel in mapper.relationships.keys()
            }
        except Exception:
            pass

    for raw_restricted in restricted_list:
        r_low = raw_restricted.lower()

        if normalized_path == r_low or normalized_path.startswith(r_low + "."):
            return True

        for normalized_model in model_names:
            if r_low == normalized_model or (
                normalized_action and r_low == f"{normalized_model}.{normalized_action}"
            ):
                if r_low == normalized_model:
                    return True
                action_segment = normalized_action
                if action_segment and action_segment not in model_attrs_lower:
                    return True

            if normalized_action and r_low.startswith(f"{normalized_model}.{normalized_action}."):
                rel_path = r_low[len(f"{normalized_model}.{normalized_action}.") :]
                if normalized_path == rel_path or normalized_path.startswith(rel_path + "."):
                    return True
            elif r_low.startswith(f"{normalized_model}."):
                remaining = r_low[len(normalized_model) + 1 :]
                parts = remaining.split(".", 1)
                if parts[0] in STANDARD_ACTIONS and not (
                    len(parts) == 1 and parts[0] in model_attrs_lower
                ):
                    if normalized_action != parts[0]:
                        continue
                    if len(parts) == 1:
                        return True
                    rel_path = parts[1]
                    if normalized_path == rel_path or normalized_path.startswith(rel_path + "."):
                        return True
                else:
                    if normalized_path == remaining or normalized_path.startswith(remaining + "."):
                        return True

    return False


def coerce_column_value(col: Any, value: Any) -> Any:
    """Coerce a scalar input value to match the target SQLAlchemy column's Python type.

    Safely converts strings (e.g., from URL paths, query parameters, or JSON payloads)
    into strict Python types expected by database drivers such as asyncpg.

    Args:
        col: The target SQLAlchemy Column or InstrumentedAttribute.
        value: The raw scalar input value to coerce.

    Returns:
        The coerced Python value compatible with the column type.

    Raises:
        ValidationError: If conversion fails due to an invalid value format.
    """
    if value is None:
        return None

    col_type = getattr(col, "type", None)
    try:
        python_type = getattr(col_type, "python_type", None)
    except (NotImplementedError, AttributeError):
        python_type = None

    is_datetime_col = python_type is datetime or isinstance(col_type, DateTime)
    is_date_col = (python_type is date or isinstance(col_type, Date)) and not is_datetime_col

    try:
        if is_datetime_col:
            dt_val = value
            if isinstance(value, str):
                normalized_iso = value.strip()
                if normalized_iso.endswith(("Z", "z")):
                    normalized_iso = normalized_iso[:-1] + "+00:00"
                dt_val = datetime.fromisoformat(normalized_iso)

            if isinstance(dt_val, datetime):
                is_tz_aware = bool(getattr(col_type, "timezone", False))
                if is_tz_aware and dt_val.tzinfo is None:
                    return dt_val.replace(tzinfo=UTC)
                if not is_tz_aware and dt_val.tzinfo is not None:
                    return dt_val.astimezone(UTC).replace(tzinfo=None)
                return dt_val

        if is_date_col:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, str):
                return date.fromisoformat(value.strip().split("T")[0])
            return value

        if python_type is uuid.UUID and isinstance(value, str):
            return uuid.UUID(value.strip())

        if python_type is bool:
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ("true", "1", "yes", "t", "y"):
                    return True
                if lowered in ("false", "0", "no", "f", "n"):
                    return False
                raise ValueError(f"Cannot parse boolean from '{value}'")
            return bool(value)

        if python_type is int:
            if isinstance(value, bool):
                raise ValueError(f"Cannot parse int from boolean '{value}'")
            if isinstance(value, str):
                return int(value.strip())

        if python_type is float:
            if isinstance(value, bool):
                raise ValueError(f"Cannot parse float from boolean '{value}'")
            if isinstance(value, str):
                return float(value.strip())

        if python_type is Decimal and isinstance(value, (str, int, float)):
            if isinstance(value, bool):
                raise ValueError(f"Cannot parse Decimal from boolean '{value}'")
            return Decimal(str(value).strip()) if isinstance(value, float) else Decimal(value)

    except (ValueError, TypeError) as e:
        col_name = getattr(col, "key", getattr(col, "name", str(col)))
        target_name = python_type.__name__ if python_type else type(col_type).__name__
        raise ValidationError(
            message=f"Invalid value '{value}' for column '{col_name}': expected {target_name}."
        ) from e

    return value