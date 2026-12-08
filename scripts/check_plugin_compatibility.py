"""Verify one immutable plugin wheel against a selected SDK."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


def sdk_requirement(project):
    matches = [
        Requirement(value)
        for value in project["dependencies"]
        if canonicalize_name(Requirement(value).name) == "toolframe-sdk"
    ]
    if len(matches) != 1 or matches[0].url or matches[0].marker:
        raise ValueError("Declare one unconditional SDK version range")
    requirement = matches[0]
    floors = [
        Version(item.version) for item in requirement.specifier if item.operator == ">="
    ]
    if len(floors) != 1 or floors[0] not in requirement.specifier:
        raise ValueError("The SDK range needs one inclusive, installable minimum")
    if any(item.operator == "==" for item in requirement.specifier):
        raise ValueError("Independent plugins must not pin an SDK patch")
    if not any(
        item.operator == "<" and Version(item.version) == Version("1.0")
        for item in requirement.specifier
    ):
        raise ValueError("The supported SDK range must declare <1")
    return str(requirement), str(floors[0])


def development_requirements(document):
    groups = document.get("dependency-groups", {})

    def expand(name, parents=()):
        if name in parents:
            raise ValueError("Dependency groups must not contain a cycle")
        result = []
        for item in groups.get(name, []):
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict) and set(item) == {"include-group"}:
                result.extend(expand(item["include-group"], (*parents, name)))
            else:
                raise ValueError(f"Unsupported dependency group entry: {item!r}")
        return result

    # Core has its own interpreter and pins its own SDK. Its opt-in application
    # tests run separately; installing it here would constrain the worker SDK.
    requirements = [
        value
        for value in expand("dev")
        if canonicalize_name(Requirement(value).name) != "toolframe-core"
    ]
    settings = document.get("tool", {}).get("toolframe-compatibility", {})
    return [*requirements, *settings.get("test-dependencies", [])]


SMOKE = r"""
import asyncio, importlib, importlib.metadata as metadata, json, pathlib, sys
from packaging.requirements import Requirement
from toolframe_sdk import PluginDefinition, PROTOCOL_VERSION
from toolframe_sdk.rpc import RpcPeer
name, expected_sdk, declared_entries = sys.argv[1:]
assert metadata.version("toolframe-sdk") == expected_sdk
distribution = metadata.distribution(name)
direct = json.loads(distribution.read_text("direct_url.json") or "{}")
assert not direct.get("dir_info", {}).get("editable", False)
plugin_entries = [entry for entry in distribution.entry_points if entry.group == "toolframe.plugins"]
installed = sorted((entry.name, entry.value) for entry in plugin_entries)
expected = sorted(json.loads(declared_entries).items())
assert installed == expected, (
    f"Installed toolframe.plugins entry points {installed!r} differ from {expected!r}"
)
module_name = plugin_entries[0].value.split(":")[0] if plugin_entries else name.replace("-", "_")
module = importlib.import_module(module_name)
assert pathlib.Path(module.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve())
requirement = next(Requirement(value) for value in distribution.requires or []
                   if Requirement(value).name == "toolframe-sdk")
assert requirement.specifier.contains(expected_sdk, prereleases=True)
entries = []
for entry in plugin_entries:
    definition = entry.load()
    PluginDefinition.model_validate(definition.model_dump(mode="json"))
    entries.append({"id": definition.id, "entrypoint": entry.value})
async def describe(entry):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-m", "toolframe_sdk.worker", "--entrypoint", entry["entrypoint"],
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    async def unavailable(method, params):
        raise RuntimeError("Preflight must not call application services")
    peer = RpcPeer(process.stdout, process.stdin, unavailable)
    reader = asyncio.create_task(peer.run())
    try:
        report = await asyncio.wait_for(peer.request("runtime.describe"), 30)
        assert report["definition"]["id"] == entry["id"]
        assert report["protocol"] == PROTOCOL_VERSION
    finally:
        await peer.close()
        await asyncio.gather(reader, return_exceptions=True)
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
for entry in entries:
    asyncio.run(describe(entry))
print(json.dumps({"sdk": expected_sdk, "protocol": PROTOCOL_VERSION, "entries": entries}))
"""


def check_package_tests(project, python, output, report, run):
    tests = project / "tests"
    report["package_tests"] = tests.is_dir()
    if not report["package_tests"]:
        raise ValueError("Missing package test suite")

    junit = output / "pytest.xml"
    result = run(
        python,
        "-I",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--junitxml",
        junit,
        "tests",
        check=False,
    )
    report["pytest_exit_code"] = result.returncode
    if not junit.is_file():
        result.check_returncode()
        raise ValueError("Missing pytest JUnit report")
    try:
        root = ElementTree.parse(junit).getroot()
    except ElementTree.ParseError as error:
        raise ValueError("Invalid pytest JUnit report") from error
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValueError("Invalid pytest JUnit report root")
    passed = failures = 0
    for suite in root.iter("testsuite"):
        for case in suite.findall("testcase"):
            if not case.get("name"):
                raise ValueError("Missing testcase name in pytest JUnit report")
            if case.find("failure") is not None or case.find("error") is not None:
                failures += 1
            elif case.find("skipped") is None:
                passed += 1
    report["passed_package_tests"] = passed
    result.check_returncode()
    if failures:
        raise ValueError(
            f"Pytest JUnit report contains {failures} failed package tests"
        )
    if not report["passed_package_tests"]:
        raise ValueError("No package test passed against the selected SDK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--mode", choices=("minimum", "latest"))
    selection.add_argument("--published-sdk", type=Version, metavar="VERSION")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--sdk-wheel", type=Path)
    parser.add_argument("--dependency-wheel", type=Path, action="append", default=[])
    args = parser.parse_args()
    if args.published_sdk is not None and args.sdk_wheel:
        parser.error("--published-sdk resolves the release from the package index")
    project_root = args.project.resolve()
    output = args.output.resolve()
    if output.exists():
        parser.error("--output must not exist; prior evidence is never overwritten")
    document = tomllib.loads((project_root / "pyproject.toml").read_text())
    project = document["project"]
    requirement, minimum = sdk_requirement(project)
    output.mkdir(parents=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT"}
    }
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    report = {
        "package": project["name"],
        "mode": args.mode or "published",
        "minimum": minimum,
        "requirement": requirement,
        "passed": False,
        "commands": [],
    }

    def run(*command, cwd=project_root, capture=False, check=True):
        argv = list(map(str, command))
        print("+ " + shlex.join(argv), flush=True)
        report["commands"].append(argv)
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
        )

    try:
        selected = (
            f"toolframe-sdk=={minimum}" if args.mode == "minimum" else requirement
        )
        if args.published_sdk is not None:
            report["published_sdk"] = str(args.published_sdk)
            if not Requirement(requirement).specifier.contains(
                args.published_sdk, prereleases=True
            ):
                reason = f"SDK {args.published_sdk} is outside {requirement}"
                report["skipped"] = reason
                print(reason, flush=True)
                return
            selected = f"toolframe-sdk=={args.published_sdk}"
        report["passed_package_tests"] = 0
        wheel = args.wheel.resolve() if args.wheel else None
        if wheel is None:
            run(
                "uv",
                "build",
                "--no-sources",
                "--wheel",
                "--out-dir",
                output / "dist",
                project_root,
            )
            (wheel,) = (output / "dist").glob("*.whl")
        report["wheel"] = {
            "path": str(wheel),
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        }
        runtime = output / "runtime"
        run("uv", "venv", "--python", sys.executable, runtime)
        python = runtime / "bin/python"
        sdk = [selected, *([str(args.sdk_wheel.resolve())] if args.sdk_wheel else [])]
        run(
            "uv",
            "pip",
            "install",
            "--no-sources",
            "--python",
            python,
            "--upgrade",
            wheel,
            *sdk,
            "packaging>=25",
        )
        sdk_version = run(
            python,
            "-I",
            "-c",
            "from importlib.metadata import version; print(version('toolframe-sdk'))",
            capture=True,
        ).stdout.strip()
        report["sdk"] = sdk_version
        if (
            args.published_sdk is not None
            and Version(sdk_version) != args.published_sdk
        ):
            raise ValueError(
                f"Expected published SDK {args.published_sdk}, installed {sdk_version}"
            )
        constraint = output / "sdk-constraint.txt"
        constraint.write_text(f"toolframe-sdk=={sdk_version}\n")
        if args.sdk_wheel:
            report["sdk_wheel"] = {
                "path": str(args.sdk_wheel.resolve()),
                "sha256": hashlib.sha256(args.sdk_wheel.read_bytes()).hexdigest(),
            }
        smoke = json.loads(
            run(
                python,
                "-I",
                "-c",
                SMOKE,
                project["name"],
                sdk_version,
                json.dumps(
                    project.get("entry-points", {}).get("toolframe.plugins", {})
                ),
                cwd=output,
                capture=True,
            ).stdout
        )
        report["smoke"] = smoke
        requirements = development_requirements(document)
        extras = sorted(
            set(project.get("optional-dependencies", {})) - {"operator", "tracing"}
        )
        tested_wheel = str(wheel) + ("[" + ",".join(extras) + "]" if extras else "")
        dependency_wheels = [path.resolve() for path in args.dependency_wheel]
        report["dependency_wheels"] = [
            {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in dependency_wheels
        ]
        run(
            "uv",
            "pip",
            "install",
            "--no-sources",
            "--python",
            python,
            "--constraint",
            constraint,
            tested_wheel,
            *requirements,
            *dependency_wheels,
            "pytest>=8,<10",
        )
        run("uv", "pip", "check", "--python", python)
        report["resolved"] = json.loads(
            run(
                "uv",
                "pip",
                "list",
                "--python",
                python,
                "--format",
                "json",
                capture=True,
            ).stdout
        )
        installed = {
            canonicalize_name(package["name"]): package["version"]
            for package in report["resolved"]
        }
        test_sdk = installed.get("toolframe-sdk")
        if test_sdk is None or Version(test_sdk) != Version(sdk_version):
            raise ValueError(
                f"Test dependencies changed the SDK from {sdk_version} to {test_sdk}"
            )
        check_package_tests(project_root, python, output, report, run)
        report["passed"] = True
    finally:
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
