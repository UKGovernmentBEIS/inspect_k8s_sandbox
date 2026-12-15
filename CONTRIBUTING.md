# Contributing Guide

**NOTE:** If you have any feature requests or suggestions, we'd love to hear about them
and discuss them with you before you raise a PR. Please come discuss your ideas with us
in our [Inspect
Community](https://join.slack.com/t/inspectcommunity/shared_invite/zt-2w9eaeusj-4Hu~IBHx2aORsKz~njuz4g)
Slack workspace.

## Development

This project uses [uv](https://github.com/astral-sh/uv) for Python packaging.

Run this beforehand:

```
uv sync --extra dev
```

You then can either source the venv with

```
source .venv/bin/activate
```

or prefix your pytest (etc.) commands with `uv run ...`

If you don't have access to a K8s cluster, you can develop using
[minikube](https://minikube.sigs.k8s.io/). If you're using VS Code, the devcontainer
(`.devcontainer`) will spin this up for you.

## Testing

This project uses [pytest](https://docs.pytest.org/en/stable/). To run all tests:

```bash
pytest
```

(AISI users: first `unset INSPECT_TELEMETRY INSPECT_API_KEY_OVERRIDE INSPECT_REQUIRED_HOOKS`)

These tests are automatically run as part of CI. Some tests require a K8s cluster to be
available. To skip these tests:

```bash
pytest -m "not req_k8s"
```

### Test Timeouts

K8s tests use a 90-second Helm timeout (default is 10 minutes) configured in
`pyproject.toml` via `INSPECT_HELM_TIMEOUT=90`. Assuming you're using a cluster
that isn't overloaded, this should be adequate.

Override if needed:

```bash
INSPECT_HELM_TIMEOUT=300 pytest
```

## Linting & Formatting

[Ruff](https://docs.astral.sh/ruff/) is used for linting and formatting. To run both
checks manually:

```bash
ruff check .
ruff format .
```

These checks are automatically run as part of CI and pre-commit hooks.

## Type Checking

[Mypy](https://github.com/python/mypy) is used for type checking. To run type checks
manually:

```bash
mypy .
```

## Pre-commit Hooks and Continuous Integration

[pre-commit](https://pre-commit.com/) is used to maintain file formatting consistency
and code quality.

Installing the pre-commit hooks locally is not mandatory, but it is recommended.

```bash
pre-commit install
```

So long as the checks pass, feel free to use alternative tooling locally.

To run these checks manually:

```bash
pre-commit run --all-files
```

These hooks are automatically run as part of CI. When run in CI, no changes are made to
your code; the check simply fails.

### Workflow permissions

The repo's default `GITHUB_TOKEN` permission is read-only, and Actions can't create or
approve PRs (Settings → Actions → General → Workflow permissions). Keep it that way: the
nightly CI run installs the newest dependency releases, however new, and runs them with
that token. Give each new workflow a `permissions:` block that asks for what it needs,
as `docs.yml` does with `contents: write`.

A workflow with a write token must not restore an Actions cache (`actions/cache`, or
the `cache:` input of a `setup-*` action). The nightly run happens on `main`, so it can
save a cache that any other workflow on `main` restores, and the `permissions:` block
does not limit cache writes. Pin the tools such a workflow installs to a version, as
`docs.yml` does with `uv`.

Refer to an action by its full commit SHA, with the version in a comment
(`actions/checkout@<sha> # v4.4.0`): a tag can be moved to other code.

## Documentation

Consider using the recommended [Rewrap](https://stkb.github.io/Rewrap/) extension
(`.vscode/extensions.json`) for VS Code to wrap Markdown text at 88 characters.

## Changelog

If appropriate, add an entry under the `## Unreleased` heading in `CHANGELOG.md` when
submitting a PR. Create that heading if the last release consumed it.

Entries under a dated release heading are published history — don't add to or edit
them. In particular, if a release is cut after you branch, a stale branch can silently
land your entry in the just-released section (the release commit renames `##
Unreleased` to the dated heading, so your diff still applies): after rebasing onto
`main`, check your entry still sits under `## Unreleased`.

## Releasing

Releases are published manually using uv's standard
[build](https://docs.astral.sh/uv/guides/package/#building-your-package) and
[publish](https://docs.astral.sh/uv/guides/package/#publishing-your-package) flow —
this guide does not duplicate those steps.

The repo-specific parts are:

- Bump `version` in `pyproject.toml` and run `uv lock` to update `uv.lock`. Set the
  bundled `agent-env` chart version in `Chart.yaml` to match.
- Replace the `## Unreleased` heading in `CHANGELOG.md` with `## <YYYY-MM-DD> <version>`
  (see existing entries for the format).
- After merging, tag the release commit `vX.Y.Z` and push the tag.

## Conventions

### Package Structure and API Visibility

The Python packages, modules and members follow a similar API visibility naming
convention to that used in the [inspect_ai](https://inspect.aisi.org.uk/) package.

Public API members (e.g. classes, functions, constants) are exported in the package's
`__init__.py` file. Members are exported rather than modules (i.e. .py files) to avoid
all of the module's imports also being implicitly exported.

Module-private members are prefixed with an underscore `_`. These members are not
intended for use outside of the module in which they are defined (except in tests).

Class-private members are prefixed with an underscore `_`. These members are not
intended for use outside of the class in which they are defined (except in tests). We
don't use double underscores `__`  which is consistent with [Google's Python style
guide](https://google.github.io/styleguide/pyguide.html).

Non-public modules (i.e. .py files) are prefixed with an underscore `_` (unless a parent
package is already prefixed with an underscore).

### Test Structure

When writing tests, please endeavour to follow the Arrange-Act-Assert (AAA) pattern.
This pattern helps create clear and readable tests by separating the test into three
distinct sections:

1. Arrange: Set up the test data and conditions.
2. Act: Perform the action being tested.
3. Assert: Verify the results.

Each section should be separated by one blank line. Here's an example. The comments are
for illustrative purposes only and do not need to be included in the test code.

```python
def test_abs_with_negative_number():
    # Arrange
    negative = -5

    # Act
    actual = abs(negative)

    # Assert
    assert actual == 5
```

There will of course be some exceptions to this pattern.
