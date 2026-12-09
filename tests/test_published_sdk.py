"""Verify the complete SDK release against CI hashes and downloaded PyPI bytes."""

import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "published_sdk", Path(__file__).resolve().parents[1] / "scripts/published_sdk.py"
)
published = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(published)


@pytest.fixture
def publication(tmp_path, monkeypatch):
    version = "0.4.3rc1"
    files = [
        f"toolframe_sdk-{version}-py3-none-any.whl",
        f"toolframe_sdk-{version}.tar.gz",
    ]
    bodies = {name: name.encode() for name in files}
    urls = [
        {
            "filename": name,
            "url": "https://files.pythonhosted.org/packages/" + name,
            "digests": {"sha256": hashlib.sha256(bodies[name]).hexdigest()},
            "yanked": False,
        }
        for name in files
    ]
    metadata = {"info": {"name": "toolframe-sdk", "version": version}, "urls": urls}

    def open_url(url, *, timeout):
        if url == f"https://pypi.org/pypi/toolframe-sdk/{version}/json":
            return io.BytesIO(json.dumps(metadata).encode())
        return io.BytesIO(bodies[url.rsplit("/", 1)[-1]])

    monkeypatch.setattr(published.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(published.time, "sleep", lambda seconds: None)
    checksums = tmp_path / "sdk.sha256"
    checksums.write_text(
        "".join(f"{item['digests']['sha256']}  {item['filename']}\n" for item in urls)
    )
    target = tmp_path / "published"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "published_sdk",
            "--version",
            version,
            "--checksums",
            str(checksums),
            "--output",
            str(target),
        ],
    )
    return metadata, bodies, checksums, target


def test_exact_prerelease_archives_match_their_ci_bytes(publication):
    metadata, bodies, _, target = publication
    published.main()
    record = json.loads((target / "pypi-release.json").read_text())
    assert record["version"] == metadata["info"]["version"]
    assert {item["filename"] for item in record["files"]} == bodies.keys()
    for name, body in bodies.items():
        assert (target / name).read_bytes() == body


@pytest.mark.parametrize(
    "problem", ["partial", "corrupt", "wrong-ci", "yanked", "other-host", "duplicate"]
)
def test_incomplete_or_changed_release_never_exports_an_artifact(publication, problem):
    metadata, bodies, checksums, target = publication
    item = metadata["urls"][1]
    if problem == "partial":
        metadata["urls"].pop()
    elif problem == "corrupt":
        bodies[item["filename"]] = b"different bytes"
    elif problem == "wrong-ci":
        checksums.write_text("0" * 64 + "  " + item["filename"] + "\n")
    elif problem == "yanked":
        item["yanked"] = True
    elif problem == "other-host":
        item["url"] = "https://example.invalid/" + item["filename"]
    else:
        metadata["urls"].append(dict(item))
    with pytest.raises(ValueError):
        published.main()
    assert not target.exists()
