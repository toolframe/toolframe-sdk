# Contributing

## Commit hooks

Install [prek](https://prek.j178.dev/) and enable the repository's hooks:

```sh
uv tool install prek==0.5.5
prek install --allow-missing-config
prek run --all-files
```

The missing-config option allows older worktrees without this configuration to
keep working. Worktrees containing `.pre-commit-config.yaml` still run the checks.
The `pre-commit` hook checks the branch name, Python lint, and formatting. The
`commit-msg` hook checks Conventional Commits. Both Ruff hooks only check files;
they do not rewrite a commit's contents. Fix lint and formatting explicitly:

```sh
uvx ruff==0.16.8 check --fix src tests scripts
uvx ruff==0.16.8 format src tests scripts
prek run --all-files
```

The [hook configuration](.pre-commit-config.yaml) pins Ruff and its paths.
The Ubuntu package job runs the locked Ruff version on those same directories
with the rules from [pyproject.toml](pyproject.toml).

## Branches and commits

[cchk.toml](cchk.toml) defines the allowed branch and commit types. Work branches
use `feat/`, `fix/`, `release/`, or `chore/`, followed by lowercase ASCII letters
and digits separated by single hyphens. Release versions may also contain dots,
as in `release/v1.2.0-rc.1`; every separator must have an alphanumeric character on
both sides. The default branch `main` is the standalone exception.

Commit types are independent of branch types: for example,
`docs: clarify setup` is valid on `chore/update-docs`. Commit-check uses Conventional
Commits with its default subject length of 5–80 characters. Pull requests check
their commits and title so the title can be used for a Conventional Commit when
squash merging.

The `branch-policy` and `commit-policy` jobs check repository policy. The
`Python 3.14.7 / ubuntu-24.04` job enforces lint, formatting and package tests.
Maintainers can require these checks in the repository's merge settings.
