"""Opt-in bindings must preserve the same wire data as hand-authored tools."""

from copy import deepcopy
from typing import Annotated, NotRequired, TypedDict, get_type_hints

import pytest
from jsonschema import ValidationError

from toolframe_sdk import (
    AuthorizationSpec,
    MethodSpec,
    PluginDefinition,
    Requirement,
    Resource,
    ScopeSpec,
    ServiceSpec,
    validate,
)
from toolframe_sdk.mcp import APP_MIME_TYPE, bind_tool
from toolframe_sdk.typed import DeclaredService, IntRange, business_method, service_from

READ = ("books.read",)
SERVICE = "books.catalog"
UI = "ui://books/catalog.html"


class Book(TypedDict):
    title: str
    year: NotRequired[int]


class Result(TypedDict):
    items: list[Book]


class Component(TypedDict):
    selected: int


class Envelope(TypedDict):
    text: str
    structuredContent: Result
    _meta: Component


def catalog(default=50):
    class Catalog:
        @business_method(scopes=READ, read_only=True, public_api=True)
        def browse(self, limit: Annotated[int, IntRange(1, 1000)] = 1000) -> Result: ...

        @business_method(scopes=READ, read_only=True)
        def browse_tool(
            self, limit: Annotated[int, IntRange(1, 100)] = default
        ) -> Result:
            """List books for tools."""

        @business_method(scopes=READ, read_only=True)
        def component(self, book: Book) -> Envelope: ...

        def helper(self) -> str: ...

    return service_from(SERVICE, Catalog)


def definition(service, *resources):
    return PluginDefinition(
        id="books",
        factory="books:Catalog",
        authorization=AuthorizationSpec(
            scopes={
                "books.read": ScopeSpec(title="Read"),
                "books.agent": ScopeSpec(title="Agent access"),
            }
        ),
        services={service.name: service.spec},
        resources=resources,
    )


def test_bind_tool_type_hints_resolve_at_runtime():
    for hints in (
        get_type_hints(bind_tool),
        get_type_hints(bind_tool, include_extras=True),
    ):
        assert hints["service"] is DeclaredService
        assert hints["return"] is Resource


@pytest.mark.parametrize("default", [50, 25])
def test_only_the_explicit_target_drives_the_tool_and_defaults(default):
    service = catalog(default)
    assert not definition(service).resources
    tool = bind_tool(
        service,
        method="browse_tool",
        id="browse",
        title="Browse",
        description="Find books.",
    )
    manual = Resource(
        id="another",
        kind="mcp.tool",
        data={"service": SERVICE, "method": "browse"},
    )
    plugin = definition(service, manual, tool)
    assert plugin.resources == (manual, tool)
    assert PluginDefinition.model_validate_json(plugin.model_dump_json()) == plugin
    target = service.spec.methods["browse_tool"]
    assert not target.public_api
    assert target.required_scopes == READ and target.read_only
    assert target.description == "List books for tools."
    assert target.input_schema["properties"]["limit"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "default": default,
    }
    assert service.spec.methods["browse"].input_schema["properties"]["limit"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 1000,
        "default": 1000,
    }
    assert tool.model_dump(mode="json") == {
        "id": "browse",
        "kind": "mcp.tool",
        "title": "Browse",
        "required_scopes": [],
        "data": {
            "service": SERVICE,
            "method": "browse_tool",
            "description": "Find books.",
            "input_schema": target.input_schema,
            "output_schema": target.output_schema,
        },
    }
    tool.data["input_schema"]["properties"]["limit"]["default"] = 3
    assert target.input_schema["properties"]["limit"]["default"] == default


def test_binding_manual_service_adds_resource_scopes_and_preserves_method_scopes():
    target = MethodSpec(
        audience="business", required_scopes=READ, read_only=False, description="Edit."
    )
    service = DeclaredService(SERVICE, ServiceSpec(methods={"edit": target}))
    tool = bind_tool(
        service, method="edit", id="edit", required_scopes=("books.agent",)
    )
    assert tool.required_scopes == ("books.agent",)
    assert tool.data["description"] == "Edit."
    assert definition(service, tool).services[SERVICE].methods["edit"] == target
    assert target.required_scopes == READ
    assert not target.read_only and not target.public_api


def test_additional_scope_must_be_declared_by_the_resource_owner():
    service = catalog()
    tool = bind_tool(
        service, method="browse_tool", id="browse", required_scopes=("books.missing",)
    )
    with pytest.raises(ValueError, match="browse_tool.*required_scopes.*books.missing"):
        definition(service, tool)


@pytest.mark.parametrize(
    "scopes", [("system.plugins.read",), ("",), "books.agent", None]
)
def test_additional_scopes_are_business_scope_ids(scopes):
    with pytest.raises(ValueError, match="browse_tool.*required_scopes"):
        bind_tool(catalog(), method="browse_tool", id="browse", required_scopes=scopes)


@pytest.mark.parametrize(
    "method, field",
    [
        (MethodSpec(audience="internal"), "audience"),
        (
            MethodSpec(audience="system", required_scopes=("system.plugins.read",)),
            "audience",
        ),
        (
            MethodSpec(audience="business", required_scopes=("system.plugins.read",)),
            "scopes",
        ),
        (MethodSpec(audience="business", required_scopes=("",)), "scopes"),
        (MethodSpec.model_construct(audience="business", required_scopes=()), "scopes"),
    ],
)
def test_only_scoped_business_methods_can_be_bound(method, field):
    # Bypass the SDK's normal nested model validation to test the binding boundary.
    service = DeclaredService(
        SERVICE, ServiceSpec.model_construct(methods={"admin": method})
    )
    with pytest.raises(ValueError, match=rf"admin.*{field}"):
        bind_tool(service, method="admin", id="admin")


def test_unmarked_target_and_duplicate_tool_identity_are_rejected():
    service = catalog()
    with pytest.raises(ValueError, match=r"helper.*method"):
        bind_tool(service, method="helper", id="helper")
    tool = bind_tool(service, method="browse_tool", id="browse")
    manual = Resource(
        id="browse", kind="mcp.tool", data={"service": SERVICE, "method": "browse"}
    )
    with pytest.raises(ValueError, match=r"Duplicate.*browse.*browse_tool"):
        definition(service, manual, tool)


def test_narrowed_schemas_are_independent_and_keep_the_service_contract():
    service = catalog()
    target = service.spec.methods["browse_tool"]
    params = deepcopy(target.input_schema)
    params["properties"]["limit"].update(default=10, maximum=25)
    output = deepcopy(target.output_schema)
    items = output["properties"]["items"]
    items["maxItems"] = 25
    items["items"]["properties"]["title"]["minLength"] = 1
    items["items"]["required"].append("year")
    tool = bind_tool(
        service,
        method="browse_tool",
        id="browse",
        input_schema=params,
        output_schema=output,
    )
    assert tool.data["input_schema"] == params
    assert tool.data["output_schema"] == output
    params["properties"]["limit"]["maximum"] = 100
    assert target.input_schema["properties"]["limit"]["default"] == 50
    assert target.output_schema["properties"]["items"]["items"]["required"] == ["title"]
    validate(target.input_schema, {"limit": 50})
    with pytest.raises(ValidationError):
        validate(tool.data["input_schema"], {"limit": 50})
    with pytest.raises(ValidationError):
        validate(tool.data["output_schema"], {"items": [{"title": "A"}]})


@pytest.mark.parametrize(
    "key, value",
    [
        ("maximum", 200),
        ("minimum", 0),
        ("type", "number"),
        ("default", 0),
        ("maximum", 10),
        ("maximum", True),
        ("maximum", float("inf")),
        ("$ref", "#"),
    ],
)
def test_input_schema_cannot_widen_or_leave_an_invalid_default(key, value):
    service = catalog()
    params = deepcopy(service.spec.methods["browse_tool"].input_schema)
    params["properties"]["limit"][key] = value
    with pytest.raises(ValueError, match=r"browse_tool.*input_schema.*limit"):
        bind_tool(service, method="browse_tool", id="browse", input_schema=params)


@pytest.mark.parametrize("key", ["minimum", "maximum", "type", "default"])
def test_omitting_constraints_does_not_disable_them(key):
    service = catalog()
    params = deepcopy(service.spec.methods["browse_tool"].input_schema)
    del params["properties"]["limit"][key]
    with pytest.raises(ValueError, match=rf"browse_tool.*input_schema.*limit.*{key}"):
        bind_tool(service, method="browse_tool", id="browse", input_schema=params)


@pytest.mark.parametrize(
    "change",
    [
        {"additionalProperties": True},
        {"required": []},
        {"properties": {}},
        {"type": "array"},
    ],
)
def test_nested_output_schema_cannot_widen(change):
    service = catalog()
    output = deepcopy(service.spec.methods["browse_tool"].output_schema)
    output["properties"]["items"]["items"].update(change)
    with pytest.raises(ValueError, match=r"browse_tool.*output_schema.*items"):
        bind_tool(service, method="browse_tool", id="browse", output_schema=output)


def test_mcp_result_selects_only_the_public_schema_and_pairs_with_the_ui():
    service = catalog()
    target = service.spec.methods["component"]
    ui = Resource(
        id="page",
        kind="mcp.resource",
        required_scopes=READ,
        data={
            "name": "books",
            "description": "Catalog",
            "uri": UI,
            "mime_type": APP_MIME_TYPE,
            "path": "ui/index.html",
            "prefersBorder": True,
        },
    )
    tool = bind_tool(
        service, method="component", id="browse", ui_uri=UI, result_format="mcp"
    )
    assert tool.data["result_format"] == "mcp" and tool.data["ui_uri"] == UI
    assert "prefersBorder" not in tool.data
    assert (
        tool.data["output_schema"] == service.spec.methods["browse_tool"].output_schema
    )
    assert target.output_schema["required"] == ["text", "structuredContent", "_meta"]
    payload = {"items": []}
    envelope = {
        "text": "No results",
        "structuredContent": payload,
        "_meta": {"selected": 0},
    }
    validate(target.output_schema, envelope)
    validate(tool.data["output_schema"], payload)
    with pytest.raises(ValidationError):
        validate(tool.data["output_schema"], envelope)
    with pytest.raises(ValidationError):
        validate(target.output_schema, payload)
    assert definition(service, ui, tool).resources == (ui, tool)
    with pytest.raises(ValueError, match="paired"):
        definition(service, tool)
    ordinary = bind_tool(service, method="component", id="ordinary")
    assert ordinary.data["output_schema"] == target.output_schema
    assert "result_format" not in ordinary.data and "ui_uri" not in ordinary.data
    with pytest.raises(ValueError, match="component.*output_schema"):
        bind_tool(
            service,
            method="component",
            id="bad",
            result_format="mcp",
            output_schema=target.output_schema,
        )


@pytest.mark.parametrize("field", ["text", "structuredContent", "_meta"])
def test_envelope_requires_all_three_typed_fields(field):
    service = catalog()
    method = service.spec.methods["component"]
    method.output_schema["required"].remove(field)
    with pytest.raises(ValueError, match=rf"component.*output_schema.*{field}"):
        bind_tool(service, method="component", id="bad", result_format="mcp")


@pytest.mark.parametrize(
    "options, field",
    [
        ({"result_format": "mcp"}, "output_schema"),
        ({"result_format": "unknown"}, "result_format"),
        ({"ui_uri": "https://bad/"}, "ui_uri"),
        ({"description": False}, "description"),
    ],
)
def test_invalid_binding_options_report_the_target(options, field):
    with pytest.raises(ValueError, match=rf"browse_tool.*{field}"):
        bind_tool(catalog(), method="browse_tool", id="bad", **options)


def test_nullable_array_items_and_optional_properties_keep_their_restrictions():
    class Filter(TypedDict):
        title: str
        year: NotRequired[int | None]

    class Search:
        @business_method(scopes=READ, read_only=True)
        def find(self, filters: list[Filter]) -> Result: ...

    service = service_from(SERVICE, Search)
    params = deepcopy(service.spec.methods["find"].input_schema)
    items = params["properties"]["filters"]["items"]["properties"]
    items["year"]["anyOf"][0]["minimum"] = 1990
    tool = bind_tool(service, method="find", id="find", input_schema=params)
    validate(tool.data["input_schema"], {"filters": [{"title": "A", "year": None}]})
    with pytest.raises(ValidationError):
        validate(tool.data["input_schema"], {"filters": [{"title": "A", "year": 1980}]})
    items["year"]["anyOf"].append({"type": "boolean"})
    with pytest.raises(ValueError, match="find.*input_schema.*year.*anyOf"):
        bind_tool(service, method="find", id="find", input_schema=params)
    del items["year"]
    limited = bind_tool(service, method="find", id="titles", input_schema=params)
    with pytest.raises(ValidationError):
        validate(
            limited.data["input_schema"], {"filters": [{"title": "A", "year": 2010}]}
        )


def test_an_enum_override_cannot_substitute_true_for_one():
    manual = MethodSpec(
        audience="business",
        required_scopes=READ,
        input_schema={"type": "object", "properties": {"choice": {"enum": [1, 2]}}},
    )
    service = DeclaredService(SERVICE, ServiceSpec(methods={"read": manual}))
    schema = deepcopy(manual.input_schema)
    schema["properties"]["choice"]["enum"] = [1]
    assert (
        bind_tool(service, method="read", id="read", input_schema=schema).data[
            "input_schema"
        ]
        == schema
    )
    schema["properties"]["choice"]["enum"] = [True]
    with pytest.raises(ValueError, match="read.*input_schema.*choice.*enum"):
        bind_tool(service, method="read", id="read", input_schema=schema)


def test_mcp_output_restriction_applies_to_the_public_content_only():
    service = catalog()
    schema = deepcopy(service.spec.methods["browse_tool"].output_schema)
    schema["properties"]["items"]["maxItems"] = 10
    tool = bind_tool(
        service,
        method="component",
        id="small",
        result_format="mcp",
        output_schema=schema,
    )
    assert tool.data["output_schema"] == schema
    private = service.spec.methods["component"].output_schema
    assert "_meta" in private["properties"]
    assert (
        "maxItems"
        not in private["properties"]["structuredContent"]["properties"]["items"]
    )


@pytest.mark.parametrize(
    "field, change",
    [
        ("audience", {"audience": "internal", "required_scopes": ()}),
        (
            "audience",
            {"audience": "system", "required_scopes": ("system.plugins.read",)},
        ),
        ("required_scopes", {"required_scopes": ("books.agent",)}),
        ("read_only", {"read_only": False}),
        ("public_api", {"public_api": True}),
        ("description", {"description": "A different method."}),
        ("output_schema", {"output_schema": {"type": "integer"}}),
    ],
)
def test_binding_rejects_replaced_target_on_definition(field, change):
    service = catalog()
    tool = bind_tool(service, method="browse_tool", id="list")
    methods = service.spec.methods
    methods["browse_tool"] = MethodSpec(
        **(methods["browse_tool"].model_dump() | change)
    )
    with pytest.raises(ValueError, match=rf"books\.catalog/browse_tool.*{field}"):
        definition(service, tool)


def test_final_method_must_match_even_when_replaced_with_the_same_name():
    service = catalog()
    tool = bind_tool(service, method="browse_tool", id="list")
    other = catalog(default=5)
    other.spec.methods["browse_tool"].input_schema["properties"]["limit"]["maximum"] = 6
    with pytest.raises(ValueError, match=r"books\.catalog/browse_tool.*input_schema"):
        definition(other, tool)
    with pytest.raises(ValueError, match=r"books\.catalog/browse_tool.*method"):
        definition(DeclaredService(SERVICE, ServiceSpec(methods={})), tool)
    with pytest.raises(ValueError, match=r"books\.catalog/browse_tool.*version"):
        definition(
            DeclaredService(
                SERVICE, ServiceSpec(version=2, methods=service.spec.methods)
            ),
            tool,
        )


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
def test_binding_detects_in_place_mutation_even_after_deep_copy(field):
    service = catalog()
    tool = bind_tool(service, method="browse_tool", id="list").model_copy(deep=True)
    method = service.spec.methods["browse_tool"]
    if field == "input_schema":
        method.input_schema["properties"]["limit"].update(default=5, maximum=6)
    else:
        method.output_schema["properties"]["items"]["items"]["required"].append("year")
    with pytest.raises(ValueError, match=rf"books\.catalog/browse_tool.*{field}"):
        definition(service, tool)


def test_binding_keeps_the_original_contract_separate_from_restricted_schemas():
    service = catalog()
    params = deepcopy(service.spec.methods["browse_tool"].input_schema)
    params["properties"]["limit"].update(maximum=6, default=5)
    tool = bind_tool(service, method="browse_tool", id="list", input_schema=params)
    # Equivalent declarations are interchangeable, even with a distinct identity.
    equivalent = catalog()
    plugin = definition(equivalent, tool)
    hand = Resource.model_validate(tool.model_dump())
    assert plugin == definition(service, hand)
    assert plugin.model_dump_json() == definition(service, hand).model_dump_json()
    assert plugin == PluginDefinition.model_validate_json(plugin.model_dump_json())
    assert set(tool.model_dump()) == {"kind", "id", "title", "required_scopes", "data"}
    assert set(tool.data) == {
        "service",
        "method",
        "description",
        "input_schema",
        "output_schema",
    }
    assert tool == hand
    assert tool.model_dump_json() == hand.model_dump_json()
    # Matching the tool override is not enough when the method itself changed.
    equivalent.spec.methods["browse_tool"].input_schema["properties"]["limit"].update(
        default=5, maximum=6
    )
    with pytest.raises(ValueError, match="browse_tool.*input_schema"):
        definition(equivalent, tool)
    assert definition(equivalent, hand).resources == (hand,)


@pytest.mark.parametrize(
    "field", ["service", "method", "input_schema", "output_schema"]
)
def test_edits_to_a_bound_resource_cannot_retarget_or_bypass_the_binding(field):
    service = catalog()
    tool = bind_tool(service, method="browse_tool", id="list")
    tool.data[field] = {"service": "elsewhere", "method": "browse"}.get(field, {})
    with pytest.raises(ValueError, match=rf"books\.catalog/browse_tool.*{field}"):
        definition(service, tool)


def test_bound_external_service_requires_a_matching_dependency():
    service = catalog()
    tool = bind_tool(service, method="browse_tool", id="list")
    options = {
        "id": "reader",
        "factory": "reader:Reader",
        "authorization": AuthorizationSpec(),
        "resources": (tool,),
    }
    with pytest.raises(ValueError, match=r"books\.catalog/browse_tool.*service"):
        PluginDefinition(**options)
    with pytest.raises(ValueError, match=r"books\.catalog/browse_tool.*version"):
        PluginDefinition(
            **options, requires={"books": Requirement(service=SERVICE, version=2)}
        )
    external = PluginDefinition(
        **options, requires={"books": Requirement(service=SERVICE, optional=True)}
    )
    assert external.resources == (tool,)
    assert PluginDefinition.model_validate_json(external.model_dump_json()) == external
    manual = Resource.model_validate(tool.model_dump())
    assert PluginDefinition(**(options | {"resources": (manual,)})).resources == (
        manual,
    )


def test_extra_scopes_check_the_catalog_category_only_for_generated_bindings():
    service = catalog()
    tool = bind_tool(
        service, method="browse_tool", id="list", required_scopes=("books.admin",)
    )
    options = {
        "id": "books",
        "kind": "provider",
        "provider_kind": "dashboard",
        "factory": "books:Catalog",
        "services": {service.name: service.spec},
        "authorization": AuthorizationSpec(
            scopes={
                "books.read": ScopeSpec(title="Read"),
                "books.admin": ScopeSpec(title="Administration", category="system"),
            }
        ),
    }
    with pytest.raises(
        ValueError,
        match=r"books\.catalog/browse_tool.*required_scopes.*books.admin.*business",
    ):
        PluginDefinition(**options, resources=(tool,))
    hand = Resource.model_validate(tool.model_dump())
    assert PluginDefinition(**options, resources=(hand,)).resources == (hand,)


class LookupResult(TypedDict):
    match: Book | None


class Lookup:
    @business_method(scopes=READ, read_only=True)
    def find(self, found: bool) -> Book | None:
        return {"title": "A"} if found else None

    @business_method(scopes=READ, read_only=True)
    def nothing(self) -> None:
        return None

    @business_method(scopes=READ, read_only=True)
    def wrapped(self, query: str | None = None) -> LookupResult:
        return {"match": self.find(bool(query))}


@pytest.mark.parametrize("method", ["find", "nothing"])
def test_explicit_top_level_null_is_valid_for_services_but_not_generated_tools(method):
    service = service_from(SERVICE, Lookup)
    target = definition(service).services[SERVICE].methods[method]
    validate(target.output_schema, None)
    with pytest.raises(
        ValueError,
        match=rf"books\.catalog/{method}.*output_schema.*null.*object.*field",
    ):
        bind_tool(service, method=method, id=method)
    manual = Resource(
        id=method,
        kind="mcp.tool",
        data={
            "service": SERVICE,
            "method": method,
            "output_schema": target.output_schema,
        },
    )
    assert definition(service, manual).resources == (manual,)


def test_nested_nulls_and_nullable_arguments_remain_valid_for_generated_tools():
    service = service_from(SERVICE, Lookup)
    tool = bind_tool(service, method="wrapped", id="lookup")
    assert definition(service, tool).resources == (tool,)
    validate(tool.data["input_schema"], {"query": None})
    validate(tool.data["output_schema"], Lookup().wrapped())
    validate(tool.data["output_schema"], Lookup().wrapped("A"))
    with pytest.raises(ValidationError):
        validate(tool.data["output_schema"], None)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": ["object", "null"]},
        {"anyOf": [{"type": "null"}, {"type": "object"}]},
        {"oneOf": [{"type": "object"}, {"type": "null"}]},
        {"const": None},
        {"enum": [None, "missing"]},
    ],
)
def test_explicit_null_in_a_handwritten_method_also_blocks_binding(schema):
    method = MethodSpec(audience="business", required_scopes=READ, output_schema=schema)
    service = DeclaredService(SERVICE, ServiceSpec(methods={"find": method}))
    with pytest.raises(ValueError, match="find.*output_schema.*null"):
        bind_tool(service, method="find", id="find")


def test_tool_output_override_cannot_declare_null_for_an_open_method():
    service = DeclaredService(
        SERVICE,
        ServiceSpec(
            methods={
                "find": MethodSpec(audience="business", required_scopes=READ),
            }
        ),
    )
    assert bind_tool(service, method="find", id="legacy").data["output_schema"] == {}
    with pytest.raises(ValueError, match="find.*output_schema.*null"):
        bind_tool(service, method="find", id="find", output_schema={"type": "null"})


def bind_output(schema):
    target = MethodSpec(audience="business", required_scopes=READ, output_schema=schema)
    service = DeclaredService(SERVICE, ServiceSpec(methods={"lookup": target}))
    return bind_tool(service, method="lookup", id="lookup")


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"type": "null"}]},
        pytest.param({"not": {"not": {"type": "null"}}}, id="double-negation"),
        {"allOf": [{"type": ["null", "object"]}, {"description": "Optional result"}]},
        {"$defs": {"absent": {"type": "null"}}, "$ref": "#/$defs/absent"},
        {"$defs": {"a/b~c": {"const": None}}, "$ref": "#/$defs/a~1b~0c"},
        {"$defs": {"no match": {"type": "null"}}, "$ref": "#/$defs/no%20match"},
        {"definitions": {"missing": {"enum": [None]}}, "$ref": "#/definitions/missing"},
        {
            "$defs": {
                "nullable": {"anyOf": [{"type": "object"}, {"type": "null"}]},
                "result": {"$ref": "#/$defs/nullable"},
            },
            "allOf": [{"$ref": "#/$defs/result"}, {"not": {"type": "integer"}}],
        },
    ],
)
def test_explicit_null_via_local_references_and_intersections(schema):
    validate(schema, None)
    with pytest.raises(
        ValueError, match=r"books\.catalog/lookup.output_schema.*null.*object.*field"
    ):
        bind_output(schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": ["object", "null"], "not": {"type": "null"}},
        {"allOf": [{"type": ["object", "null"]}, {"type": "object"}]},
        {"allOf": [{"type": ["object", "null"]}, {"not": {"const": None}}]},
        {"allOf": [{"anyOf": [False, {"type": "object"}]}, {"enum": [None, {}]}]},
        {
            "$defs": {"maybe": {"type": ["object", "null"]}},
            "$ref": "#/$defs/maybe",
            "type": "object",
        },
        {
            "$defs": {"maybe": {"type": ["object", "null"]}},
            "$ref": "#/$defs/maybe",
            "not": {"type": "null"},
        },
        {"oneOf": [{"type": ["object", "null"]}, {"type": "null"}]},
        {"type": ["object", "null"], "enum": [{}]},
        {
            "$defs": {"missing": {"type": "null"}},
            "type": "object",
            "properties": {"note": {"$ref": "#/$defs/missing"}},
        },
    ],
)
def test_legitimate_combinations_that_exclude_null_keep_their_schema(schema):
    validate(schema, {})
    with pytest.raises(ValidationError):
        validate(schema, None)
    assert bind_output(schema).data["output_schema"] == schema


def test_null_check_never_retrieves_remote_references_or_expands_unbounded_graphs(
    monkeypatch,
):
    import socket

    def no_network(*args, **kwargs):
        raise AssertionError("Tool binding must not fetch schemas")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    cyclic = {"$defs": {"loop": {"$ref": "#/$defs/loop"}}, "$ref": "#/$defs/loop"}
    graph = {"leaf": {"type": "object"}}
    for index in range(50):
        ref = f"#/$defs/{index - 1 if index else 'leaf'}"
        graph[str(index)] = {"allOf": [{"$ref": ref}, {"$ref": ref}]}
    for schema in [
        cyclic,
        {"$ref": "#"},
        {"$ref": "https://schemas.invalid/result.json"},
        {"$ref": "#/$defs/unknown"},
        {"$defs": graph, "$ref": "#/$defs/49"},
        {"allOf": [{"type": "null"}, *([True] * 150)]},
        {"type": ["object", "null"], "if": True, "then": {"type": "object"}},
        {
            "$defs": {"child": {"type": "null"}},
            "type": "array",
            "items": {"$ref": "#/$defs/child"},
        },
    ]:
        assert bind_output(schema).data["output_schema"] == schema
