"""Resolve a published dependency and replay its verified bytes without a network."""

import argparse
import hashlib
import importlib.util
import io
import json
import shutil
import zipfile
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "pypi_selection", Path(__file__).resolve().parents[1] / "scripts/pypi_selection.py"
)
selection = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selection)


def wheel_bytes(name, version):
    metadata = f"{name.replace('-', '_')}-{version}.dist-info"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            f"{metadata}/METADATA",
            f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    return buffer.getvalue()


@pytest.fixture
def index(tmp_path, monkeypatch):
    version = "0.4.2"
    name = "toolframe-sdk"
    filename = "toolframe_sdk-0.4.2-py3-none-any.whl"
    body = wheel_bytes(name, version)
    digest = hashlib.sha256(body).hexdigest()
    asset = {
        "filename": filename,
        "packagetype": "bdist_wheel",
        "yanked": False,
        "url": f"https://files.pythonhosted.org/packages/{filename}",
        "digests": {"sha256": digest},
    }
    release = {"info": {"yanked": False}, "urls": [asset]}

    def fetch(url, output):
        if url == f"https://pypi.org/pypi/{name}/{version}/json":
            output.write_text(json.dumps(release))
        else:
            assert url == asset["url"]
            output.write_bytes(body)

    monkeypatch.setattr(selection, "fetch", fetch)
    return release, asset


def test_verify_replays_candidate_and_public_wheel_and_rejects_drift(
    tmp_path, monkeypatch, index
):
    _, asset = index
    candidate = tmp_path / "toolframe_consumer-1.2-py3-none-any.whl"
    candidate.write_bytes(wheel_bytes("toolframe-consumer", "1.2"))
    output = tmp_path / "selection"
    output.mkdir()

    def compile_lock(*command, cwd, quiet):
        assert command[command.index("--prerelease") + 1] == "disallow"
        assert command[command.index("--resolution") + 1] == "highest"
        assert (
            command[command.index("--default-index") + 1] == "https://pypi.org/simple"
        )
        assert "--refresh" in command and "--no-sources" in command
        (cwd / "pylock.toml").write_text(
            '[[packages]]\nname = "toolframe-consumer"\nversion = "1.2"\n'
            f'[packages.archive.hashes]\nsha256 = "{selection.digest(candidate)}"\n'
            '[[packages]]\nname = "toolframe-sdk"\nversion = "0.4.2"\n'
            f'[[packages.wheels]]\nurl = "{asset["url"]}"\n'
            f'[packages.wheels.hashes]\nsha256 = "{asset["digests"]["sha256"]}"\n'
        )

    monkeypatch.setattr(selection, "uv", compile_lock)
    args = argparse.Namespace(
        candidate_wheel=[candidate],
        requirement=["toolframe-sdk>=0.4.0,<1"],
        requirements=[],
        allow_prerelease=[],
        published_wheel=[],
    )
    selection.resolve(args, output)
    record = json.loads((output / "selection.json").read_text())
    assert record["schema_version"] == 1
    assert list(record["packages"]) == ["toolframe-sdk"]
    assert record["candidates"] == [
        {
            "name": "toolframe-consumer",
            "version": "1.2",
            "filename": candidate.name,
            "sha256": selection.digest(candidate),
        }
    ]
    assert (output / "resolver.py").read_bytes() == Path(SPEC.origin).read_bytes()

    def offline(*args, **kwargs):
        pytest.fail("Pure-wheel replay must not use the registry or the resolver")

    monkeypatch.setattr(selection, "fetch", offline)
    monkeypatch.setattr(selection, "uv", offline)
    moved = tmp_path / "downloaded"
    shutil.move(output, moved)
    constraints = tmp_path / "local.txt"
    selection.verify(moved, [candidate], constraints)
    wheel = moved / "wheels" / asset["filename"]
    assert constraints.read_text() == f"toolframe-sdk @ {wheel.as_uri()}\n"
    (moved / "constraints.txt").write_text("toolframe-sdk==0.4.0\n")
    with pytest.raises(ValueError, match="constraints mismatch"):
        selection.verify(moved, [candidate], constraints)
    (moved / "constraints.txt").write_text("toolframe-sdk==0.4.2\n")
    candidate.write_bytes(b"changed candidate")
    with pytest.raises(zipfile.BadZipFile):
        selection.verify(moved, [candidate], constraints)
    wheel.write_bytes(b"changed public wheel")
    with pytest.raises(ValueError, match="Hash or package identity mismatch"):
        selection.verify(moved, [], constraints)


@pytest.mark.parametrize(
    "problem", ["withdrawn", "yanked-wheel", "different-hash", "wrong-origin"]
)
def test_yanked_or_unverified_public_files_cannot_enter_a_selection(
    tmp_path, index, problem
):
    release, asset = index
    locked = {"wheels": [{"url": asset["url"], "hashes": dict(asset["digests"])}]}
    (tmp_path / "wheels").mkdir()
    if problem == "withdrawn":
        release["info"]["yanked"] = True
    elif problem == "yanked-wheel":
        asset["yanked"] = True
    elif problem == "different-hash":
        asset["digests"]["sha256"] = "0" * 64
    else:
        asset["url"] = "https://example.invalid/" + asset["filename"]
    with pytest.raises(ValueError):
        selection.published_files(tmp_path, "toolframe-sdk", "0.4.2", locked)


def test_reused_public_wheel_is_verified_without_downloading_it_again(
    tmp_path, index, monkeypatch
):
    _, asset = index
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    supplied = tmp_path / asset["filename"]
    fetch = selection.fetch
    fetch(asset["url"], supplied)

    def metadata_only(url, target):
        assert url.startswith("https://pypi.org/pypi/")
        fetch(url, target)

    monkeypatch.setattr(selection, "fetch", metadata_only)
    locked = {"wheels": [{"url": asset["url"], "hashes": asset["digests"]}]}
    records = selection.published_files(
        tmp_path, "toolframe-sdk", "0.4.2", locked, supplied
    )
    assert [record["filename"] for record in records] == [supplied.name]
    assert (wheels / supplied.name).read_bytes() == supplied.read_bytes()
    supplied.write_bytes(supplied.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="Hash or package identity mismatch"):
        selection.published_files(tmp_path, "toolframe-sdk", "0.4.2", locked, supplied)
