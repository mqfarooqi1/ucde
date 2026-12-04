# Contributing

Use Python 3.11+ with SQLite FTS5 and JSON support. Install the local package with `python -m pip install ".[mcp]"`. Run `python -m unittest discover -s tests -v` and a benchmark smoke run using the commands in the [benchmark guide](benchmarks/README.md). CI also runs `ruff check .` and `mypy` at the versions pinned in the workflow, using the rules in `pyproject.toml`. Keep database payloads, real study records, credentials and model weights out of repository changes.

For changes to ranking, specify expected behavior, add regression coverage, and report performance per question family using the same candidate limits. Record any change to the storage or permission model in [Architecture](ARCHITECTURE.md) and [Development Status](DEVELOPMENT_STATUS.md). Discuss persistent format changes and data migration before changing the schema. Contributions use the project's [Apache-2.0 licence](LICENSE).
