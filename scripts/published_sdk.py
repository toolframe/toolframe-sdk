"""Download an exact SDK release and check its archives against PyPI and CI."""

import argparse
import hashlib
import json
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit


def release_files(version):
    filenames = {
        f"toolframe_sdk-{version}-py3-none-any.whl",
        f"toolframe_sdk-{version}.tar.gz",
    }
    endpoint = f"https://pypi.org/pypi/toolframe-sdk/{quote(version, safe='')}/json"
    for attempt in range(6):
        try:
            with urllib.request.urlopen(endpoint, timeout=30) as response:
                release = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in {404, 429, 500, 502, 503, 504} or attempt == 5:
                raise
        else:
            if (
                release["info"]["name"] != "toolframe-sdk"
                or release["info"]["version"] != version
            ):
                raise ValueError("PyPI returned a different SDK release")
            files = {}
            for item in release["urls"]:
                filename = item["filename"]
                digest = item["digests"]["sha256"]
                url = urlsplit(item["url"])
                if (
                    filename not in filenames
                    or filename in files
                    or item["yanked"]
                    or url.scheme != "https"
                    or url.netloc != "files.pythonhosted.org"
                    or not url.path.endswith("/" + filename)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                ):
                    raise ValueError(
                        f"Unexpected or withdrawn PyPI SDK file: {filename}"
                    )
                files[filename] = {
                    "filename": filename,
                    "sha256": digest,
                    "url": item["url"],
                }
            if files.keys() == filenames:
                return files
            if attempt == 5:
                raise ValueError(
                    f"PyPI release is missing {sorted(filenames - files.keys())}"
                )
        time.sleep(5)


def download(record, directory):
    target = directory / record["filename"]
    with (
        urllib.request.urlopen(record["url"], timeout=60) as response,
        target.open("xb") as out,
    ):
        shutil.copyfileobj(response, out)
    with target.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != record["sha256"]:
        raise ValueError(f"Downloaded PyPI file has the wrong SHA-256: {target.name}")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--checksums", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    files = release_files(args.version)
    expected = {}
    for line in args.checksums.read_text().splitlines():
        digest, filename = line.split("  ", 1)
        if filename in expected:
            raise ValueError(f"Duplicate validated file: {filename}")
        expected[filename] = digest
    if expected != {name: item["sha256"] for name, item in files.items()}:
        raise ValueError(
            "Published SDK file hashes differ from the validated distributions"
        )
    if args.output.exists():
        raise ValueError(f"Use a new output directory: {args.output}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        complete = Path(tmp) / "release"
        complete.mkdir()
        for item in files.values():
            download(item, complete)
        (complete / "pypi-release.json").write_text(
            json.dumps(
                {
                    "name": "toolframe-sdk",
                    "version": args.version,
                    "files": list(files.values()),
                },
                indent=2,
            )
            + "\n"
        )
        complete.rename(args.output)


if __name__ == "__main__":
    main()
