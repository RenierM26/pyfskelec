# Contributing

## Set up a development environment

Fork and clone the repository, then create a branch for your change. Use
Python 3.14 to match the lint and packaging jobs in CI:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test,lint,mqtt,async]'
```

## Run the checks

```bash
python -m pytest
python -m pip check
python -m ruff check .
python -m ruff format --check .
codespell pyfskelec tests scripts docs README.md CHANGELOG.md CONTRIBUTING.md pyproject.toml .github
python -m mypy --strict .
python -m pylint --disable=all --enable=attribute-defined-outside-init pyfskelec scripts
python -m pyright pyfskelec
python -m pip_audit --progress-spinner off --skip-editable
```

Run the checks from the repository root. Strict mypy covers the SDK,
scripts and tests, including test helpers and fixtures. Running
`python -m mypy` without arguments checks those three directories.
Keep all function signatures annotated and declare attributes on the
class or in `__init__` (Pylint W0201). CI also checks that the installed
wheel contains `pyfskelec/py.typed` so downstream type checkers can use
the inline annotations.

Ruff uses the integration's 88-column formatting and import ordering,
targeting the SDK's minimum Python 3.13. Run `python -m ruff check --select I --fix .`
and `python -m ruff format .` to apply them. Document what each test
checks and keep a single operation inside each `pytest.raises` block
so a setup error cannot pass the test.

The test suite uses synthetic API responses. It does not need a cloud
account, a running Home Assistant instance, or an actual panel. Add a
fixture-based regression test for behavior changes, and keep live device
access out of the test suite.

For package or README changes, also build the distributions and check the
package metadata:

```bash
python -m pip install build twine
python -m build
python -m twine check --strict dist/*
```

## View test coverage

The Python 3.14 CI job includes a branch coverage summary and uploads
`coverage.xml`. It does not enforce a minimum. To reproduce it locally:

```bash
python -m pip install -e '.[test,coverage,mqtt,async]'
python -m coverage run -m pytest
python -m coverage report
```

CI also prepares a dependency snapshot from the wheel's clean install.
Only pushes to `main` submit that snapshot to GitHub's dependency graph.
It supplements the managed inventory with one resolved runtime environment;
it is not a lock file or a promise about every downstream installation.

## Check release artifacts locally

The package metadata, including the release version, lives in the
`[project]` section of [pyproject.toml](pyproject.toml).

CI and the release workflow use the same Python 3.14 build, strict Twine
check, and installed-wheel smoke test. The release workflow also requires
the GitHub tag to match the version in both distributions exactly.

After building into a clean `dist/` directory, you can check a proposed
tag locally (replace `0.1.4` with the version you built):

```bash
python scripts/check_release.py dist --tag 0.1.4
```

This only reads local files. It does not create a tag or publish anything.

## Report a bug

Use the [SDK bug-report form](https://github.com/RenierM26/pyfskelec/issues/new?template=bug_report.yml).
Include the SDK and Python versions, the Home Assistant and FSK ArmME
versions if relevant, and a short description of what you expected and
what happened. If the issue is specific to the integration, use the
[FSK ArmME issue tracker](https://github.com/RenierM26/fsk_armme/issues).

Issues and pull requests are public. Remove account details, passwords,
tokens, panel codes, session and device identifiers, serial numbers, and
full request URLs from logs, screenshots, and fixtures before sharing them.

## Open a pull request

- Explain the problem, the fix, and how you verified it.
- Update the [documentation](docs/) and the [Unreleased changelog](CHANGELOG.md#unreleased)
  for changes that affect users. Leave the package version alone unless the
  PR is preparing a release.
- If you tested against a real panel, distinguish that result from fixture
  coverage and describe the panel behavior without any private identifiers.
