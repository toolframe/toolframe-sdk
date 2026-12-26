# Plugin definitions and worker contracts

One wheel exports one `toolframe.plugins` entry point whose value is a
`PluginDefinition`. Its factory creates a `Plugin` with a `RuntimeContext`.
Services exchange validated JSON; page/tool/document declarations are owned by
their business package. Activation and resource publication are separate phases.

## Authorization and publication

SDK 0.2 requires `authorization=AuthorizationSpec(...)` on every definition,
including an empty declaration on infrastructure providers. Business scopes are
namespaced by plugin ID (`notes.read`, `notes.write`). Every `MethodSpec` declares
`audience="business"|"system"|"internal"`; business/system methods require matching
scopes. Internal services are available only through admitted plugin dependencies.
Legacy definitions without this declaration fail validation.

Dashboard resources declare `required_scopes`. `PageContext.can(scope)` is for UI
controls; core separately enforces all method requirements using its trusted
browser context. `service.call(..., activity=False)` marks polling so it does not
renew sessions or update last use. Nested calls retain the root's admitted actor
and scope catalog. Do not construct browser principals in plugin code.

`public_api=True` explicitly publishes a business method through core's public
HTTP API. MCP tool declarations also publish their business target. Neither uses
Dashboard password scopes; internal/system methods cannot be public. `read_only`
describes side effects, not publication or permission.

MCP uses core's independent public/protected access policy. The `mcp-auth`
provider kind supplies internal credential decisions; an `mcp_key` principal has
fixed business scopes and no implicit operator authority. `system.auth.mcp_keys`
controls administration. MCP providers resolve core-issued request credentials
with `RuntimeContext.mcp_access(access_context)` and pass the same reference to
`resource_call(..., access_context=...)`. Core validates it again at tool admission;
providers must never construct caller principals or accept client-supplied context.

The optional `oidc-auth` provider kind supplies shared authentication adapters.
`Principal(kind="user")` identifies an admitted local user through `user_id`;
`kind="delegated"` binds business scopes to `user_id`, `client_id`, `grant_id`,
`resource` and expiry. Neither kind has implicit operator authority. Core checks
these bindings at admission. `system.auth.users` controls user administration;
`system.auth.self` controls the current user's connections. Business plugins keep
declaring scopes normally and do not validate OIDC tokens themselves.

## Public configuration from the environment

To accept a deployment override, set `"x-toolframe-env": true` on a public,
top-level snake_case property in `PluginDefinition.config_schema`. Read the
value from `context.config` after Core validates the effective configuration.
Deployment tools can call `toolframe_sdk.plugin_env.environment_name(plugin_id, key)`
to generate the variable name. For example, `environment_name("image-index", "batch_size")`
returns `TOOLFRAME_PLUGIN__IMAGE_INDEX__BATCH_SIZE`.

Strings use the supplied text. Boolean, integer and number fields take JSON
values of their declared type. To opt in a public string array, declare
`{"type": "array", "items": {"type": "string"}, "x-toolframe-env": true}`.
Supply a complete JSON array such as `["openid", "profile"]`. It replaces the
entire configured list. Keep nested objects and policy lists in TOML.

## Private secrets

Plugins may declare stable `private_secrets` names. Core delivers their retained
keys through `RuntimeContext.private_secrets`, independently of configuration and
the database. Keys do not belong in descriptors, config, health, logs or output.

`toolframe_sdk.plugin_env.PRIVATE_AWS_KEYS` lists the four reserved AWS suffixes.
In the plugin, call `session_for_plugin(context.plugin_id)` to use the selected
identity. See [plugin-scoped AWS sessions](aws.md).

## Web and background work

For full HTML documents, forms, fragments and app-owned browser assets, see
[Web contract v1](../docs/web.md). Web handlers use request-scoped business calls and
work independently of the existing Dashboard page bridge.

For bounded plugin background work, see [managed attempts and polling](../docs/tasks.md).

## Worker protocol and diagnostics

Workers run with `python -m toolframe_sdk.worker --entrypoint package.module:plugin`.
Stdin/stdout carry bounded JSON-RPC 2.0. [Plugin logging](../docs/logging.md) uses
`context.log` (or `self.log` on `Plugin`) with automatic plugin identity and
function/call context. Structured local records go to stderr; accidental library
stdout is redirected there to protect the protocol.
The reader dispatches concurrently so a service handler can await a nested host
call. A lost control pipe closes the worker and its managed resources.


Binary images and attachments use `RuntimeContext.object_store()` and the internal
`toolframe.object_store` v1 service. See [object storage](../docs/object-storage.md)
for chunked transfers, ownership, limits and provider authoring.

Optional [runtime tracing](../docs/tracing.md) connects HTTP and nested plugin calls
through W3C trace context. It is disabled by default and uses the `tracing` extra
only when explicitly enabled by the host.
Log export is separately opt-in through `OTEL_LOGS_EXPORTER=otlp`.

## MCP presentations

SDK 0.4.4 adds optional declarations for a provider that implements MCP
presentation contract 1. An existing tool keeps its service, method, schemas,
scopes, owned key and ordinary JSON result. Existing definitions and worker
reports have no new default fields. The SDK has no MCP server dependency.

To derive a tool from a declared business method, see
[Bind one method to MCP](typed-services.md#bind-one-method-to-mcp).

Each declaration uses a separate `Resource` with an owner-local ID and
`required_scopes`. Use the following fields in `data`.

| Kind | Required fields | Source |
| --- | --- | --- |
| `mcp.resource` | `uri`, `name`, `description`, `mime_type` | A packaged `path` or a read-only business `service` and `method` |
| `mcp.resource_template` | `uri_template`, `name`, `description`, `mime_type` | A read-only business `service` and `method` |
| `mcp.prompt` | `name`, `description`, `arguments` | A nonempty `messages` list or a read-only business `service` and `method` |
| `mcp.tool` | `service`, `method` | Optional `input_schema`, `output_schema`, `ui_uri` and `result_format` |

Resource URIs are identifiers with a lowercase scheme, host and optional
path segments. No fetch or file URI resolution occurs. Names start with an
ASCII letter or underscore and allow letters, digits, underscores and hyphens.
The owning worker reads packaged paths under the entry point’s top-level
regular package. Include the files in the wheel with SHA-256 RECORD entries.
Use canonical relative paths without symbolic links, dot segments or escapes.
The default encoding is UTF-8 text. Set `encoding="base64"` for binary data.
A dynamic fixed-URI read receives `{}` and returns text or canonical Base64.
Each resource is limited to 256 KiB decoded. Combined worker reports must fit
the 1 MiB JSON frame. Documents for llms.txt stay separate.

A resource template such as `notes://items/{id}` binds `notes://items/A%201`
to `{"id": "A 1"}`. Its method returns text or canonical Base64 according to
`encoding`. Core checks both the resource and method scopes and binds the URI
again at invocation. A missing optional service hides the template.

Templates use a subset of RFC 6570 simple expansion. Use a fixed lowercase
scheme and authority and one to sixteen distinct `{name}` path segments.
Names begin with an ASCII letter or underscore, followed by ASCII letters,
digits or underscores, up to 64 characters. Literal segments contain only
ASCII letters, digits and `-._~`. The reserved schemes `ui`, `file`, `data`,
`javascript`, `http` and `https` are unavailable. A template can contain up to
2,048 characters. Fixed URIs and templates must never overlap across plugins.

Each variable occupies one nonempty segment. Encode UTF-8 bytes outside the
unreserved set as `%HH`. Values are decoded once, must be printable and may
contain up to 256 characters. Dot segments and decoded `/`, `\`, `%`, `?` and
`#` are invalid. The concrete URI is limited to 4,096 characters. Queries,
fragments, operators, modifiers and packaged file paths are unsupported.

Each prompt argument declares `name`, `description` and a boolean `required`.
Static messages have `role` (`user` or `assistant`) and `text`. Use `{name}`
for literal string substitution or double braces for literal braces. Omitted
optional arguments render as empty strings. Accessors, conversions and format
expressions are invalid. Dynamic methods receive the supplied string arguments
and return a list of the same role and text objects without further substitution.

Pair one tool’s `ui_uri` with one packaged `ui://` resource in the same plugin.
Use `text/html;profile=mcp-app` and UTF-8. Core applies the combined scopes of
the tool, method and UI to both entries. Set `result_format="mcp"` to return
an object with nonempty `text`, object `structuredContent` and object `_meta`.
The tool output schema describes the public structure. A service output schema
describes the complete envelope. The host receives component metadata, so
keep secrets out of it. Other dictionaries retain their normal business meaning.

To request a border and background, include `"prefersBorder": True` in that
`ui://` resource’s `Resource.data` dictionary. Each UI has its own preference.
Omit the key or set it to `False` for a borderless view. Only Python booleans
are valid. The host decides how to display the UI.

Providers pass `epoch` to `RuntimeContext.mcp_access` and the same request
reference and epoch to `resource_call`. For static reads and prompts pass
`None` as the method. Only the current Core selection can supply the content.

A provider that reports `mcp_list_changed: true` must keep sessions usable
across catalog updates. Its `commit(epoch)` selects a prepared catalog.
Core calls `published(epoch)` separately after admission succeeds. Queue
notification work there and return immediately. Use the active GET request’s
opaque reference with `mcp_access` to check visibility before delivery.
Ignore superseded epochs. A provider without this flag keeps the original
replacement behavior.
