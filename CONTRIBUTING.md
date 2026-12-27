# Contributing to logkeep

Thank you for considering a contribution. This document describes how to set up a development environment,
run the checks, and open a pull request.

## Setup

Python 3.10 or newer is required.

```sh
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Checks

Every pull request must pass these commands locally before it is opened:

```sh
ruff check .
ruff format --check .
mypy src
pytest
python -m build
```

Continuous integration runs the same checks. The tests run on Linux for Python 3.10 to 3.13, and on Windows and
macOS for Python 3.13.

## Branches

Create branches from `develop` using one of these prefixes, followed by a short kebab-case description:

- `feat/` for new behaviour
- `fix/` for bug fixes
- `core/` for foundational structure
- `docs/` for documentation only
- `chore/` for tooling and maintenance
- `refactor/` for code changes that do not alter behaviour

Example: `fix/partial-line-join`.

## Commits

Commits follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<scope>): <short imperative summary>
```

Keep each commit to one point, use lower case, and do not end the subject with a full stop. Prefer several small
commits over one large commit.

## Pull requests

- Open pull requests against the `develop` branch. `main` only receives release merges.
- Use a title in the same Conventional Commits style.
- Describe the change in a short summary, list the changes, and state the exact commands you ran and their results
  in the testing section.
- Pull requests are squash-merged.

## Reporting problems

Open an issue using one of the templates. For security issues, follow [SECURITY.md](SECURITY.md) instead of opening
a public issue.

## Code of conduct

Participation in this project is governed by the [Code of Conduct](CODE_OF_CONDUCT.md).
