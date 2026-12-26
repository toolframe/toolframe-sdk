import base64
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from toolframe_sdk import (
    AuthorizationSpec,
    PluginDefinition,
    PluginError,
    Resource,
    RuntimeContext,
)
from toolframe_sdk.mcp import (
    APP_MIME_TYPE,
    MAX_ASSET_BYTES,
    McpPromptData,
    McpResourceData,
    McpToolResult,
    read_asset,
    validate_content,
)
from toolframe_sdk.worker import Worker

ASSET = {
    "name": "example",
    "description": "Text",
    "uri": "demo://items/help",
    "mime_type": "text/plain",
    "path": "help.txt",
}
APP = ASSET | {
    "uri": "ui://items/index.html",
    "mime_type": APP_MIME_TYPE,
    "path": "index.html",
}
PROMPT = {
    "name": "explain",
    "description": "Explain",
    "arguments": [{"name": "topic", "description": "Subject", "required": True}],
    "messages": [{"role": "user", "text": "Explain {topic}"}],
}


def definition(*resources):
    return PluginDefinition(
        id="demo",
        factory="demo:Example",
        authorization=AuthorizationSpec(),
        resources=resources,
    )


def test_old_description_and_rpc_are_unchanged():
    tool = Resource(id="run", kind="mcp.tool", data={"service": "s", "method": "m"})
    worker = Worker("demo:plugin")
    worker.definition = definition(tool)
    assert worker.describe() == {
        "definition": worker.definition.model_dump(mode="json"),
        "documents": {},
        "protocol": 1,
    }
    assert tool.model_dump(mode="json") == {
        "id": "run",
        "kind": "mcp.tool",
        "title": "",
        "required_scopes": [],
        "data": {"service": "s", "method": "m"},
    }


async def test_request_epoch_is_opt_in():
    peer = AsyncMock(tracing=None)
    ctx = RuntimeContext(peer, plugin_id="mcp", generation="gen")
    await ctx.mcp_access("ref")
    peer.request.assert_awaited_with(
        "mcp.access", {"access_context": "ref"}, timeout=30
    )
    await ctx.mcp_access("ref", epoch="e")
    peer.request.assert_awaited_with(
        "mcp.access", {"access_context": "ref", "epoch": "e"}, timeout=30
    )


@pytest.mark.parametrize(
    "change",
    [
        {"path": p}
        for p in (
            "",
            "../outside",
            "a/../b",
            "/private",
            "a//b",
            "./b",
            "a%2fb",
            "x\\y",
            "file:name",
        )
    ]
    + [
        {"service": "s", "method": "m"},
        {"path": None},
        {"uri": "file://private/key"},
        {"uri": "ui://items/view"},
        {"encoding": "utf16"},
        {"package": "other"},
        {"mime_type": "text/plain\nbad"},
    ],
)
def test_invalid_resource(change):
    with pytest.raises(ValidationError):
        Resource(id="x", kind="mcp.resource", data=ASSET | change)


@pytest.mark.parametrize(
    "settings, expected",
    [({}, False), ({"prefersBorder": False}, False), ({"prefersBorder": True}, True)],
)
def test_border_preference_preserves_declared_data(settings, expected):
    data = APP | settings
    asset = Resource(id="view", kind="mcp.resource", data=data)
    assert asset.model_dump(mode="json")["data"] == data
    assert McpResourceData.model_validate(asset.data).prefers_border is expected


def test_ordinary_resource_data_round_trips_without_a_border_preference():
    asset = McpResourceData.model_validate(ASSET)
    data = asset.model_dump(by_alias=True)
    assert "prefersBorder" not in data
    assert McpResourceData.model_validate(data) == asset


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
def test_border_preference_requires_a_boolean(value):
    with pytest.raises(ValidationError):
        Resource(id="view", kind="mcp.resource", data=APP | {"prefersBorder": value})


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(
    "kind, data",
    [
        ("mcp.resource", ASSET),
        ("mcp.tool", {"service": "s", "method": "m", "ui_uri": APP["uri"]}),
        ("mcp.prompt", PROMPT),
    ],
)
def test_border_preference_only_applies_to_ui_resources(kind, data, value):
    with pytest.raises(ValidationError, match="prefersBorder"):
        Resource(id="x", kind=kind, data=data | {"prefersBorder": value})


def test_ui_requires_own_matching_tool_and_unique_name():
    asset = Resource(id="x", kind="mcp.resource", data=APP)
    tool = Resource(
        id="t",
        kind="mcp.tool",
        data={
            "service": "s",
            "method": "m",
            "ui_uri": asset.data["uri"],
            "result_format": "mcp",
        },
    )
    assert definition(asset, tool)
    for pair in [
        (asset,),
        (tool,),
        (asset, asset.model_copy(update={"id": "y"}), tool),
    ]:
        with pytest.raises(ValidationError):
            definition(*pair)
    result = {"text": "a", "structuredContent": {"a": 1}, "_meta": {"other": 2}}
    assert McpToolResult.model_validate(result).model_dump(by_alias=True) == result


@pytest.mark.parametrize(
    "value",
    ["{topic.x}", "{topic[0]}", "{unknown}", "{topic!r}", "{topic:5}", "{0}", "{"],
)
def test_no_executable_prompt_syntax(value):
    with pytest.raises(ValidationError):
        McpPromptData(**(PROMPT | {"messages": [{"role": "user", "text": value}]}))


def test_prompt_binding_is_single_pass():
    prompt = McpPromptData(**PROMPT)
    assert prompt.render({"topic": "{a}"}) == [{"role": "user", "text": "Explain {a}"}]
    for args in ({}, {"topic": 4}, {"topic": "ok", "more": "no"}):
        with pytest.raises(PluginError):
            prompt.render(args)
    for change in (
        {"messages": []},
        {"messages": [{"role": "system", "text": "write"}]},
        {"method": "run"},
        {"arguments": PROMPT["arguments"] * 2},
    ):
        with pytest.raises(ValidationError):
            McpPromptData(**(PROMPT | change))


def test_read_only_own_wheel_files(tmp_path, monkeypatch):
    from toolframe_sdk import mcp

    package = tmp_path / "demo"
    package.mkdir()
    asset = package / "help.txt"
    raw = b"hello"
    asset.write_bytes(raw)
    module = SimpleNamespace(
        __name__="demo", __file__=str(package / "__init__.py"), __path__=[package]
    )
    monkeypatch.setattr(mcp.importlib, "import_module", lambda name: module)

    class Record:
        hash = SimpleNamespace(
            mode="sha256",
            value=base64.urlsafe_b64encode(sha256(raw).digest()).decode().rstrip("="),
        )

        def __str__(self):
            return "demo/help.txt"

        def locate(self):
            return asset

    ep = SimpleNamespace(value="demo:plugin", dist=SimpleNamespace(files=[Record()]))
    monkeypatch.setattr(mcp, "entry_points", lambda group: [ep])
    resource = Resource(id="help", kind="mcp.resource", data=ASSET)
    worker = Worker("demo:plugin")
    worker.definition = definition(resource)
    assert worker.describe()["mcp_assets"] == {"help": "hello"}
    binary = Resource(
        id="pic", kind="mcp.resource", data=ASSET | {"encoding": "base64"}
    )
    assert read_asset("demo:plugin", binary) == "aGVsbG8="
    with pytest.raises(PluginError):
        read_asset("demo:other", binary)
    asset.write_bytes(b"changed")
    with pytest.raises(PluginError):
        worker.describe()
    asset.write_bytes(b"x" * (MAX_ASSET_BYTES + 1))
    with pytest.raises(PluginError, match="256 KiB"):
        worker.describe()
    asset.unlink()
    outside = tmp_path / "private"
    outside.write_bytes(raw)
    asset.symlink_to(outside)
    with pytest.raises(PluginError):
        worker.describe()


@pytest.mark.parametrize("value", ["not!", "YQ", "YR==", None, 12])
def test_invalid_base64(value):
    with pytest.raises(PluginError):
        validate_content(value, "base64")


async def test_published_signal_is_distinct_from_catalog_commit():
    worker = Worker("demo:plugin")
    worker.plugin = AsyncMock()
    worker.plugin.published.return_value = {"epoch": "new"}
    await worker.handle("provider.commit", {"epoch": "new"})
    worker.plugin.published.assert_not_called()
    assert await worker.handle("provider.published", {"epoch": "new"}) == {
        "epoch": "new"
    }
    worker.plugin.published.assert_awaited_once_with("new")
