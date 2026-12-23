# Contributing

Issues and pull requests are welcome. Outline changes its API and its markdown output between versions, so reports of a document that margin cannot patch are very useful. Please include your Outline version and, if you can, the document's markdown before and after.

```bash
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

Please add a test for every change in behaviour. The patch planner has a randomised test, and a change to it must keep that test passing.

A change to the package also adds one file to `changelog.d`, for example `changelog.d/+retry-on-timeout.change.md`, with the line a user reads in the changelog. Please do not write in CHANGELOG.md itself. A check on every pull request says so when the file is missing.

## Releasing a version

The release is a pull request of its own. It changes `version` in pyproject.toml and gathers the files of `changelog.d` into CHANGELOG.md:

```bash
pip install towncrier
towncrier build --yes --version 1.2.3      # the version in pyproject.toml
```

That writes the section and deletes the files. The lines under "Unreleased" in CHANGELOG.md are from before this folder existed, so the next release moves them under its own version by hand. Once it is merged, a tag with the version (`v1.2.3`) publishes it. The pull request's check and the tag both refuse a version while a file is still in `changelog.d`.
