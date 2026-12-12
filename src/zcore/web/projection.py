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
        relative_paths: set[str] = set()
        schema_fields = set(cls.model_fields.keys())
        schema_fields_lower = {f.lower(): f for f in schema_fields}

        def _normalize_rel_path(rel_path: str) -> str:
            parts = rel_path.split(".", 1)
            mapped_root = schema_fields_lower.get(parts[0].lower(), parts[0])
            return f"{mapped_root}.{parts[1]}" if len(parts) > 1 else mapped_root

        if not ctx.user_id:
            private_fields = getattr(cls, "__private__", None)
            if private_fields:
                relative_paths.update(_normalize_rel_path(p) for p in private_fields)

        model_name = getattr(cls, "__model__", None)
        if not model_name:
            if relative_paths:
                ctx.set("_schema_pruned", True)
            return relative_paths

        normalized_model = model_name.lower()
        raw_action = ctx.get("action")
        normalized_action = (
            raw_action.lower() if isinstance(raw_action, str) and raw_action else None
        )
        restricted = ctx.restricted_fields

        for path in restricted:
            path_low = path.lower()
            if path_low == normalized_model:
                relative_paths.add("*")
            elif normalized_action and path_low == f"{normalized_model}.{normalized_action}":
                if normalized_action in schema_fields_lower:
                    relative_paths.add(schema_fields_lower[normalized_action])
                else:
                    relative_paths.add("*")
            elif normalized_action and path_low.startswith(
                f"{normalized_model}.{normalized_action}."
            ):
                rel_part = path.split(".", 2)[2]
                relative_paths.add(_normalize_rel_path(rel_part))
            elif path_low.startswith(f"{normalized_model}."):
                remaining = path.split(".", 1)[1]
                parts = remaining.split(".", 1)
                part0_low = parts[0].lower()
                if part0_low in STANDARD_ACTIONS and not (
                    len(parts) == 1 and part0_low in schema_fields_lower
                ):
                    if normalized_action != part0_low:
                        continue
                    relative_paths.add(_normalize_rel_path(parts[1]) if len(parts) > 1 else "*")
                else:
                    relative_paths.add(_normalize_rel_path(remaining))

        if relative_paths:
            ctx.set("_schema_pruned", True)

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
                target = parts[0]
                if target in data:
                    data.pop(target, None)
                else:
                    target_low = target.lower()
                    for k in list(data.keys()):
                        if k.lower() == target_low:
                            data.pop(k, None)
            else:
                key, remaining = parts
                if key not in nested_restrictions:
                    nested_restrictions[key] = set()
                nested_restrictions[key].add(remaining)

        if not nested_restrictions:
            return data

        nested_lower = {k.lower(): rem for k, rem in nested_restrictions.items()}
        for key in list(data.keys()):
            rem_paths = nested_restrictions.get(key) or nested_lower.get(key.lower())
            if rem_paths is not None:
                val = data[key]
                if isinstance(val, dict):
                    data[key] = cls._prune_data(dict(val), rem_paths)
                elif isinstance(val, list):
                    data[key] = [
                        cls._prune_data(dict(item), rem_paths) if isinstance(item, dict) else item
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

        def resolve_ref_target(ref: str) -> dict[str, Any] | None:
            if ref.startswith("#/$defs/"):
                def_name = ref.split("/")[-1]
                target_def = defs_map.get(def_name)
                if isinstance(target_def, dict):
                    return target_def
            if hasattr(handler, "resolve_ref_schema"):
                try:
                    resolved = handler.resolve_ref_schema({"$ref": ref})
                    if isinstance(resolved, dict):
                        return resolved
                except Exception:
                    return None
            return None

        def prune_schema(
            schema: dict[str, Any],
            paths: set[str],
            visited_refs: frozenset[str] = frozenset(),
        ) -> None:
            if not isinstance(schema, dict) or not paths:
                return

            if "*" in paths:
                schema.clear()
                return

            next_visited_refs = visited_refs
            ref = schema.get("$ref")
            if isinstance(ref, str):
                if ref in visited_refs:
                    return
                target_def = resolve_ref_target(ref)
                if isinstance(target_def, dict):
                    resolved_copy = copy.deepcopy(target_def)
                    schema.pop("$ref", None)
                    for k, v in resolved_copy.items():
                        schema.setdefault(k, v)
                    next_visited_refs = visited_refs | {ref}

            for combinator in ("anyOf", "oneOf", "allOf"):
                branches = schema.get(combinator)
                if isinstance(branches, list):
                    for branch in branches:
                        if isinstance(branch, dict) and branch.get("type") != "null":
                            prune_schema(branch, paths, next_visited_refs)

            items_schema = schema.get("items")
            if isinstance(items_schema, dict):
                prune_schema(items_schema, paths, next_visited_refs)

            additional_props = schema.get("additionalProperties")
            if isinstance(additional_props, dict):
                prune_schema(additional_props, paths, next_visited_refs)

            properties = schema.get("properties")
            required = schema.get("required")

            if isinstance(properties, dict):
                prop_lower_map = {k.lower(): k for k in properties}
                nested_restrictions: dict[str, set[str]] = {}
                for path in paths:
                    parts = path.split(".", 1)
                    if len(parts) == 1:
                        actual_key = (
                            parts[0]
                            if parts[0] in properties
                            else prop_lower_map.get(parts[0].lower(), parts[0])
                        )
                        properties.pop(actual_key, None)
                        if isinstance(required, list) and actual_key in required:
                            required.remove(actual_key)
                    else:
                        key, remaining = parts
                        actual_key = (
                            key if key in properties else prop_lower_map.get(key.lower(), key)
                        )
                        if actual_key not in nested_restrictions:
                            nested_restrictions[actual_key] = set()
                        nested_restrictions[actual_key].add(remaining)

                for key, remaining_paths in nested_restrictions.items():
                    if key in properties and isinstance(properties[key], dict):
                        prune_schema(properties[key], remaining_paths, next_visited_refs)

        initial_visited: frozenset[str] = frozenset()
        root_ref = json_schema.get("$ref")
        if isinstance(root_ref, str):
            root_def = resolve_ref_target(root_ref)
            if isinstance(root_def, dict):
                initial_visited = frozenset({root_ref})
                prune_schema(root_def, relative_paths, initial_visited)

        prune_schema(json_schema, relative_paths, initial_visited)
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
