"""Run outside the checkout with only the wheel and its runtime dependencies."""

import importlib
import importlib.metadata
import importlib.resources
import sys
import tomllib
from pathlib import Path
from typing import get_type_hints

import jsonschema
import pydantic

import toolframe_sdk


def check_binding_hints() -> None:
    from toolframe_sdk.mcp import bind_tool
    from toolframe_sdk.typed import DeclaredService

    hints = get_type_hints(bind_tool)
    assert hints["service"] is DeclaredService
    assert hints["return"] is toolframe_sdk.Resource


def main() -> None:
    project = tomllib.loads(Path(sys.argv[1]).read_text())["project"]
    installed_version = importlib.metadata.version(project["name"])
    assert installed_version == project["version"] == toolframe_sdk.__version__
    installed_path = Path(toolframe_sdk.__file__).resolve()
    assert installed_path.is_relative_to(Path(sys.prefix).resolve()), installed_path

    for module in (
        "aws",
        "contracts",
        "http",
        "logging",
        "page",
        "plugin_env",
        "rpc",
        "runtime",
        "worker",
        "tracing",
    ):
        importlib.import_module(f"toolframe_sdk.{module}")
    for package in ("boto3", "botocore"):
        assert importlib.util.find_spec(package) is None, (
            f"Base SDK installed {package}"
        )
    assert not any(name.startswith("opentelemetry") for name in sys.modules)
    assert importlib.util.find_spec("opentelemetry") is None, (
        "Base SDK must not install tracing dependencies"
    )
    assert importlib.resources.files(toolframe_sdk).joinpath("py.typed").is_file()

    definition = toolframe_sdk.PluginDefinition(
        id="smoke",
        factory="example:Plugin",
        authorization=toolframe_sdk.AuthorizationSpec(),
    )
    assert (
        toolframe_sdk.PluginDefinition.model_validate_json(definition.model_dump_json())
        == definition
    )
    assert "toolframe_sdk.typed" not in sys.modules
    check_binding_hints()
    toolframe_sdk.validate({"type": "integer"}, 1)
    try:
        toolframe_sdk.validate({"type": "integer"}, "invalid")
    except jsonschema.ValidationError:
        pass
    else:
        raise AssertionError("Installed JSON Schema validation did not reject bad data")

    print(f"Installed SDK {installed_version}: {installed_path}")
    print(
        f"Runtime dependencies: pydantic {pydantic.__version__}, "
        f"jsonschema {importlib.metadata.version('jsonschema')}"
    )
    print("All SDK modules, typed resources and contract validation passed.")


if __name__ == "__main__":
    main()
