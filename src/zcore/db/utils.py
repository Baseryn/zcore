"""Shared Database Utility Helpers.

Provides reusable, framework-agnostic helpers for column type coercion
and SQLAlchemy mapper inspection.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.sql.sqltypes import Date, DateTime

from zcore.exceptions.base import ValidationError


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

        if python_type is int and isinstance(value, str):
            return int(value.strip())

        if python_type is float and isinstance(value, str):
            return float(value.strip())

        if python_type is Decimal and isinstance(value, (str, int, float)):
            return Decimal(str(value).strip()) if isinstance(value, float) else Decimal(value)

    except (ValueError, TypeError) as e:
        col_name = getattr(col, "key", getattr(col, "name", str(col)))
        target_name = python_type.__name__ if python_type else type(col_type).__name__
        raise ValidationError(
            message=f"Invalid value '{value}' for column '{col_name}': expected {target_name}."
        ) from e

    return value