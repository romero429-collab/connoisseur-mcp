# Contributing to Connoisseur AI

Thank you for your interest in improving **Connoisseur AI V2.1**! We welcome bug fixes, hospitality dataset enhancements, new LLM provider adapters, security hardening improvements, and documentation updates.

## Local Development Setup

```bash
git clone https://github.com/your-org/connoisseur-mcp.git
cd connoisseur-mcp

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements-dev.txt
```

## Running Verification & Tests

Run syntax checks, index verification, live MCP stdio smoke tests, the full `pytest` suite, and the 5-suite eval harness before opening a pull request:

```bash
python -m py_compile api.py mcp_surface.py server.py data_loader.py store/models.py store/base.py store/embeddings.py store/sqlite_store.py engine/cache.py engine/guardrails.py engine/router.py scripts/build_index.py scripts/smoke_test.py evals/run_evals.py
python scripts/build_index.py --verify
python scripts/smoke_test.py --compact
pytest -v tests/
python evals/run_evals.py --target local
```

## Coding Standards & Guardrails

- **Python 3.11+ type hints** with `from __future__ import annotations`.
- **Stdio purity in `server.py`**: never write to `stdout` in the MCP server; route all logging to `sys.stderr`.
- **Zero-Trust controls**: preserve server-locked `TenantScope`, parameterized SQL, `CompetitorLeakGuard`, `BookingService` HMAC/atomic confirmation gates, `validate_provider_url` SSRF guards, rate limiting, and zero `.innerHTML` in `web/app.js`.
- **Zero committed secrets**: keep `.env` untracked and update `.env.example` when introducing new configuration variables.

## Pull Request Checklist

- [ ] Code compiles cleanly with `python -m py_compile`
- [ ] `python scripts/build_index.py --verify` and `python scripts/smoke_test.py --compact` pass with exit code `0`
- [ ] `pytest -v tests/` passes 100% with regression tests covering your changes
- [ ] `python evals/run_evals.py --target local` passes all 5 hard release gates
- [ ] Documentation (`README.md`, `SECURITY.md`, `cloud/gcp/README.md`, `.env.example`) updated where applicable
- [ ] No API keys, credentials, or personal local paths included in commits

## GitHub Actions CI Template

A ready-to-enable GitHub Actions CI workflow is included at [`docs/ci-workflow.yml`](docs/ci-workflow.yml). Copy it to `.github/workflows/ci.yml` to activate automated CI runs on every push and pull request.
