"""Opt-in declarations for existing Toolframe services and dispatchers."""

import inspect
import re
from annotationlib import Format
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import (
    Annotated,
    Any,
    NotRequired,
    Required,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from jsonschema import ValidationError

from .contracts import MethodSpec, Requirement, ServiceSpec, validate


# Annotated caches equal metadata. Keep e.g. IntRange(True) distinct from
# IntRange(1) so validation can report the offending function and field.
@dataclass(frozen=True, eq=False)
class IntRange:
    """Inclusive bounds for an Annotated integer."""

    minimum: int | None = None
    maximum: int | None = None


@dataclass(frozen=True)
class Description:
    """Field documentation for an Annotated type."""

    text: str


@dataclass(frozen=True)
class DeclaredService:
    """A name and an ordinary ServiceSpec, ready for PluginDefinition.services."""

    name: str
    spec: ServiceSpec

    def __post_init__(self):
        Requirement(service=self.name, version=self.spec.version)


@dataclass(frozen=True)
class _BusinessMethod:
    function: Callable
    scopes: tuple[str, ...]
    read_only: bool
    public_api: bool
    description: str


def _business_scopes(scopes, path: str) -> tuple[str, ...]:
    if not isinstance(scopes, (list, tuple)) or any(
        not isinstance(scope, str)
        or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", scope)
        or scope.startswith("system.")
        for scope in scopes
    ):
        raise ValueError(f"{path} must contain business scope IDs")
    return tuple(scopes)


def business_method[F: Callable](
    *,
    scopes: tuple[str, ...] = (),
    read_only: bool | None = None,
    public_api: bool = False,
    description: str | None = None,
) -> Callable[[F], F]:
    """Mark an instance method for service_from without wrapping it or publishing a tool."""

    def mark(function: F) -> F:
        name = function.__qualname__
        if not inspect.isfunction(function):
            raise ValueError(f"{name} must be an instance method")
        if hasattr(function, "__toolframe_business_method__"):
            raise ValueError(f"Duplicate business method declaration for {name}")
        required = _business_scopes(scopes, f"{name}.scopes")
        if not required:
            raise ValueError(f"{name}.scopes requires at least one business scope")
        if type(read_only) is not bool:
            raise ValueError(f"{name}.read_only must be an explicit boolean")
        if type(public_api) is not bool:
            raise ValueError(f"{name}.public_api must be a boolean")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"{name}.description must be a string")
        function.__toolframe_business_method__ = _BusinessMethod(
            function,
            required,
            read_only,
            public_api,
            inspect.cleandoc(function.__doc__ or "")
            if description is None
            else description,
        )
        return function

    return mark


def _object(properties, required):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    schema["additionalProperties"] = False
    return schema


def _annotate(schema, metadata, path):
    for option in metadata:
        match option:
            case Description():
                if "description" in schema or not isinstance(option.text, str):
                    raise ValueError(f"{path} needs a single string Description")
                schema["description"] = option.text
            case IntRange():
                target = schema["anyOf"][0] if "anyOf" in schema else schema
                low, high = option.minimum, option.maximum
                if (
                    target.get("type") != "integer"
                    or "minimum" in target
                    or "maximum" in target
                    or (low is None and high is None)
                    or (low is not None and type(low) is not int)
                    or (high is not None and type(high) is not int)
                    or (low is not None and high is not None and low > high)
                ):
                    raise ValueError(f"{path} needs one valid IntRange on an integer")
                if low is not None:
                    target["minimum"] = low
                if high is not None:
                    target["maximum"] = high
            case _:
                raise ValueError(f"{path} has unsupported Annotated metadata")
    return schema


def _field(annotation, path, ancestors, required):
    # Postponed annotations can leave TypedDict.__required_keys__ unaware
    # of Required and NotRequired, including qualifiers inside Annotated.
    metadata = []
    while get_origin(annotation) in (Annotated, Required, NotRequired):
        origin = get_origin(annotation)
        annotation, *options = get_args(annotation)
        if origin is Annotated:
            metadata.extend(options)
        else:
            required = origin is Required
    return _annotate(_schema(annotation, path, ancestors), metadata, path), required


def _schema(annotation, path: str, ancestors=()) -> dict[str, Any]:
    if annotation is inspect.Signature.empty:
        raise ValueError(f"{path} needs a type annotation")
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        return _annotate(_schema(args[0], path, ancestors), args[1:], path)
    if origin is Union and len(args) == 2 and type(None) in args:
        value = next(arg for arg in args if arg is not type(None))
        return {"anyOf": [_schema(value, path, ancestors), {"type": "null"}]}
    if origin is list and len(args) == 1:
        return {"type": "array", "items": _schema(args[0], f"{path}[]", ancestors)}
    if is_typeddict(annotation):
        if annotation in ancestors:
            raise ValueError(f"{path} has a recursive TypedDict")
        properties, required = {}, []
        fields = get_type_hints(
            annotation, include_extras=True, format=Format.FORWARDREF
        )
        for key, field in fields.items():
            properties[key], mandatory = _field(
                field,
                f"{path}.{key}",
                (*ancestors, annotation),
                key in annotation.__required_keys__,
            )
            if mandatory:
                required.append(key)
        return _object(properties, required)
    for python, json_type in (
        (int, "integer"),
        (float, "number"),
        (bool, "boolean"),
        (str, "string"),
        (type(None), "null"),
    ):
        if annotation is python:
            return {"type": json_type}
    raise ValueError(f"{path} has unsupported type {annotation!r}")


def _method(declaration: _BusinessMethod) -> MethodSpec:
    function = declaration.function
    name = function.__qualname__
    signature = inspect.signature(
        function, follow_wrapped=False, annotation_format=Format.FORWARDREF
    )
    hints = get_type_hints(function, include_extras=True, format=Format.FORWARDREF)
    parameters = iter(signature.parameters.values())
    receiver = next(parameters, None)
    if (
        not receiver
        or receiver.name != "self"
        or receiver.kind
        not in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ):
        raise ValueError(f"{name} must start with self")
    properties, required = {}, []
    for param in parameters:
        path = f"{name}.{param.name}"
        if param.kind not in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            raise ValueError(f"{path} must accept a named argument")
        schema = _schema(hints.get(param.name, param.empty), path)
        if param.default is param.empty:
            required.append(param.name)
        else:
            try:
                validate(schema, param.default)
            except (ValidationError, ValueError, TypeError) as error:
                raise ValueError(f"{path} has an invalid JSON default") from error
            schema["default"] = deepcopy(param.default)
        properties[param.name] = schema
    return MethodSpec(
        audience="business",
        required_scopes=declaration.scopes,
        read_only=declaration.read_only,
        public_api=declaration.public_api,
        description=declaration.description,
        input_schema=_object(properties, required),
        output_schema=_schema(hints.get("return", signature.empty), f"{name}.return"),
    )


def service_from(
    name: str,
    cls: type,
    *,
    version: int = 1,
    methods: Mapping[str, MethodSpec] | None = None,
) -> DeclaredService:
    """Collect only methods explicitly marked on this class, plus manual specs."""
    specs = dict(methods or {})
    for key, member in vars(cls).items():
        function = (
            member.__func__
            if isinstance(member, (classmethod, staticmethod))
            else member
        )
        if not inspect.isfunction(function):
            continue
        marker = getattr(function, "__toolframe_business_method__", None)
        # functools.wraps copies the function dictionary, including our marker.
        if not isinstance(marker, _BusinessMethod) or marker.function is not function:
            continue
        if member is not function:
            raise ValueError(f"{function.__qualname__} must be an instance method")
        if key != function.__name__ or key in specs:
            raise ValueError(
                f"Duplicate or aliased method {function.__qualname__} at {key}"
            )
        specs[key] = _method(marker)
    return DeclaredService(name, ServiceSpec(version=version, methods=specs))
