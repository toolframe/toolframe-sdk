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
