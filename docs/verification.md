# v1.0 verification

This records the original v1.0 checks. The former `compose.yaml` and `config/analyzer.env.example` are referenced here as historical command inputs. Use `docker-compose.yml.example` for a new installation.

Development verification ran on Windows with CPython 3.12.1, uv 0.13.10, and Docker Compose v2.40.3. All authenticated API responses, FIT activities, and mail submissions were synthetic. The CI workflow repeats the checks on Linux and builds the image.

| Command from the repository root | Observed result |
| --- | --- |
| `.venv/Scripts/uv.exe lock` | Resolved and locked 28 packages. |
| `.venv/Scripts/uv.exe lock --check --offline` | Confirmed that the 28-package lock matches the project. |
| `.venv/Scripts/uv.exe sync --locked --extra dev --python $graPythonInstall` | Installed the locked development environment at `.wheelhouse/locked-venv` and built the editable package. |
| `.wheelhouse/locked-venv/Scripts/python.exe -m ruff check .` | All checks passed. |
| `.wheelhouse/locked-venv/Scripts/python.exe -m ruff format --check .` | All 26 files checked were already formatted. |
| `.wheelhouse/locked-venv/Scripts/python.exe -m mypy` | No issues in 13 source files. |
| `.wheelhouse/locked-venv/Scripts/python.exe -m pytest -q` | 32 passed. One POSIX SIGTERM test skipped on Windows. |
| `.wheelhouse/locked-venv/Scripts/python.exe -m pytest -q tests/test_worker.py::test_synthetic_ingest_repoll_restart_and_local_to_smtp tests/test_analysis.py::test_real_synthetic_fit_cli_worker_and_privacy` | Two offline smoke tests passed. They cover bootstrap, multi-run import, FIT subprocess decoding, privacy filtering, restart and opt-in delivery. |
| `.wheelhouse/docker-compose.exe --env-file config/analyzer.env.example config --quiet` | Exit 0 with the Linux template. |
| `.wheelhouse/docker-compose.exe --env-file .wheelhouse/compose-smoke/analyzer.env config --quiet` | Exit 0 with real scratch-directory bind paths. |
| `.venv/Scripts/uv.exe sync --locked --offline --no-dev --no-editable --python $graPythonInstall` | Built and installed a non-editable package at `.wheelhouse/package-venv` using the populated cache. |
| `.wheelhouse/package-venv/Scripts/garmin-run-analyzer.exe status`, `doctor`, `once` | Status and offline doctor returned valid JSON and exit 0 with a synthetic key. `once` returned `bootstrap_required` on stderr and exit 1. The installed package also validated `docs/examples/run.json`. |

`$graPythonInstall` denotes the locally installed Python 3.12 executable. The uv commands used a workspace-local `UV_CACHE_DIR` and `UV_PROJECT_ENVIRONMENT` for the verification environments. For a clean checkout, use the portable `uv sync` and `uv run` commands in the README.

Docker Engine was unavailable on this host. The Linux image build, container smoke test and POSIX SIGTERM test still need verification. No production account, data or credentials were accessed, no real email was sent, and no service was deployed. The Linux runbook lists the separate owner-run Garmin authentication, Fenix 8 FIT, Gmail and ChatGPT Work checks. [Linux runbook](runbook.md)

## Source tree

```text
compose.yaml, Dockerfile, .dockerignore
pyproject.toml, uv.lock
config/analyzer.env.example
src/garmin_run_analyzer/
  cli.py, config.py, worker.py, store.py, util.py
  garmin.py, fit.py, normalize.py, analysis.py
  payload.py, payload.schema.json, mail.py
tests/
  conftest.py, test_garmin.py, test_analysis.py
  test_worker.py, test_cli_mail.py
docs/
  architecture.md, garmin-api.md, runbook.md, chatgpt.md, verification.md
  payload.schema.json, examples/run.json
.github/workflows/ci.yml
README.md, AGENTS.md, CHANGELOG.md, .gitignore
```
