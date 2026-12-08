"""Exercise SDK selection without a resolver silently changing the target."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "plugin_compatibility",
    Path(__file__).resolve().parents[1] / "scripts/check_plugin_compatibility.py",
)
compatibility = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(compatibility)


@pytest.mark.parametrize("minimum", ["0.4.0", "0.4.1"])
def test_minimum_is_derived_from_the_consumer_contract(minimum):
    requirement, actual = compatibility.sdk_requirement(
        {"dependencies": ["pillow>=12", f"toolframe-sdk>={minimum},<1"]}
    )
    assert actual == minimum
    assert "0.8.0" in compatibility.Requirement(requirement).specifier
    assert "1.0.0" not in compatibility.Requirement(requirement).specifier


@pytest.mark.parametrize(
    "requirement",
    [
        "toolframe-sdk==0.4.1",
        "toolframe-sdk>=0.4.1",
        "toolframe-sdk>=0.4.1,!=1.0",
        "toolframe-sdk>0.4.1,<1",
        "toolframe-sdk>=0.4.1,<1,!=0.4.1",
        "toolframe-sdk>=0.4.1,<1; python_version>'3.13'",
    ],
)
def test_unverifiable_minimum_or_unbounded_contract_is_rejected(requirement):
    with pytest.raises(ValueError):
        compatibility.sdk_requirement({"dependencies": [requirement]})


def test_core_does_not_force_the_plugin_worker_to_use_its_host_sdk():
    requirements = compatibility.development_requirements(
        {
            "dependency-groups": {
                "dev": [{"include-group": "test"}, "toolframe-core==0.8.0"],
                "test": ["pytest>=8", "toolframe-sql-sqlite>=0.4,<1"],
            },
            "tool": {"toolframe-compatibility": {"test-dependencies": ["httpx"]}},
        }
    )
    assert requirements == ["pytest>=8", "toolframe-sql-sqlite>=0.4,<1", "httpx"]


def test_dependency_group_cycles_fail_before_installation():
    with pytest.raises(ValueError, match="cycle"):
        compatibility.development_requirements(
            {"dependency-groups": {"dev": [{"include-group": "dev"}]}}
        )


def test_published_release_outside_plugin_range_is_reported_without_building(
    tmp_path, monkeypatch
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["toolframe-sdk>=0.4.1,<1"]\n'
    )
    output = tmp_path / "report"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_plugin_compatibility.py",
            "--project",
            str(tmp_path),
            "--published-sdk",
            "0.4.0",
            "--output",
            str(output),
        ],
    )
    compatibility.main()
    report = json.loads((output / "report.json").read_text())
    assert report["published_sdk"] == "0.4.0"
    assert report["skipped"] == f"SDK 0.4.0 is outside {report['requirement']}"
    assert report["passed"] is False
    assert report["commands"] == []
