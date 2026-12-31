# Contributing to Connoisseur AI

Thank you for your interest in improving **Connoisseur AI**! We welcome bug fixes, hospitality dataset enhancements, new LLM provider adapters, and documentation improvements.

## Local Development Setup

```bash
git clone https://github.com/your-org/connoisseur-mcp.git
cd connoisseur-mcp

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

## Running Verification & Tests

Run syntax checks, live MCP stdio smoke tests, and the full `pytest` suite before opening a pull request:

```bash
python -m py_compile data_loader.py server.py client.py app.py scripts/smoke_test.py
python scripts/smoke_test.py
pytest -v tests/
```

## Coding Standards & Guardrails

- **Python 3.11+ type hints** with `from __future__ import annotations`.
- **Stdio purity in `server.py`**: never write to `stdout` in the MCP server; route all logging to `sys.stderr`.
- **Zero-Trust controls**: preserve subprocess environment scrubbing, `safe_resolve_path` containment, dynamic tool allowlists, and bounded ReAct iteration caps.
- **Zero committed secrets**: keep `.env` untracked and update `.env.example` when introducing new configuration variables.

## Pull Request Checklist

- [ ] Code compiles cleanly with `python -m py_compile`
- [ ] `python scripts/smoke_test.py` passes with exit code `0`
- [ ] `pytest -v tests/` passes 100% with new unit/integration tests covering your changes
- [ ] Documentation (`README.md`, `cloud/gcp/README.md`, `.env.example`) updated where applicable
- [ ] No API keys, credentials, or personal local paths included in commits

## GitHub Actions CI Template

A ready-to-enable GitHub Actions CI workflow is included at [`docs/ci-workflow.yml`](docs/ci-workflow.yml). Copy it to `.github/workflows/ci.yml` (once your GitHub token has the `workflow` scope) to activate automated CI runs on every push and pull request.
