# Plugin compatibility

Core, SDK and plugins have independent versions. Starting with SDK 0.4, later
0.x SDK releases preserve the documented plugin API and worker protocol.
Additive features may raise the minimum SDK version of plugins that use them;
they do not require existing plugins to change their versions or metadata.
Deprecated public interfaces remain usable throughout the supported 0.x series.
An incompatible change needs a compatibility implementation or an explicitly
announced migration boundary; a new Core minor version alone is not that boundary.
This is a Toolframe policy, not a guarantee supplied by the `0.x` version number.

Declare the lowest SDK that implements the APIs and fixes the plugin needs:

```toml
dependencies = ["toolframe-sdk>=0.4.0,<1"]
```

Plugins using the Web contracts introduced in SDK 0.4.1 use `>=0.4.1,<1`.
Plugins using [plugin-scoped AWS sessions](aws.md) declare `toolframe-sdk[aws]>=0.4.3,<1`.
The upper bound excludes a future 1.0 release; it does not require upgrading any
package to 1.0. A minimum must be verified, not inferred from a successful test
against a newer SDK. Security fixes can require a higher minimum. Private
attributes, undocumented behavior and explicitly experimental APIs are outside
this compatibility promise. Preserve authorization and validation boundaries when
adding compatibility behavior; compatibility never means bypassing a rejected
scope, invalid configuration or unsupported protocol.

Package requirements describe the supported range. Deployment locks and release
manifests still select exact versions and artifact hashes. Core may select an
exact SDK for its own runtime. An independent plugin must not pin that same
patch merely because Core selected it. Previously published wheel metadata is
immutable: changing a pin requires one new plugin distribution, after which
compatible updates can reuse that wheel.

## Verification

`scripts/check_plugin_compatibility.py` builds or accepts a plugin wheel. For
`minimum` it selects the plugin's declared lower bound. For `latest` it selects
the newest stable, non-yanked PyPI SDK compatible with the plugin's runtime
requirements. Each environment checks installed metadata, imports the public
entry point, describes a real SDK worker and runs pytest on the plugin's
`tests/` directory. Every supported SDK check requires a successful pytest
exit and at least one passing package test. The JSON report records the number
of passing cases, and JUnit records failures, errors and individual skips.
The package tests use the worker's selected SDK. A conflict with a test
dependency fails the check. Public Toolframe dependencies and their wheel
hashes are recorded in `selection/selection.json`, alongside a separate list of
candidate wheels. Installation uses the verified wheel for the current platform.

Run it from an SDK checkout with Python 3.14 and uv:

```sh
uv run --no-project --with 'packaging>=25' python \
  scripts/check_plugin_compatibility.py \
  --project /path/to/plugin --mode minimum --output build/compat-minimum
uv run --no-project --with 'packaging>=25' python \
  scripts/check_plugin_compatibility.py \
  --project /path/to/plugin --mode latest --output build/compat-latest
```

Outputs must be new directories. Use `--wheel` to share one plugin build between
endpoints, `--sdk-wheel` to qualify a local SDK candidate, and repeated
`--dependency-wheel` options for explicit peer wheels. Optional external services
and opt-in Core integration tests run in their owning workflows.

To repeat a run, retain the plugin checkout at its tested revision and pass the
same candidate wheels with `--selection`. For a run with one plugin candidate:

```sh
uv run --no-project --with 'packaging>=25' python \
  scripts/check_plugin_compatibility.py --project /path/to/plugin --mode latest \
  --wheel build/compat-latest/selection/candidates/*.whl \
  --selection build/compat-latest/selection --output build/compat-replay
```

The composite action accepts the same `selection`, `wheel` and `sdk-wheel` paths
and a single optional `dependency-wheel`. Replay checks wheel hashes and package
metadata locally. Installing third-party dependencies can still require PyPI.

CI that installs packages directly can create and verify the same bundle:

```sh
python scripts/pypi_selection.py resolve --requirement 'toolframe-sdk>=0.4.0,<1' \
  --output build/worker-selection
python scripts/pypi_selection.py verify --directory build/worker-selection \
  --wheel-constraints build/worker-constraints.txt
uv pip install --python /path/to/venv/bin/python --constraint build/worker-constraints.txt \
  toolframe-sdk
```

`--requirements` accepts requirement files. `--candidate-wheel` includes a
local build in the resolution. A bundle keeps the resolution in `pylock.toml`,
public wheels in `wheels/`, and local inputs in `candidates/`. For packages
with native wheels, each host uses the matching file for the recorded version.

Public plugin CI exercises the minimum and latest supported SDKs on relevant
changes and release validation. Scheduled latest-SDK runs also exercise new
transitive dependencies. The SDK's composite action runs the same script from
the Git commit pinned by each caller. Locked package validation provides a
reproducible baseline. Fix an incompatibility detected with floating dependencies
or document a targeted exclusion.

On SDK publication the downstream jobs in `publish.yml` check out the public
consumers and run package tests with the PyPI wheel verified against the
release run's validated hash. The checker
compares the wheel's plugin entry points with the names and values declared in
`pyproject.toml` and starts a worker for each one. Libraries such as
`toolframe-testkit` exercise their package tests without a plugin worker.
The report records the resolved SDK and dependencies alongside the test results.
If a consumer's declared range excludes the release, the report records the skip.
The run retains the plugin commit alongside its results. To exercise a release
locally, use `--published-sdk 0.4.2` in place of `--mode latest`. Explicit
prerelease versions are supported here. Supplying `--sdk-wheel` with
`--published-sdk` reuses the supplied bytes after checking their identity and
SHA-256 against the PyPI release and resolver lock. The manifest lists that
wheel under published packages.

SDK distribution validation builds the frozen 0.4 consumer once, then installs
and invokes that exact wheel with SDK 0.4.0 and the candidate SDK wheel. The
fixture source and package metadata stay frozen as later SDKs are qualified.
Core release qualification additionally uses retained plugin wheels without
rebuilding their code. Core owns installed application, authoring,
reload and data-retention checks. Protocol numbers identify wire contracts,
not package releases: compatible package updates do not increment the protocol.
