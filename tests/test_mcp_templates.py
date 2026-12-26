"""URI templates are identifiers for business reads."""

import pytest
from pydantic import ValidationError
from test_mcp import ASSET, definition

from toolframe_sdk import Resource
from toolframe_sdk.mcp import bind_template

PATTERN = "notes://items/{group}/entry/{id}"
DATA = {
    "name": "entry",
    "description": "A single note",
    "uri_template": PATTERN,
    "mime_type": "text/plain",
    "service": "notes.data",
    "method": "get",
}


def template(identifier="entry", **fields):
    return Resource(id=identifier, kind="mcp.resource_template", data=DATA | fields)


def test_template_is_explicit_and_decodes_each_variable_once():
    assert template().model_dump(mode="json")["data"] == DATA
    assert template(encoding="base64").data["encoding"] == "base64"
    assert bind_template(PATTERN, "notes://items/a-1/entry/%E7%AD%86%20note") == {
        "group": "a-1",
        "id": "筆 note",
    }
    assert bind_template(PATTERN, "notes://items/~a.B/entry/%41") == {
        "group": "~a.B",
        "id": "A",
    }


@pytest.mark.parametrize(
    "uri",
    [
        "notes://items/a/entry/name",
        "notes://{host}/entry/{id}",
        "notes://items/{id}/{id}",
        "notes://items/{bad-key}",
        "notes://items/{+id}",
        "notes://items/{id}.txt",
        "notes://items/{id}{x}",
        "notes://items/{id}?q={q}",
        "notes://items/../{a}",
        "notes://items//{id}",
        "notes://items/{id}/",
        "notes://items/%2f/{id}",
        "notes://items/{a,b}",
        "notes://items/{0}",
        "file://disk/{id}",
        "https://host/{id}",
        "ui://view/{id}",
        "data://host/{id}",
        "notes://items/" + "/".join(f"{{x{i}}}" for i in range(17)),
        "notes://items/" + "a" * 2048 + "/{x}",
    ],
)
def test_unsupported_template(uri):
    with pytest.raises(ValidationError):
        template(uri_template=uri)


@pytest.mark.parametrize(
    "change",
    [
        {"service": ""},
        {"method": None},
        {"path": "x"},
        {"uri": "notes://items/x"},
        {"prefersBorder": False},
        {"encoding": "ascii"},
        {"mime_type": "text/html;x=1"},
    ],
)
def test_template_is_method_only(change):
    with pytest.raises(ValidationError):
        template(**change)


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "..",
        "%2e.",
        "%252F",
        "%2f",
        "a/b",
        "%5C",
        "%00",
        "%0D",
        "%7F",
        "%ff",
        "%E2%82",
        "%",
        "%2",
        "%GG",
        "a?x=1",
        "#fragment",
        "a+b",
        "{id}",
        "a b",
        "筆",
        "x" * 257,
        "x" * 4097,
    ],
)
def test_invalid_expansion_is_not_an_identifier(value):
    assert bind_template(PATTERN, "notes://items/a/entry/" + value) is None


def test_rejects_overlapping_identifiers_within_an_owner():
    first = template()
    for other in [
        template("two", uri_template="notes://items/red/{kind}/{x}"),
        template("two", uri_template="notes://items/{x}/entry/{y}"),
        Resource(
            id="fixed",
            kind="mcp.resource",
            data=ASSET | {"uri": "notes://items/red/entry/one"},
        ),
    ]:
        with pytest.raises(ValidationError, match="overlap"):
            definition(first, other)
    assert definition(
        first, template("two", uri_template="notes://items/{group}/other/{id}")
    )
