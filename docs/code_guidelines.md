# Code Style

Use Ruff with a 120-character line length and Python 3.11 syntax compatibility.
Ruff, ty, and pytest configuration lives in `pyproject.toml`.

## Tooling

Install the development groups using Python 3.14:

```shell
uv sync
```

## Verify

The shared release workflow runs these checks. Run them locally before tagging:

```shell
uv run pytest
uv run ruff check
uv run ruff format --check
uv run ty check
```

## Format Code and Sort Imports

```shell
uv run ruff check --select I --fix
uv run ruff format
```

Configure your editor to use Ruff and the project's `.venv` interpreter.
Use `uv add --dev TOOL` for development dependencies and commit both
`pyproject.toml` and `uv.lock`.
