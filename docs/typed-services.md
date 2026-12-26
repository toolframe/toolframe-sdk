# Declare a service from Python types

Use `toolframe_sdk.typed` to build an ordinary `ServiceSpec` from selected
methods. A plugin can use these declarations on their own or alongside
handwritten specs. The helper needs only the SDK. Existing plugins can keep
their definitions and dispatch code.

## Define the service

Save this example as `notes.py`. It keeps notes in memory for the lifetime of
one worker. Only `browse` opts into the public HTTP API.

```python
from typing import Annotated, NotRequired, TypedDict

from toolframe_sdk import (
    AuthorizationSpec, Plugin, PluginDefinition, PluginError, ScopeSpec,
)
from toolframe_sdk.typed import Description, IntRange, business_method, service_from


class Note(TypedDict):
    title: str
    body: NotRequired[str]


class Page(TypedDict):
    items: list[Note]


class Notes(Plugin):
    async def activate(self):
        self.items: list[Note] = []

    @business_method(scopes=("notes.read",), read_only=True, public_api=True)
    async def browse(
        self,
        limit: Annotated[int, IntRange(1, 100), Description("Maximum notes.")] = 20,
    ) -> Page:
        """List the most recent notes."""
        return {"items": self.items[-limit:]}

    @business_method(scopes=("notes.write",), read_only=False)
    async def add(self, title: str, body: str | None = None) -> Note:
        """Add a note."""
        note: Note = {"title": title}
        if body is not None:
            note["body"] = body
        self.items.append(note)
        return note

    async def invoke(self, service, method, params):
        if service == notes.name:
            if method == "browse":
                return await self.browse(**params)
            if method == "add":
                return await self.add(**params)
        raise PluginError("method_not_found", f"Unknown method {service}/{method}")


notes = service_from("notes.api", Notes)
plugin = PluginDefinition(
    id="notes",
    factory="notes:Notes",
    authorization=AuthorizationSpec(scopes={
        "notes.read": ScopeSpec(title="Read notes"),
        "notes.write": ScopeSpec(title="Add notes"),
    }),
    services={notes.name: notes.spec},
)
```

`@business_method` marks an instance method and returns the same function.
`service_from` reads only marked methods defined directly on the supplied class.
Inherited methods, unmarked helpers and lifecycle hooks stay out of the service.
Keep the plugin's `invoke` routing, business validation and persistence code.
The helper does not wrap calls, convert arguments or publish resources.

Declare at least one business scope and a boolean `read_only` on each method.
The plugin must declare those scopes in its [authorization catalog](contracts.md#authorization-and-publication).
`public_api` defaults to `False`. A method's docstring supplies its description
unless the decorator specifies `description`.

## Model JSON inputs and results

Use named parameters and annotate the return type. Define types at module
scope so postponed annotations can resolve when the plugin builds its definition.

| Declaration | JSON contract |
| --- | --- |
| `str`, `bool`, `int`, `float`, `None` | String, boolean, integer, number, null |
| `Annotated[int, IntRange(1, 100)]` | Inclusive bounds. Either bound may be omitted by keyword. |
| `Annotated[str, Description("Note title.")]` | A field description |
| `list[T]` | Array with typed items |
| `TypedDict` | Inline object with declared properties and no extra keys |
| `Required[T]`, `NotRequired[T]`, `total=False` | Control the presence of keys in a `TypedDict` |
| `T \| None` | A value of type `T` or JSON null |

A parameter is required unless it has a default. For example, `body: str | None`
requires the caller to supply a value, which can be null. Adding `= None`
also permits omission. In the result, `body: NotRequired[str]` permits omission
and requires a string whenever the key is present.

Defaults must be finite JSON values that satisfy the generated schema. The
builder rejects unsupported annotations, including `Any`, recursive objects,
arbitrary unions and open dictionaries. Use handwritten `MethodSpec` values for
other schemas and for internal or system methods. Pass them in
`service_from("notes.api", Notes, version=1, methods={"status": status_spec})`.
A name collision is an error. Keep dispatch for those methods in `invoke` too.

## Bind one method to MCP

To expose a tool, create a `Resource` explicitly. Add this after the
`service_from` call above and pass `resources=(browse_tool,)` to
`PluginDefinition`.

```python
from toolframe_sdk.mcp import bind_tool

browse_tool = bind_tool(
    notes,
    method="browse",
    id="list_notes",
    title="List notes",
    description="Find recent notes for review.",
)
```

The resource targets `notes.api/browse`. Its ID and description can differ
from the method's. Omitting `description` uses the method's description.
The tool copies the method's input and output schemas, including defaults.
Changing the Python default updates both declarations on the next build.
Removing the resource leaves the service and its HTTP settings intact.

Core checks the method's scopes and any extra business scopes passed as
`required_scopes` on the binding. For example, to require both `notes.read`
and `notes.agent`, declare `"notes.agent": ScopeSpec(title="Agent access")`
in the plugin's authorization catalog and add
`required_scopes=("notes.agent",)` to the binding. Bind only business methods.
Use `DeclaredService("notes.api", existing_spec)` from `toolframe_sdk.typed`
to bind a handwritten `ServiceSpec`. Handwritten resources can appear in the
same tuple. Each tool ID must be unique within the plugin.

Pass the returned resource directly to `PluginDefinition`. During assembly,
the SDK checks the local service version and every field of the original
method, including scopes, descriptions, defaults and nested schemas. It also
checks the extra scopes against the owner's business scope catalog, including
when a provider owns the binding. If the method changes, call `bind_tool`
again with the updated declaration. Explicit tool restrictions are checked
separately from the original method.

For a service supplied by another plugin, declare a matching `Requirement`
with the same service name and version. Core resolves the external target.
The local binding check adds no fields to serialized resources. Handwritten
resources and dictionaries loaded from the wire keep their existing validation.

### Model a missing result

Service methods may return `None` or `Note | None`. The MCP provider treats a
top-level null as a failed tool call. `bind_tool` rejects an explicitly nullable
result at declaration time. To publish a lookup, return an object with a
nullable field, such as `class Lookup(TypedDict): note: Note | None`. Return
`{"note": None}` when no note matches. Nullable parameters, nested fields and
array items remain valid.

For handwritten methods, the check considers explicit null alternatives in
`allOf`, `anyOf` and `oneOf` and follows direct local references such as
`#/$defs/Result` and `#/definitions/Result`. A single `not` around
`{"type": "null"}` excludes null. A second `not` reverses that exclusion,
so `bind_tool` rejects the result.

This bounded check cannot determine nullability for every JSON Schema. It
never fetches schemas. It visits up to 128 nodes across 16 levels and follows
local references up to 1,024 characters long. For open schemas, unresolved or
cyclic references, conditional schemas and combinations beyond these limits,
ensure that the implementation always returns a non-null result.

### Restrict a tool

Supply a complete `input_schema` or `output_schema` to narrow the corresponding
contract. For example, the following tool accepts up to ten notes and defaults
to five. The HTTP endpoint still accepts up to 100 and defaults to 20.

```python
from copy import deepcopy

params = deepcopy(notes.spec.methods["browse"].input_schema)
params["properties"]["limit"].update(maximum=10, default=5)
short_list = bind_tool(notes, method="browse", id="short_list", input_schema=params)
```

The helper checks inline schemas conservatively. Keep existing types, required
keys, defaults and object restrictions. A default can change if the new value
satisfies the restricted schema. You can raise a minimum, lower a maximum,
restrict string or array lengths, narrow enum choices, require more fields
or omit optional properties from closed objects. Restrictions also apply to
array items and corresponding `anyOf` branches. A narrower output schema
validates the actual result. The binding does not transform data or hide
fields. Use a separate service method for different results or a handwritten
`Resource` for schemas involving references or other unsupported keywords.

### Return an MCP result with a UI

For a method returning an MCP result, annotate its complete result. For
example, use the following types with `Page` from the service above.

```python
class ComponentState(TypedDict):
    selected: int


class PresentedPage(TypedDict):
    text: str
    structuredContent: Page
    _meta: ComponentState
```

Mark and dispatch a method returning `PresentedPage` and supply nonempty
`text`. Set `result_format="mcp"` on its binding. The method keeps the complete
envelope. The tool's output schema and any `output_schema` restriction apply
only to `structuredContent`. Without that option, the whole result is ordinary
business data.

To pair a tool with a UI, pass `ui_uri="ui://notes/list.html"` and declare the
matching packaged `mcp.resource` in the same plugin. Set `prefersBorder` on
that resource. See [MCP presentations](contracts.md#mcp-presentations) for
the media type, packaging and combined permissions.
