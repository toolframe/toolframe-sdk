"""Opt-in MCP presentation contracts. No server implementation is required."""

from __future__ import annotations

import base64
import binascii
import importlib
import re
from hashlib import sha256
from importlib.metadata import entry_points
from pathlib import Path
from string import Formatter
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, model_validator

from .contracts import Contract, PluginError
from .web import relative_file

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


def check_links(resources):
    """Match one tool to one UI inside the same plugin's definition."""
    uris, prompts, links = set(), set(), set()
    for resource in resources:
        data = resource.data
        if resource.kind == "mcp.resource":
            if data["uri"] in uris:
                raise ValueError("Duplicate MCP resource URI")
            uris.add(data["uri"])
        elif resource.kind == "mcp.prompt":
            if data["name"] in prompts:
                raise ValueError("Duplicate MCP prompt name")
            prompts.add(data["name"])
        elif resource.kind == "mcp.tool" and "ui_uri" in data:
            if data["ui_uri"] in links:
                raise ValueError("Each UI must belong to one tool")
            links.add(data["ui_uri"])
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
