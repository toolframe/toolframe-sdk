# Releasing toolframe-sdk

The distribution name is `toolframe-sdk`. The version is defined in `pyproject.toml`.
Release tags must exactly match `v<project.version>`. Ordinary CI never uploads
packages. The manual `publish.yml` workflow reruns validation and publishes only
artifacts produced by that successful run.

## Validate

Run the repository's existing validation workflow; its local commands and
integration coverage are described in [CI](ci.md).

This is the first package in the coordinated release. Dependency order and native
CLI channels are documented in
[Toolframe's release guide](https://github.com/toolframe/toolframe-core/blob/main/docs/releasing.md).

## Trusted Publishers

Create a GitHub environment named `pypi`. On PyPI, configure a normal or
pending Trusted Publisher with these values:

| Field | Value |
| --- | --- |
| Project | `toolframe-sdk` |
| GitHub owner | `toolframe` |
| GitHub repository | `toolframe-sdk` |
| Workflow filename | `publish.yml` |
| Environment | `pypi` |

If publishing from another owner, use that actual owner in the publisher binding.
Follow [PyPI's Trusted Publishing guide](https://docs.pypi.org/trusted-publishers/using-a-publisher/).
Only the publishing job receives `id-token: write`; no PyPI API-token secret is
needed. Configure environment reviewers and release-tag protections as appropriate.

SDK validation uses only this repository and public dependencies; no sibling
repository access token is needed.

## Publish and verify

After the release commit and matching tag are available remotely, manually run
`publish.yml` at the matching `v<project.version>` tag to publish to PyPI.
A branch or mismatched tag is rejected. Before upload the publishing job
compares the complete wheel and sdist set with the hashes from that run's
validation. Published files cannot be replaced under the same version.

After upload, a read-only job downloads both PyPI archives and verifies them
against the validation hashes and PyPI metadata. Its `sdk-published-<SHA>`
artifact includes the public files and their URLs and SHA-256 values.
The 17 public consumer jobs then build each plugin's default branch and install
the hash-verified PyPI SDK wheel. Each job records the plugin revision,
supported range, dependency selection and test results.
Rerun failed downstream jobs to retry verification after a successful upload.

To repeat the public archive comparison using `sdk.sha256` from the matching
`sdk-validation-<SHA>` artifact:

```sh
python scripts/published_sdk.py --version 0.4.2 --checksums sdk.sha256 \
  --output build/published-0.4.2
```

After PyPI publication, verify a clean installation:

```sh
uv venv --python 3.14.7 build/consumer
uv pip install --python build/consumer/bin/python 'toolframe-sdk==0.4.2'
uv pip check --python build/consumer/bin/python
```

Test the specific artifact with dependencies from PyPI. Local artifact checks
alone do not demonstrate that the published package resolves correctly from
PyPI. Keep logs, hashes and exact revisions in CI artifacts or ignored local
evidence directories.
