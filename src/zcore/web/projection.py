"""Unified Schema and Response Pruning Hub.

This module provides the core `Zchema` base class, which integrates Pydantic V2
dynamic JSON schema generation, input validation, and response serialization
filtering based on domain-isolated context restriction definitions.
"""

import copy
from typing import Any, ClassVar

from pydantic import BaseModel, model_serializer, model_validator

from zcore.context.context import ctx

STANDARD_ACTIONS: frozenset[str] = frozenset(
    {"listview", "view", "create", "update", "delete", "lookup"}
)


class Zchema(BaseModel):
    """Unified, domain-aware security schema base class.

    Subclasses specify their unique database domain mapping via the `__model__`
    class attribute. This enables contextual, recursive pruning across schema generation,
    input validation, and response serialization.
    """

    __model__: ClassVar[str | None] = None
    __private__: ClassVar[set[str] | list[str] | None] = None

    @classmethod
    def _get_relative_restricted_paths(cls) -> set[str]:
        """Extract and normalize restricted field paths mapped to this schema's domain."""
        relative_paths = set()

        if not ctx.user_id:
            private_fields = getattr(cls, "__private__", None)
            if private_fields:
                relative_paths.update(private_fields)

        model_name = getattr(cls, "__model__", None)
        if not model_name:
            return relative_paths

        action = ctx.get("action")
        restricted = ctx.restricted_fields
        schema_fields = set(cls.model_fields.keys())

        action_prefix = f"{model_name}.{action}." if action else None
        global_prefix = f"{model_name}."

        for path in restricted:
            if path == model_name:
                relative_paths.add("*")
            elif action and path == f"{model_name}.{action}":
                if action in schema_fields:
                    relative_paths.add(action)
                else:
                    relative_paths.add("*")
            elif action_prefix and path.startswith(action_prefix):
                relative_paths.add(path[len(action_prefix) :])
            elif path.startswith(global_prefix):
                remaining = path[len(global_prefix) :]
                parts = remaining.split(".", 1)
                if parts[0] in STANDARD_ACTIONS and not (
                    len(parts) == 1 and parts[0] in schema_fields
                ):
                    if action != parts[0]:
                        continue
                    relative_paths.add(parts[1] if len(parts) > 1 else "*")
                else:
                    relative_paths.add(remaining)

        return relative_paths

    @classmethod
    def _prune_data(
        cls,
        data: Any,
        relative_paths: set[str],
    ) -> Any:
        """Recursively strip restricted attributes from dictionary representations with early termination."""
        if not isinstance(data, dict) or not relative_paths:
            return data

        if "*" in relative_paths:
            data.clear()
            return data

        nested_restrictions: dict[str, set[str]] = {}
        for path in relative_paths:
            parts = path.split(".", 1)
            if len(parts) == 1:
                data.pop(parts[0], None)
            else:
                key, remaining = parts
                if key not in nested_restrictions:
                    nested_restrictions[key] = set()
                nested_restrictions[key].add(remaining)

        if not nested_restrictions:
            return data

        for key in list(data.keys()):
            if key in nested_restrictions:
                rem_paths = nested_restrictions[key]
                val = data[key]
                if isinstance(val, dict):
                    data[key] = cls._prune_data(val, rem_paths)
                elif isinstance(val, list):
                    data[key] = [
                        cls._prune_data(item, rem_paths) if isinstance(item, dict) else item
                        for item in val
                    ]
        return data

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        """Customize dynamic JSON schema generation under context boundaries."""
        json_schema = handler(core_schema)
        relative_paths = cls._get_relative_restricted_paths()
        if not relative_paths:
            return json_schema

        root_defs = json_schema.get("$defs")
        defs_map = root_defs if isinstance(root_defs, dict) else {}

        def prune_schema(schema: dict[str, Any], paths: set[str]) -> None:
            if not isinstance(schema, dict) or not paths:
                return

            if "*" in paths:
                schema.clear()
                return

            ref = schema.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                def_name = ref.split("/")[-1]
                target_def = defs_map.get(def_name)
                if isinstance(target_def, dict):
                    resolved_copy = copy.deepcopy(target_def)
                    schema.pop("$ref", None)
                    for k, v in resolved_copy.items():
                        schema.setdefault(k, v)

            for combinator in ("anyOf", "oneOf", "allOf"):
                branches = schema.get(combinator)
                if isinstance(branches, list):
                    for branch in branches:
                        if isinstance(branch, dict) and branch.get("type") != "null":
                            prune_schema(branch, paths)

            items_schema = schema.get("items")
            if isinstance(items_schema, dict):
                prune_schema(items_schema, paths)

            additional_props = schema.get("additionalProperties")
            if isinstance(additional_props, dict):
                prune_schema(additional_props, paths)

            properties = schema.get("properties")
            required = schema.get("required")

            if isinstance(properties, dict):
                nested_restrictions: dict[str, set[str]] = {}
                for path in paths:
                    parts = path.split(".", 1)
                    if len(parts) == 1:
                        properties.pop(parts[0], None)
                        if isinstance(required, list) and parts[0] in required:
                            required.remove(parts[0])
                    else:
                        key, remaining = parts
                        if key not in nested_restrictions:
                            nested_restrictions[key] = set()
                        nested_restrictions[key].add(remaining)

                for key, remaining_paths in nested_restrictions.items():
                    if key in properties and isinstance(properties[key], dict):
                        prune_schema(properties[key], remaining_paths)

        prune_schema(json_schema, relative_paths)
        return json_schema

    @model_validator(mode="before")
    @classmethod
    def filter_restricted_inputs(cls, data: Any) -> Any:
        """Silently strip restricted fields from input payloads to prevent Mass Assignment."""
        relative_paths = cls._get_relative_restricted_paths()
        if not relative_paths or data is None:
            return data

        if isinstance(data, dict):
            data_copy = dict(data)
            return cls._prune_data(data_copy, relative_paths)
        return data

    @model_serializer(mode="wrap")
    def secure_serializer(self, handler: Any) -> Any:
        """Securely intercept serialization to prune restricted attributes."""
        serialized = handler(self)
        relative_paths = self._get_relative_restricted_paths()
        if serialized is None or not relative_paths:
            return serialized

        if isinstance(serialized, dict):
            serialized_copy = dict(serialized)
            return self._prune_data(serialized_copy, relative_paths)
        return serialized
