"""Opt-in MCP presentation contracts. No server implementation is required."""

from __future__ import annotations

import base64
import binascii
import importlib
import re
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import entry_points
from pathlib import Path
from string import Formatter
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import unquote

from pydantic import Field, StrictBool, ValidationError, model_validator

from .contracts import Contract, PluginDefinition, PluginError, Resource, digest
from .web import relative_file

if TYPE_CHECKING:
    from .typed import DeclaredService

APP_MIME_TYPE = "text/html;profile=mcp-app"
MAX_ASSET_BYTES = 256 * 1024
Name = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_-]{0,127}$")]
Nonempty = Annotated[str, Field(min_length=1)]
_URI = re.compile(r"[a-z][a-z0-9+.-]*://[a-z0-9][a-z0-9._-]*(?:/[a-zA-Z0-9_.~-]+)*")


def check_uri(uri: str) -> None:
    """Require a stable identifier, never a relative path or a fetch instruction."""
    if (
        not isinstance(uri, str)
        or not _URI.fullmatch(uri)
        or uri.startswith(("file:", "data:", "javascript:"))
        or any(part in (".", "..") for part in uri.split("/"))
    ):
        raise ValueError("Use a canonical absolute MCP resource URI")


class _Source(Contract):
    name: Name
    description: Nonempty
    service: Nonempty | None = None
    method: Nonempty | None = None

    def check_source(self, static: bool):
        if bool(self.service) != bool(self.method) or static == bool(self.method):
            raise ValueError("Choose a static source or a service and method pair")


class McpResourceData(_Source):
    uri: Nonempty
    mime_type: Nonempty
    encoding: Literal["text", "base64"] = "text"
    path: Nonempty | None = None
    prefers_border: StrictBool = Field(
        default=False, alias="prefersBorder", exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def check(self):
        check_uri(self.uri)
        self.check_source(self.path is not None)
        if self.path is not None:
            relative_file(self.path)
        if self.uri.startswith("ui://"):
            if (
                self.mime_type != APP_MIME_TYPE
                or not self.path
                or self.encoding != "text"
            ):
                raise ValueError("Apps require a packaged UTF-8 MCP App HTML resource")
        elif "prefers_border" in self.model_fields_set:
            raise ValueError("prefersBorder requires a ui:// resource")
        elif not re.fullmatch(r"[\w.+-]+/[\w.+-]+", self.mime_type, re.ASCII):
            raise ValueError("Use a MIME type without parameters")
        return self


_VARIABLE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]{0,63})\}")
_SEGMENT = re.compile(r"(?:[a-zA-Z0-9_.~-]|%[0-9a-fA-F]{2})+")


class McpResourceTemplateData(Contract):
    """A business method addressed by an RFC 6570 simple path expansion."""

    name: Name
    description: Nonempty
    uri_template: Nonempty = Field(max_length=2048)
    mime_type: Nonempty
    encoding: Literal["text", "base64"] = "text"
    service: Nonempty
    method: Nonempty

    @model_validator(mode="after")
    def check(self):
        scheme, separator, location = self.uri_template.partition("://")
        if not separator or scheme in {"http", "https", "ui"}:
            raise ValueError("Use a custom scheme for a resource template")
        host, *parts = location.split("/")
        check_uri(f"{scheme}://{host}")
        names = []
        for part in parts:
            if variable := _VARIABLE.fullmatch(part):
                names.append(variable[1])
            elif part in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.~-]+", part):
                raise ValueError("Use literal segments or whole {name} segments")
        if not 1 <= len(names) <= 16 or len(set(names)) != len(names):
            raise ValueError("Use one to sixteen distinct template variables")
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", self.mime_type, re.ASCII):
            raise ValueError("Use a MIME type without parameters")
        return self


def bind_template(template: str, uri: str) -> dict[str, str] | None:
    """Match a validated declaration and decode each variable exactly once."""
    if not isinstance(uri, str) or len(uri) > 4096:
        return None
    pattern, concrete = template.split("/"), uri.split("/")
    if len(pattern) != len(concrete):
        return None
    values = {}
    for part, segment in zip(pattern, concrete, strict=True):
        if not part.startswith("{"):
            if part != segment:
                return None
            continue
        if not _SEGMENT.fullmatch(segment):
            return None
        try:
            value = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return None
        if (
            len(value) > 256
            or value in {".", ".."}
            or not value.isprintable()
            or any(char in value for char in "/\\%?#")
        ):
            return None
        values[part[1:-1]] = value
    return values


def check_template_conflicts(uris, templates):
    """Reject ambiguous routes before filtering by identity or availability."""
    patterns = []
    for template in templates:
        parts = template.split("/")
        if any(bind_template(template, uri) is not None for uri in uris):
            raise ValueError("MCP resource and template overlap")
        for other in patterns:
            if len(parts) == len(other) and all(
                a == b or a.startswith("{") or b.startswith("{")
                for a, b in zip(parts, other, strict=True)
            ):
                raise ValueError("MCP resource templates overlap")
        patterns.append(parts)


class PromptArgument(Contract):
    name: Name
    description: Nonempty
    required: StrictBool


class PromptMessage(Contract):
    role: Literal["user", "assistant"]
    text: Nonempty


class McpPromptData(_Source):
    arguments: tuple[PromptArgument, ...]
    messages: tuple[PromptMessage, ...] | None = None

    @model_validator(mode="after")
    def check(self):
        self.check_source(self.messages is not None)
        names = {arg.name for arg in self.arguments}
        if len(names) != len(self.arguments) or self.messages == ():
            raise ValueError("Use unique argument names and non-empty prompt messages")
        for message in self.messages or ():
            for _, field, spec, conversion in Formatter().parse(message.text):
                if field is not None and (field not in names or spec or conversion):
                    raise ValueError("Use only declared {name} placeholders")
        return self

    def bind(self, values: dict[str, str]) -> dict[str, str]:
        known = {arg.name for arg in self.arguments}
        if (
            not isinstance(values, dict)
            or values.keys() - known
            or not all(isinstance(value, str) for value in values.values())
            or any(arg.required and arg.name not in values for arg in self.arguments)
        ):
            raise PluginError("invalid_input", "Invalid prompt arguments")
        return {name: values.get(name, "") for name in known}

    def render(self, values: dict[str, str]) -> list[dict[str, str]]:
        if not self.messages:
            raise ValueError("Dynamic prompts require a service call")
        arguments = self.bind(values)
        return [
            {"role": item.role, "text": item.text.format_map(arguments)}
            for item in self.messages
        ]


class McpToolResult(Contract):
    """Only tools declaring result_format='mcp' interpret this wire envelope."""

    text: Nonempty
    structured_content: dict[str, Any] = Field(alias="structuredContent")
    component: dict[str, Any] = Field(alias="_meta")


@dataclass(frozen=True)
class _ToolBinding:
    """Local fingerprints of the original method and its separate tool projection."""

    service: str
    method: str
    version: int
    method_fields: dict[str, str]
    tool_fields: dict[str, str]

    def check(self, definition: PluginDefinition, resource: Resource) -> None:
        path = f"{self.service}/{self.method}"
        for name in resource.required_scopes:
            scope = definition.authorization.scopes.get(name)
            if scope is None or scope.category != "business":
                raise ValueError(
                    f"{path}.required_scopes requires {name} to be a business scope"
                )
        for key, expected in self.tool_fields.items():
            if digest(resource.data.get(key)) != expected:
                raise ValueError(f"{path} tool {key} changed after bind_tool")

        service = definition.services.get(self.service)
        if service is None:
            versions = {
                dep.version
                for dep in definition.requires.values()
                if dep.service == self.service
            }
            if not versions:
                raise ValueError(
                    f"{path} service is missing from services and requires"
                )
            if self.version not in versions:
                raise ValueError(
                    f"{path} external service version differs from bind_tool"
                )
            return
        if service.version != self.version:
            raise ValueError(f"{path} service version differs from bind_tool")
        target = service.methods.get(self.method)
        if target is None:
            raise ValueError(f"{path} method is missing from the declared service")
        for key, expected in self.method_fields.items():
            if digest(getattr(target, key)) != expected:
                raise ValueError(
                    f"{path}.{key} changed after bind_tool. Rebuild the binding."
                )


def bind_tool(
    service: DeclaredService,
    *,
    method: str,
    id: str,
    title: str = "",
    description: str | None = None,
    required_scopes: tuple[str, ...] = (),
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    ui_uri: str | None = None,
    result_format: Literal["mcp"] | None = None,
) -> Resource:
    """Publish one declared business method with optional extra restrictions."""
    from ._tool_schema import check_tool_result, public_output, tool_schema
    from .typed import _business_scopes

    if not isinstance(method, str) or not method:
        raise ValueError(f"{service.name}.method requires a declared method name")
    path = f"{service.name}/{method}"
    target = service.spec.methods.get(method)
    if target is None:
        raise ValueError(f"{path} is not a declared method")
    if target.audience != "business":
        raise ValueError(f"{path}.audience must be business for MCP tools")
    if not _business_scopes(target.required_scopes, f"{path}.required_scopes"):
        raise ValueError(f"{path}.required_scopes must include a business scope")
    extra = _business_scopes(required_scopes, f"{path}.required_scopes")
    if description is not None and not isinstance(description, str):
        raise ValueError(f"{path}.description must be a string")

    output = target.output_schema
    check_tool_result(output, f"{path}.output_schema")
    if result_format is not None:
        if result_format != "mcp":
            raise ValueError(f"{path}.result_format must be 'mcp' when supplied")
        output = public_output(output, f"{path}.output_schema")
    data = {
        "service": service.name,
        "method": method,
        "description": target.description if description is None else description,
        "input_schema": tool_schema(
            target.input_schema, input_schema, f"{path}.input_schema"
        ),
        "output_schema": tool_schema(output, output_schema, f"{path}.output_schema"),
    }
    if output_schema is not None:
        check_tool_result(data["output_schema"], f"{path}.output_schema")
    if result_format is not None:
        data["result_format"] = result_format
    if ui_uri is not None:
        data["ui_uri"] = ui_uri
    try:
        resource = Resource(
            id=id, kind="mcp.tool", title=title, required_scopes=extra, data=data
        )
    except ValidationError as error:
        issue = error.errors(include_input=False)[0]
        field = ".".join(map(str, issue["loc"])) or "ui_uri"
        raise ValueError(f"{path}.{field} {issue['msg']}") from error

    binding = _ToolBinding(
        service.name,
        method,
        service.spec.version,
        {key: digest(value) for key, value in target.model_dump().items()},
        {
            key: digest(data.get(key))
            for key in (
                "service",
                "method",
                "input_schema",
                "output_schema",
                "result_format",
            )
        },
    )
    # Keep the check on this instance only. It must not affect the public
    # Resource fields, equality with handwritten resources or the wire format.
    object.__setattr__(resource, "_tool_binding", binding)
    return resource


def check_links(resources):
    """Match one tool to one UI inside the same plugin's definition."""
    uris, prompts, links = set(), set(), set()
    templates = []
    for resource in resources:
        data = resource.data
        if resource.kind == "mcp.resource":
            if data["uri"] in uris:
                raise ValueError("Duplicate MCP resource URI")
            uris.add(data["uri"])
        elif resource.kind == "mcp.resource_template":
            templates.append(data["uri_template"])
        elif resource.kind == "mcp.prompt":
            if data["name"] in prompts:
                raise ValueError("Duplicate MCP prompt name")
            prompts.add(data["name"])
        elif resource.kind == "mcp.tool" and "ui_uri" in data:
            if data["ui_uri"] in links:
                raise ValueError("Each UI must belong to one tool")
            links.add(data["ui_uri"])
    check_template_conflicts(uris, templates)
    if links != {uri for uri in uris if uri.startswith("ui://")}:
        raise ValueError("UI resources and tools must be paired within their owner")


def validate_content(value: str, encoding: str) -> str:
    try:
        if not isinstance(value, str):
            raise TypeError
        if encoding == "base64":
            raw = base64.b64decode(value, validate=True)
            if base64.b64encode(raw).decode("ascii") != value:
                raise ValueError
        else:
            raw = value.encode("utf-8")
    except TypeError, UnicodeError, ValueError, binascii.Error:
        raise PluginError("invalid_content", "Invalid MCP resource encoding") from None
    if len(raw) > MAX_ASSET_BYTES:
        raise PluginError("asset_too_large", "MCP resource exceeds 256 KiB")
    return value


def read_asset(entrypoint: str, resource) -> str:
    """Resolve only inside the entry point's own installed regular package."""
    data = McpResourceData.model_validate(resource.data)
    if not data.path:
        raise ValueError("Only packaged resources have an asset")
    package = importlib.import_module(entrypoint.partition(":")[0].split(".")[0])
    if not getattr(package, "__path__", None) or not getattr(package, "__file__", None):
        raise PluginError("invalid_asset", "A regular entry point package is required")
    root = Path(package.__file__).parent
    path = root
    try:
        if root.is_symlink():
            raise ValueError
        for part in data.path.split("/"):
            path = path / part
            if path.is_symlink():
                raise ValueError
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError
        with path.open("rb") as stream:
            raw = stream.read(MAX_ASSET_BYTES + 1)
        if len(raw) > MAX_ASSET_BYTES:
            raise PluginError("asset_too_large", "MCP resource exceeds 256 KiB")
        # uv may hard-link wheel files. Accept only the exact bytes recorded
        # in the distribution that owns this entry point, including for links.
        files = [
            item
            for ep in entry_points(group="toolframe.plugins")
            if ep.value == entrypoint and ep.dist
            for item in ep.dist.files or ()
            if str(item) == f"{package.__name__}/{data.path}" and item.locate() == path
        ]
        checksum = base64.urlsafe_b64encode(sha256(raw).digest()).decode().rstrip("=")
        if (
            len(files) != 1
            or not files[0].hash
            or files[0].hash.mode != "sha256"
            or files[0].hash.value != checksum
        ):
            raise ValueError
        if data.encoding == "base64":
            return base64.b64encode(raw).decode("ascii")
        return raw.decode("utf-8")
    except OSError, ValueError:
        raise PluginError("invalid_asset", "Invalid packaged MCP resource") from None
