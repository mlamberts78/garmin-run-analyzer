# Verify a change

The [CI workflow](../.github/workflows/ci.yml) runs the pinned Python dependencies, offline regression tests, Compose validation, a Linux image build, and a container smoke test with synthetic data. To verify a change locally with Python 3.12 and uv, run these commands from the repository root.

```sh
uv sync --locked --extra dev --extra workouts
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest
docker compose -f docker-compose.yml.example config --quiet
```

Garmin responses in the regression suite are synthetic or mocked. A test of the protocol and token handling does not establish that a specific account or remote client can connect. For owner-run setup checks, see [first sync](runbook.md#verify-the-first-sync), [MCP client verification](mcp.md#verify-the-connection), and [workout publication](workouts.md#verify-publication).
