"""Exercise SDK selection without a resolver silently changing the target."""

import importlib.util
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SPEC = importlib.util.spec_from_file_location(
    "plugin_compatibility",
    Path(__file__).resolve().parents[1] / "scripts/check_plugin_compatibility.py",
)
compatibility = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(Path(SPEC.origin).parent), *sys.path]):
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

    monkeypatch.setattr(
        compatibility,
        "select_dependencies",
        lambda *args: (
            compatibility.Version("0.4.2rc1"),
            tmp_path / "pypi-constraints.txt",
        ),
    )

    def run(argv, **kwargs):
        stdout = ""
        if argv[:3] == ["uv", "pip", "install"] and "--upgrade" in argv:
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

    def select(*args):
        args[-2]["selection"] = {
            "packages": {"toolframe-sdk": {"version": "0.4.0"}},
            "candidates": [],
        }
        return compatibility.Version("0.4.0"), tmp_path / "pypi-constraints.txt"

    monkeypatch.setattr(compatibility, "select_dependencies", select)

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


@pytest.mark.parametrize("mode", ["minimum", "latest"])
def test_worker_selects_its_endpoint_before_test_dependencies(tmp_path, mode):
    wheel = tmp_path / "consumer-1.0-py3-none-any.whl"
    peer = tmp_path / "toolframe_peer-0.2-py3-none-any.whl"
    args = SimpleNamespace(
        mode=mode,
        sdk_wheel=None,
        dependency_wheel=[peer],
        published_sdk=None,
        selection=None,
    )
    requirement = "toolframe-sdk>=0.4.0,<1"
    document = {
        "project": {
            "name": "consumer",
            "optional-dependencies": {"http": [], "operator": []},
        },
        "dependency-groups": {"dev": ["toolframe-peer>=0.1", "pytest"]},
    }
    version = "0.4.2" if mode == "latest" else "0.4.0"
    calls = []

    def run(*cmd):
        calls.append(list(cmd))
        if cmd[2] == "resolve":
            directory = cmd[cmd.index("--output") + 1]
            directory.mkdir()
            record = {
                "packages": {
                    "toolframe-sdk": {
                        "version": version,
                        "files": [
                            {"filename": f"toolframe_sdk-{version}-py3-none-any.whl"}
                        ],
                    }
                },
                "candidates": [
                    {"name": "consumer", "version": "1.0", "filename": wheel.name},
                    {"name": "toolframe-peer", "version": "0.2", "filename": peer.name},
                ],
            }
            (directory / "selection.json").write_text(json.dumps(record))
        else:
            cmd[cmd.index("--wheel-constraints") + 1].write_text("sdk-constraint\n")

    report = {}
    chosen, constraints = compatibility.select_dependencies(
        args, wheel, requirement, "0.4.0", document, tmp_path, report, run
    )
    if mode == "latest":
        assert calls[0][-2:] == ["--requirement", requirement]
        assert peer not in calls[0] and "pytest" not in calls[0]
        previous = (
            tmp_path / "worker-selection/wheels/toolframe_sdk-0.4.2-py3-none-any.whl"
        )
        assert calls[-2][calls[-2].index("--published-wheel") + 1] == previous
    else:
        assert "--published-wheel" not in calls[-2]
    assert calls[-2][2] == "resolve" and calls[-1][2] == "verify"
    assert f"toolframe-sdk=={version}" in calls[-2]
    assert peer in calls[-2] and "consumer[http]" in calls[-2]
    assert "toolframe-peer>=0.1" in calls[-2] and "pytest" in calls[-2]
    assert chosen == compatibility.Version(version)
    assert f"toolframe-peer @ {peer.as_uri()}" in constraints.read_text()
    assert report["selection"]["packages"]["toolframe-sdk"]["version"] == version


def test_publication_requires_the_pypi_file_even_during_replay(tmp_path):
    wheel = tmp_path / "toolframe_consumer-0.1-py3-none-any.whl"
    sdk = tmp_path / "toolframe_sdk-0.4.2-py3-none-any.whl"
    sdk.write_bytes(b"unverified build of the same version")
    replay = tmp_path / "selection"
    replay.mkdir()
    record = {
        "packages": {
            "toolframe-sdk": {
                "version": "0.4.2",
                "files": [{"filename": sdk.name, "sha256": "0" * 64}],
            }
        },
        "candidates": [
            {"name": "toolframe-consumer", "version": "0.1", "filename": wheel.name}
        ],
    }
    (replay / "selection.json").write_text(json.dumps(record))
    args = SimpleNamespace(
        mode=None,
        sdk_wheel=sdk,
        dependency_wheel=[],
        published_sdk=compatibility.Version("0.4.2"),
        selection=replay,
    )

    def verify_only(*cmd):
        assert cmd[2] == "verify" and sdk not in cmd

    with pytest.raises(ValueError, match="differs from the PyPI release"):
        compatibility.select_dependencies(
            args,
            wheel,
            "toolframe-sdk>=0.4.0,<1",
            "0.4.0",
            {"project": {"name": "toolframe-consumer"}},
            tmp_path,
            {},
            verify_only,
        )
    record["candidates"].append({"filename": "another.whl", "name": "peer"})
    (replay / "selection.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="same candidate wheels"):
        compatibility.select_dependencies(
            args,
            wheel,
            "toolframe-sdk>=0.4.0,<1",
            "0.4.0",
            {"project": {"name": "toolframe-consumer"}},
            tmp_path,
            {},
            verify_only,
        )


@pytest.mark.parametrize(
    "installed",
    [
        {"example": "1.0", "toolframe-sdk": "0.4.1"},
        {"example": "1.0", "toolframe-sdk": "0.4.2", "fastapi-cordis": "1.0"},
        {"toolframe-sdk": "0.4.2"},
    ],
)
def test_installed_family_and_candidate_versions_must_match_the_manifest(installed):
    snapshot = {
        "packages": {"toolframe-sdk": {"version": "0.4.2"}},
        "candidates": [{"name": "example", "version": "1.0"}],
    }
    with pytest.raises(ValueError, match="differs from selection"):
        compatibility.check_installed_selection(installed, snapshot)


@pytest.mark.parametrize(
    "name,version", [("another-plugin", "0.1"), ("toolframe-demo", "0.2")]
)
def test_probe_rejects_a_candidate_from_a_different_project_or_version(
    tmp_path, name, version
):
    wheel = tmp_path / "toolframe_demo-0.1-py3-none-any.whl"
    with pytest.raises(ValueError, match="differs from the plugin checkout"):
        compatibility.select_dependencies(
            None,
            wheel,
            "toolframe-sdk>=0.4.0,<1",
            "0.4.0",
            {"project": {"name": name, "version": version}},
            tmp_path,
            {},
            None,
        )
