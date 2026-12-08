"""Exercise SDK selection without a resolver silently changing the target."""

import importlib.util
import json
import subprocess
import sys
from importlib import metadata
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
    assert "passed_package_tests" not in report
    assert report["commands"] == []


@pytest.mark.parametrize(
    "entry_points", ["", "other = consumer:worker", "worker = consumer:other"]
)
def test_worker_probe_rejects_installed_entry_points_that_differ_from_source(
    tmp_path, entry_points
):
    info = tmp_path / "consumer-0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: consumer\nVersion: 0.1\n"
    )
    (info / "entry_points.txt").write_text(f"[toolframe.plugins]\n{entry_points}\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            compatibility.SMOKE,
            "consumer",
            metadata.version("toolframe-sdk"),
            json.dumps({"worker": "consumer:worker"}),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Installed toolframe.plugins entry points" in result.stderr


@pytest.mark.parametrize(
    ("worker_sdk", "error"),
    [
        ("0.4.2rc1+local", "Expected published SDK"),
        ("0.4.2rc1", "Test dependencies changed the SDK"),
    ],
)
def test_explicit_prerelease_in_range_stays_exact_for_worker_and_package_tests(
    tmp_path, monkeypatch, worker_sdk, error
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["toolframe-sdk>=0.4.0,<1"]\n'
    )
    wheel = tmp_path / "consumer.whl"
    wheel.write_bytes(b"test")
    output = tmp_path / "report"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check",
            "--project",
            str(tmp_path),
            "--published-sdk",
            "0.4.2rc1",
            "--output",
            str(output),
            "--wheel",
            str(wheel),
        ],
    )

    def run(argv, **kwargs):
        stdout = ""
        if argv[:3] == ["uv", "pip", "install"] and "--constraint" not in argv:
            assert "toolframe-sdk==0.4.2rc1" in argv
        if argv[1:3] == ["-I", "-c"]:
            stdout = (
                json.dumps({"entries": []})
                if argv[3] == compatibility.SMOKE
                else worker_sdk
            )
        if argv[:3] == ["uv", "pip", "list"]:
            stdout = json.dumps(
                [{"name": "toolframe-sdk", "version": "0.4.2rc1+local"}]
            )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout)

    monkeypatch.setattr(compatibility.subprocess, "run", run)
    with pytest.raises(ValueError, match=error):
        compatibility.main()
    report = json.loads((output / "report.json").read_text())
    assert report["passed"] is False and "skipped" not in report


@pytest.mark.parametrize(
    ("cases", "exit_code", "expected_passes", "error"),
    [
        ('<testcase name="a"/><testcase name="b"><skipped/></testcase>', 0, 1, None),
        ('<testcase name="a"><skipped/></testcase>', 0, 0, ValueError),
        ('<testcase name="a"><error/></testcase>', 0, 0, ValueError),
        (
            '<testcase name="a"/><testcase name="b"><failure/></testcase>',
            0,
            1,
            ValueError,
        ),
        (
            '<testcase name="a"/><testcase name="b"><failure/></testcase>',
            1,
            1,
            subprocess.CalledProcessError,
        ),
        ('<testcase name="a"/>', 2, 1, subprocess.CalledProcessError),
        ("", 5, 0, subprocess.CalledProcessError),
        ("<broken", 0, 0, ValueError),
        ("<testcase/>", 0, 0, ValueError),
    ],
)
def test_sdk_check_requires_passing_pytest_and_valid_testcase_evidence(
    tmp_path, cases, exit_code, expected_passes, error
):
    (tmp_path / "tests").mkdir()
    report = {"passed_package_tests": 0}

    def pytest_run(*command, check):
        assert not check and command[-1] == "tests"
        (tmp_path / "pytest.xml").write_text(
            f"<testsuites><testsuite>{cases}</testsuite></testsuites>"
        )
        return subprocess.CompletedProcess(command, exit_code)

    if error:
        with pytest.raises(error):
            compatibility.check_package_tests(
                tmp_path, sys.executable, tmp_path, report, pytest_run
            )
    else:
        compatibility.check_package_tests(
            tmp_path, sys.executable, tmp_path, report, pytest_run
        )
    assert report["passed_package_tests"] == expected_passes
    assert report["pytest_exit_code"] == exit_code


@pytest.mark.parametrize("mode", ["minimum", "latest", "published"])
def test_each_mode_rejects_a_missing_package_test_directory(
    tmp_path, monkeypatch, mode
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "consumer"\ndependencies = ["toolframe-sdk>=0.4.0,<1"]\n'
    )
    wheel = tmp_path / "consumer.whl"
    wheel.write_bytes(b"fixture")
    output = tmp_path / "evidence"
    options = ["--published-sdk", "0.4.0"] if mode == "published" else ["--mode", mode]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check",
            "--project",
            str(tmp_path),
            "--wheel",
            str(wheel),
            "--output",
            str(output),
            *options,
        ],
    )

    def run(argv, **kwargs):
        value = ""
        if argv[1:3] == ["-I", "-c"]:
            value = '{"entries":[]}' if argv[3] == compatibility.SMOKE else "0.4.0"
        elif argv[:3] == ["uv", "pip", "list"]:
            value = '[{"name":"toolframe-sdk","version":"0.4.0"}]'
        return subprocess.CompletedProcess(argv, 0, stdout=value)

    monkeypatch.setattr(compatibility.subprocess, "run", run)
    with pytest.raises(ValueError, match="Missing package test suite"):
        compatibility.main()
    report = json.loads((output / "report.json").read_text())
    assert report["passed"] is False and report["passed_package_tests"] == 0
