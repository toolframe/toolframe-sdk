from __future__ import annotations

from functools import wraps
from typing import Annotated, Any, NotRequired, Required, TypedDict

import pytest
from jsonschema import ValidationError

from toolframe_sdk import (
    AuthorizationSpec,
    MethodSpec,
    Plugin,
    PluginDefinition,
    ScopeSpec,
    ServiceSpec,
    validate,
)
from toolframe_sdk.typed import (
    DeclaredService,
    Description,
    IntRange,
    business_method,
    service_from,
)

READ = ("notes.read",)
Positive = Annotated[int, IntRange(1)]


class Row(TypedDict):
    id: Positive
    score: float
    label: str


class Page(TypedDict):
    items: list[Row]
    count: Annotated[int, IntRange(0)]


class Notes(Plugin):
    @business_method(scopes=READ, read_only=True, public_api=True)
    async def browse(self, limit: Annotated[int, IntRange(1, 100)] = 50) -> Page:
        """List notes."""
        return {"items": [], "count": 0}

    @business_method(
        scopes=("notes.write",), read_only=False, description="Add a note."
    )
    async def add(self, *, label: str, score: float) -> Row:
        return {"id": 1, "label": label, "score": score}

    async def invoke(self, service, method, params):
        return "custom dispatch"

    def helper(self):
        raise AssertionError("Unmarked helper should never be called")

    @property
    def details(self):
        raise AssertionError("Descriptors should never be evaluated")


def test_declared_service_serializes_like_handwritten_specs():
    row = {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "minimum": 1},
            "score": {"type": "number"},
            "label": {"type": "string"},
        },
        "required": ["id", "score", "label"],
        "additionalProperties": False,
    }
    page = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": row},
            "count": {"type": "integer", "minimum": 0},
        },
        "required": ["items", "count"],
        "additionalProperties": False,
    }
    manual = ServiceSpec(
        version=2,
        methods={
            "browse": MethodSpec(
                audience="business",
                required_scopes=READ,
                public_api=True,
                read_only=True,
                description="List notes.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "default": 50,
                        }
                    },
                    "additionalProperties": False,
                },
                output_schema=page,
            ),
            "add": MethodSpec(
                audience="business",
                required_scopes=("notes.write",),
                description="Add a note.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "score": {"type": "number"},
                    },
                    "required": ["label", "score"],
                    "additionalProperties": False,
                },
                output_schema=row,
            ),
        },
    )
    service = service_from("notes.api", Notes, version=2)
    assert service == DeclaredService("notes.api", manual)
    assert service.spec.model_dump(mode="json") == manual.model_dump(mode="json")
    definition = PluginDefinition(
        id="notes",
        factory="notes:Notes",
        authorization=AuthorizationSpec(
            scopes={
                "notes.read": ScopeSpec(title="Read"),
                "notes.write": ScopeSpec(title="Add"),
            }
        ),
        services={service.name: service.spec},
    )
    assert not definition.resources
    assert (
        PluginDefinition.model_validate_json(definition.model_dump_json()) == definition
    )


async def test_registration_does_not_wrap_invoke_or_discover_other_methods():
    original = Notes.invoke
    service = service_from(
        "notes.api", Notes, methods={"manual": MethodSpec(audience="internal")}
    )
    assert list(service.spec.methods) == ["manual", "browse", "add"]
    assert Notes.invoke is original
    assert await Notes.invoke(None, service.name, "browse", {}) == "custom dispatch"

    class Child(Notes):
        async def add(self): ...

        @wraps(Notes.browse)
        async def helper_copy(self): ...

    assert service_from("notes.child", Child).spec.methods == {}


class BaseFilter(TypedDict, total=False):
    archived: bool
    query: Required[str]


class Filter(BaseFilter):
    group: str | None
    cursor: NotRequired[Annotated[Positive, Description("Start after this ID.")]]
    aliases: Annotated[NotRequired[list[str | None]], Description("Alternate labels.")]


class Search:
    @business_method(scopes=READ, read_only=True)
    def find(
        self,
        filters: list[Filter],
        *,
        first: Annotated[int | None, IntRange(1), Description("Start here.")] = None,
    ) -> Filter | None: ...


def test_required_and_nullable_are_independent_even_with_postponed_annotations():
    method = service_from("notes.api", Search).spec.methods["find"]
    schema = method.input_schema
    assert schema["required"] == ["filters"]
    nested = schema["properties"]["filters"]["items"]
    assert nested["required"] == ["query", "group"]
    assert nested["properties"]["cursor"] == {
        "type": "integer",
        "minimum": 1,
        "description": "Start after this ID.",
    }
    assert nested["properties"]["aliases"]["description"] == "Alternate labels."
    assert schema["properties"]["first"]["description"] == "Start here."
    assert schema["properties"]["first"]["default"] is None
    valid = {"query": "books", "group": None}
    validate(schema, {"filters": [valid]})
    validate(schema, {"filters": [valid | {"aliases": ["aaa", None]}], "first": None})
    validate(method.output_schema, None)
    validate(method.output_schema, valid)
    for invalid in [
        {},
        {"filters": [{"query": "books"}]},
        {"filters": [{"group": None}]},
        {"filters": [valid | {"cursor": None}]},
        {"filters": [valid | {"cursor": 0}]},
        {"filters": [valid | {"archived": 1}]},
        {"filters": [valid | {"extra": 2}]},
        {"filters": [valid], "first": 0},
        {"filters": [valid], "extra": "bad"},
    ]:
        with pytest.raises(ValidationError):
            validate(schema, invalid)


@pytest.mark.parametrize(
    "options, field",
    [
        ({"read_only": True}, "scopes"),
        ({"scopes": (), "read_only": True}, "scopes"),
        ({"scopes": "notes.read", "read_only": True}, "scopes"),
        ({"scopes": (" ",), "read_only": True}, "scopes"),
        ({"scopes": ("system.plugins.read",), "read_only": True}, "scopes"),
        ({"scopes": READ}, "read_only"),
        ({"scopes": READ, "read_only": 0}, "read_only"),
        ({"scopes": READ, "read_only": True, "public_api": "false"}, "public_api"),
    ],
)
def test_explicit_scopes_and_effects(options, field):
    with pytest.raises(ValueError, match=rf"Bad\.read.*{field}"):

        class Bad:
            @business_method(**options)
            def read(self) -> str: ...

        service_from("notes.api", Bad)


def test_definition_reports_the_undeclared_method_scope():
    service = service_from("notes.api", Notes)
    with pytest.raises(ValueError, match=r"browse.*required_scopes.*notes.read"):
        PluginDefinition(
            id="notes",
            factory="notes:Notes",
            authorization=AuthorizationSpec(),
            services={service.name: service.spec},
        )


class Unsupported(TypedDict):
    items: list[set[str]]


class Recursive(TypedDict):
    child: NotRequired[Recursive]


@pytest.mark.parametrize(
    "annotation",
    [
        Any,
        bytes,
        dict,
        list,
        set[int],
        str | int,
        "Unknown",
        Annotated[str, IntRange(0)],
        Annotated[int, IntRange(3, 1)],
        Annotated[int, IntRange(True)],
        Annotated[str, "unknown"],
    ],
)
def test_unsupported_or_ambiguous_parameter_fails_with_its_location(annotation):
    class Bad:
        @business_method(scopes=READ, read_only=True)
        def read(self, value) -> str: ...

    Bad.read.__annotations__["value"] = annotation
    with pytest.raises(ValueError, match=r"Bad\.read.*value"):
        service_from("notes.api", Bad)


def missing(self, value) -> str: ...
def positional(self, value: int, /) -> str: ...
def variadic(self, *args: int) -> str: ...
def keywords(self, **kwargs: int) -> str: ...
def receiver(value: int) -> str: ...


@pytest.mark.parametrize(
    "function, field",
    [
        (missing, "value"),
        (positional, "value"),
        (variadic, "args"),
        (keywords, "kwargs"),
        (receiver, "self"),
    ],
)
def test_invalid_signature(function, field):
    method = business_method(scopes=READ, read_only=True)(function)
    with pytest.raises(ValueError, match=rf"{function.__name__}.*{field}"):
        service_from("notes.api", type("Bad", (), {function.__name__: method}))


@pytest.mark.parametrize(
    "annotation, default",
    [(Positive, 0), (int, True), (float, float("nan")), (int, None), (str, object())],
)
def test_invalid_default(annotation, default):
    class Bad:
        @business_method(scopes=READ, read_only=True)
        def read(self, value=default) -> str: ...

    Bad.read.__annotations__["value"] = annotation
    with pytest.raises(ValueError, match=r"Bad\.read.*value.*default"):
        service_from("notes.api", Bad)


@pytest.mark.parametrize("descriptor", [classmethod, staticmethod])
def test_class_and_static_methods_are_not_instance_methods(descriptor):
    class Bad:
        @descriptor
        @business_method(scopes=READ, read_only=True)
        def read(self) -> str: ...

    with pytest.raises(ValueError, match=r"Bad\.read.*instance"):
        service_from("notes.api", Bad)


@pytest.mark.parametrize(
    "result, field",
    [(None, "return"), (Unsupported, "return.items"), (Recursive, "return.child")],
)
def test_unsupported_return_type_reports_nested_location(result, field):
    class Bad:
        @business_method(scopes=READ, read_only=True)
        def read(self): ...

    if result is not None:
        Bad.read.__annotations__["return"] = result
    with pytest.raises(ValueError, match=rf"Bad\.read.*{field}"):
        service_from("notes.api", Bad)


def test_duplicate_methods_are_rejected_instead_of_overwriting_permissions():
    with pytest.raises(ValueError, match=r"Duplicate.*browse"):
        service_from(
            "notes.api", Notes, methods={"browse": MethodSpec(audience="internal")}
        )
    with pytest.raises(ValueError, match=r"Duplicate.*read"):

        class Bad:
            @business_method(scopes=READ, read_only=True)
            @business_method(scopes=READ, read_only=True)
            def read(self) -> str: ...

        service_from("notes.api", Bad)
