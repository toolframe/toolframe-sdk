"""Conservative schema restrictions for explicit MCP bindings."""

import json
from copy import deepcopy
from urllib.parse import unquote

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from .contracts import validate

_BOUNDS = (
    ("minimum", "maximum"),
    ("minLength", "maxLength"),
    ("minItems", "maxItems"),
)
_KEYWORDS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "anyOf",
    "description",
    "title",
    "default",
    "enum",
    *(key for pair in _BOUNDS for key in pair),
}


class _UnknownNullability(Exception):
    """The result needs more than a bounded, local check."""


def _local_definition(root: dict, ref: str):
    if len(ref) > 1024 or not ref.startswith("#/"):
        raise _UnknownNullability
    try:
        parts = unquote(ref[2:], errors="strict").split("/")
    except UnicodeDecodeError as error:
        raise _UnknownNullability from error
    if len(parts) != 2 or parts[0] not in ("$defs", "definitions"):
        raise _UnknownNullability
    name = parts[1].replace("~1", "/").replace("~0", "~")
    return root.get(parts[0], {}).get(name)


def _declares_null(schema: dict) -> bool:
    # Project only constraints on the root value. The validator never receives
    # references, fields, array items, or unused definitions to resolve.
    remaining = 128
    explicit = False

    def project(node, trail=(), *, positive=True):
        nonlocal remaining, explicit
        if not remaining or len(trail) >= 16 or id(node) in trail:
            raise _UnknownNullability
        remaining -= 1
        if isinstance(node, bool):
            return node
        if not isinstance(node, dict) or (trail and "$id" in node):
            raise _UnknownNullability
        if any(key in node for key in ("if", "$dynamicRef", "$recursiveRef")):
            raise _UnknownNullability

        kind = node.get("type")
        if positive and (
            kind == "null"
            or (isinstance(kind, list) and "null" in kind)
            or node.get("const", False) is None
            or None in node.get("enum", ())
        ):
            explicit = True

        probe = {k: node[k] for k in ("type", "const", "enum") if k in node}
        trail = (*trail, id(node))
        for key in ("allOf", "anyOf", "oneOf"):
            if key in node:
                probe[key] = [
                    project(part, trail, positive=positive) for part in node[key]
                ]
        if "not" in node:
            probe["not"] = project(node["not"], trail, positive=not positive)
        if "$ref" in node:
            target = _local_definition(schema, node["$ref"])
            probe.setdefault("allOf", []).append(
                project(target, trail, positive=positive)
            )
        return probe

    try:
        probe = project(schema)
    except _UnknownNullability:
        return False
    return explicit and Draft202012Validator(probe).is_valid(None)


def check_tool_result(schema: dict, path: str) -> None:
    if _declares_null(schema):
        raise ValueError(
            f"{path} permits a top-level null, which MCP tools cannot return. "
            "Wrap the optional value in an object field."
        )


def public_output(schema: dict, path: str) -> dict:
    """Extract an inline public result without exporting the component envelope."""
    if schema.get("type") != "object":
        raise ValueError(f"{path} must describe the complete MCP result object")
    fields = schema.get("properties", {})
    expected = {"text": "string", "structuredContent": "object", "_meta": "object"}
    for name, kind in expected.items():
        field = fields.get(name)
        if (
            name not in schema.get("required", ())
            or not isinstance(field, dict)
            or field.get("type") != kind
        ):
            raise ValueError(f"{path}.{name} must be a required {kind}")
    if fields.keys() != expected.keys():
        raise ValueError(f"{path} has unexpected MCP result fields")
    return fields["structuredContent"]


def _enum_values(values):
    # Python treats True and 1 as equal. JSON Schema does not.
    return {json.dumps(value, sort_keys=True, allow_nan=False) for value in values}


def _check_restriction(base, schema, path):
    # Only recurse through positions where tightening a child also tightens
    # its parent. General JSON Schema implication is outside this helper.
    if schema is None or isinstance(base, bool) or isinstance(schema, bool):
        raise ValueError(f"{path} must retain an inline schema")
    unsupported = (base.keys() | schema.keys()) - _KEYWORDS
    if unsupported:
        raise ValueError(f"{path} cannot narrow {sorted(unsupported)}")
    if "type" in base and schema.get("type") != base["type"]:
        raise ValueError(f"{path}.type must match the method")
    for lower, upper in _BOUNDS:
        if lower in base and (lower not in schema or schema[lower] < base[lower]):
            raise ValueError(f"{path}.{lower} cannot be lowered or removed")
        if upper in base and (upper not in schema or schema[upper] > base[upper]):
            raise ValueError(f"{path}.{upper} cannot be raised or removed")
        if lower in schema and upper in schema and schema[lower] > schema[upper]:
            raise ValueError(f"{path}.{lower} cannot exceed {upper}")
    if "enum" in base and (
        "enum" not in schema
        or not _enum_values(schema["enum"]) <= _enum_values(base["enum"])
    ):
        raise ValueError(f"{path}.enum cannot expand the method choices")

    original, proposed = base.get("properties", {}), schema.get("properties", {})
    before, after = (
        base.get("additionalProperties", True),
        schema.get("additionalProperties", True),
    )
    if type(before) is not bool or type(after) is not bool or (not before and after):
        raise ValueError(
            f"{path}.additionalProperties must preserve object restrictions"
        )
    required = set(schema.get("required", ()))
    if not set(base.get("required", ())) <= required or (
        not after and not required <= proposed.keys()
    ):
        raise ValueError(f"{path}.required must retain all required properties")
    if after and original.keys() - proposed.keys():
        raise ValueError(f"{path}.properties cannot drop constraints on an open object")
    for key, field in proposed.items():
        if key not in original and not before:
            raise ValueError(f"{path}.{key} is not a method property")
        _check_restriction(original.get(key, {}), field, f"{path}.{key}")
    if "items" in base or "items" in schema:
        _check_restriction(base.get("items", {}), schema.get("items"), f"{path}.items")
    variants = base.get("anyOf", [])
    alternatives = schema.get("anyOf", [])
    if len(variants) != len(alternatives):
        raise ValueError(f"{path}.anyOf must preserve the method alternatives")
    for index, (original, proposed) in enumerate(
        zip(variants, alternatives, strict=True)
    ):
        _check_restriction(original, proposed, f"{path}.anyOf[{index}]")

    if "default" in base and "default" not in schema:
        raise ValueError(f"{path}.default must be supplied")
    if "default" in schema:
        try:
            validate(schema, schema["default"])
        except (ValidationError, TypeError, ValueError) as error:
            raise ValueError(f"{path}.default violates the tool schema") from error


def tool_schema(base: dict, override: dict | None, path: str) -> dict:
    if override is None:
        return deepcopy(base)
    try:
        Draft202012Validator.check_schema(override)
    except SchemaError as error:
        location = ".".join(map(str, error.absolute_path))
        raise ValueError(f"{path}.{location} is not a valid JSON Schema") from error
    _check_restriction(base, override, path)
    try:
        json.dumps(override, allow_nan=False)
    except (ValueError, TypeError) as error:
        raise ValueError(f"{path} must be finite JSON") from error
    return deepcopy(override)
