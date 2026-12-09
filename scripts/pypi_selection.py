"""Resolve published Toolframe wheels once and verify the shared CI selection."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def in_family(name: str) -> bool:
    return name in {"fastapi-cordis", "toolframe"} or name.startswith("toolframe-")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identity(path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        (member,) = [
            n
            for n in archive.namelist()
            if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)
        ]
        metadata = BytesParser().parsebytes(archive.read(member), headersonly=True)
    return canonical(metadata["Name"]), metadata["Version"]


def uv(*args: str | Path, cwd: Path, quiet: bool = False) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_"))}
    if "UV_CACHE_DIR" in os.environ:
        env["UV_CACHE_DIR"] = os.environ["UV_CACHE_DIR"]
    subprocess.run(
        ["uv", "--no-config", "pip", *args, *(["--quiet"] if quiet else [])],
        cwd=cwd,
        env=env,
        check=True,
    )


def fetch(url: str, target: Path) -> None:
    for attempt in range(4):
        try:
            with urlopen(url, timeout=60) as response, target.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            return
        except (URLError, TimeoutError, ConnectionError) as error:
            if isinstance(error, HTTPError) and error.code < 500 and error.code != 429:
                raise
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def checked_filename(filename: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.+!-]+\.whl", filename):
        raise ValueError(f"Invalid wheel filename: {filename!r}")
    return filename


def check_wheel(path: Path, record: dict, name: str, version: str) -> None:
    if digest(path) != record["sha256"] or identity(path) != (name, version):
        raise ValueError(f"Hash or package identity mismatch: {path.name}")


def published_files(
    directory: Path,
    name: str,
    version: str,
    package: dict,
    supplied: Path | None = None,
) -> list[dict]:
    metadata = directory / "release.json"
    fetch(f"https://pypi.org/pypi/{quote(name)}/{quote(version)}/json", metadata)
    release = json.loads(metadata.read_bytes())
    metadata.unlink()
    if release["info"]["yanked"]:
        raise ValueError(f"PyPI withdrew {name}=={version}")
    locked = {
        wheel["url"]: wheel["hashes"]["sha256"] for wheel in package.get("wheels", [])
    }
    files = []
    for asset in release["urls"]:
        if asset["packagetype"] != "bdist_wheel" or asset["yanked"]:
            continue
        filename = checked_filename(asset["filename"])
        url = asset["url"]
        if (
            urlsplit(url).scheme != "https"
            or urlsplit(url).hostname != "files.pythonhosted.org"
        ):
            raise ValueError(f"Unexpected PyPI wheel origin: {url}")
        sha = asset["digests"]["sha256"]
        if url in locked and locked[url] != sha:
            raise ValueError(f"Resolver and PyPI disagree on {filename}")
        destination = directory / "wheels" / filename
        if supplied is not None and filename == supplied.name:
            shutil.copyfile(supplied, destination)
        else:
            fetch(url, destination)
        record = {"filename": filename, "sha256": sha, "url": url}
        check_wheel(destination, record, name, version)
        files.append(record)
    if supplied is not None and supplied.name not in {f["filename"] for f in files}:
        raise ValueError(
            f"Supplied wheel is missing from the PyPI release: {supplied.name}"
        )
    if not any(locked.get(f["url"]) == f["sha256"] for f in files):
        raise ValueError(
            f"No non-yanked PyPI wheel matches uv's resolution for {name}=={version}"
        )
    return sorted(files, key=lambda item: item["filename"])


def exact_constraints(packages: dict) -> str:
    return "".join(
        f"{name}=={packages[name]['version']}\n" for name in sorted(packages)
    )


def resolve(args: argparse.Namespace, directory: Path) -> None:
    (directory / "wheels").mkdir()
    shutil.copyfile(Path(__file__), directory / "resolver.py")
    candidates = {}
    supplied = {}
    roots = list(args.requirement)
    for wheel in args.published_wheel:
        name, version = identity(wheel)
        checked_filename(wheel.name)
        if not in_family(name) or name in supplied:
            raise ValueError(
                f"Supply one published wheel per Toolframe package: {name}"
            )
        supplied[name] = wheel
        roots.append(f"{name}=={version}")
    for wheel in args.candidate_wheel:
        name, version = identity(wheel)
        filename = checked_filename(wheel.name)
        if name in candidates or name in supplied:
            raise ValueError(f"Multiple supplied wheels for {name}")
        target = directory / "candidates" / filename
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(wheel, target)
        roots.append("./" + target.relative_to(directory).as_posix())
        candidates[name] = {
            "name": name,
            "version": version,
            "filename": filename,
            "sha256": digest(target),
        }
    overrides = []
    allowed = {}
    for specification in args.allow_prerelease:
        match = re.fullmatch(r"([A-Za-z0-9._-]+)==([A-Za-z0-9.+!_-]+)", specification)
        if not match:
            raise ValueError(
                f"Prerelease permission requires an exact version: {specification}"
            )
        name, version = match.groups()
        allowed[canonical(name)] = version
        roots.append(specification)
        overrides.extend(["--prerelease-package", f"{name}=allow"])
    if not roots and not args.requirements:
        raise ValueError("Supply a requirement, requirements file or candidate wheel")
    inputs = [path.resolve() for path in args.requirements]
    if roots:
        generated = directory / "selection.in"
        generated.write_text("\n".join(roots) + "\n")
        inputs.append(generated)
    uv(
        "compile",
        "--python",
        sys.executable,
        "--no-sources",
        "--refresh",
        "--resolution",
        "highest",
        "--default-index",
        "https://pypi.org/simple",
        "--prerelease",
        "disallow",
        *overrides,
        "--format",
        "pylock.toml",
        "--output-file",
        "pylock.toml",
        *inputs,
        cwd=directory,
        quiet=True,
    )
    (directory / "selection.in").unlink(missing_ok=True)
    with (directory / "pylock.toml").open("rb") as stream:
        lock = tomllib.load(stream)
    packages = {}
    found_candidates = set()
    for package in lock["packages"]:
        name = canonical(package["name"])
        if name in candidates:
            candidate = candidates[name]
            archive = package.get("archive", {})
            if (
                package["version"] != candidate["version"]
                or archive.get("hashes", {}).get("sha256") != candidate["sha256"]
            ):
                raise ValueError(f"Resolver selected a different candidate for {name}")
            found_candidates.add(name)
        elif in_family(name):
            version = package["version"]
            stable = re.fullmatch(r"(?:\d+!)?\d+(?:\.\d+)*(?:\.post\d+)?", version)
            if not stable and allowed.get(name) != version:
                raise ValueError(
                    f"Expected a stable public version for {name}, received {version}"
                )
            if name in packages:
                raise ValueError(f"More than one resolved version for {name}")
            packages[name] = {
                "version": version,
                "files": published_files(
                    directory, name, version, package, supplied.get(name)
                ),
            }
    if candidates.keys() != found_candidates:
        raise ValueError("The resolution omitted a candidate")
    if not supplied.keys() <= packages.keys():
        raise ValueError("The resolution omitted a supplied public wheel")
    (directory / "selection.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "packages": packages,
                "candidates": list(candidates.values()),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    (directory / "constraints.txt").write_text(exact_constraints(packages))


def native_wheel(directory: Path, name: str, package: dict) -> Path:
    files = [directory / "wheels" / f["filename"] for f in package["files"]]
    if len(files) == 1 and files[0].name.endswith("-none-any.whl"):
        return files[0]
    # Let uv apply the interpreter's complete platform and ABI tag ordering offline.
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "installed"
        uv(
            "install",
            "--python",
            sys.executable,
            "--target",
            target,
            "--no-index",
            "--no-deps",
            "--find-links",
            directory / "wheels",
            f"{name}=={package['version']}",
            cwd=directory,
            quiet=True,
        )
        (metadata,) = target.glob("*.dist-info/WHEEL")
        installed = metadata.read_bytes()
    matches = []
    for path in files:
        with zipfile.ZipFile(path) as archive:
            (member,) = [
                n
                for n in archive.namelist()
                if re.fullmatch(r"[^/]+\.dist-info/WHEEL", n)
            ]
            if archive.read(member) == installed:
                matches.append(path)
    if len(matches) != 1:
        raise ValueError(f"Cannot identify a unique verified wheel for {name}")
    return matches[0]


def verify(
    directory: Path, supplied: list[Path], wheel_constraints: Path | None
) -> None:
    record = json.loads((directory / "selection.json").read_bytes())
    packages = record["packages"]
    if record["schema_version"] != 1 or (
        directory / "constraints.txt"
    ).read_text() != exact_constraints(packages):
        raise ValueError("Selection schema or constraints mismatch")
    with (directory / "pylock.toml").open("rb") as stream:
        locked = {canonical(p["name"]): p for p in tomllib.load(stream)["packages"]}
    expected = set()
    candidates = {c["name"]: c for c in record["candidates"]}
    if set(packages) != {n for n in locked if in_family(n)} - candidates.keys():
        raise ValueError("The published selection and resolution disagree")
    for name, package in packages.items():
        version = package["version"]
        files = package["files"]
        from_lock = {
            f["url"]: f["hashes"]["sha256"] for f in locked[name].get("wheels", [])
        }
        if locked[name]["version"] != version or not any(
            from_lock.get(f["url"]) == f["sha256"] for f in files
        ):
            raise ValueError(
                f"The recorded wheels disagree with the resolution for {name}"
            )
        for file in files:
            filename = checked_filename(file["filename"])
            check_wheel(directory / "wheels" / filename, file, name, version)
            expected.add(filename)
    if {p.name for p in (directory / "wheels").iterdir()} != expected:
        raise ValueError("Unexpected contents of wheels directory")
    for name, candidate in candidates.items():
        if locked[name]["archive"]["hashes"]["sha256"] != candidate["sha256"]:
            raise ValueError(f"Candidate differs from the resolution: {name}")
        check_wheel(
            directory / "candidates" / checked_filename(candidate["filename"]),
            candidate,
            name,
            candidate["version"],
        )
    for path in supplied:
        name, version = identity(path)
        check_wheel(path, candidates[name], name, version)
    if wheel_constraints:
        lines = [
            f"{name} @ {native_wheel(directory, name, packages[name]).as_uri()}\n"
            for name in sorted(packages)
        ]
        wheel_constraints.write_text("".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("resolve")
    select.add_argument("--output", required=True, type=Path)
    select.add_argument("--requirement", action="append", default=[])
    select.add_argument("--requirements", type=Path, action="append", default=[])
    select.add_argument("--allow-prerelease", action="append", default=[])
    select.add_argument(
        "--published-wheel",
        type=Path,
        action="append",
        default=[],
        help="Reuse a downloaded public wheel after checking it against PyPI",
    )
    check = commands.add_parser("verify")
    check.add_argument("--directory", required=True, type=Path)
    check.add_argument("--wheel-constraints", type=Path)
    for command in (select, check):
        command.add_argument(
            "--candidate-wheel", type=Path, action="append", default=[]
        )
    args = parser.parse_args()
    if args.command == "verify":
        verify(args.directory.resolve(), args.candidate_wheel, args.wheel_constraints)
        return
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Selection directory must be new or empty: {output}")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "selection"
        staged.mkdir()
        resolve(args, staged)
        verify(staged, [], None)
        staged.replace(output)


if __name__ == "__main__":
    main()
