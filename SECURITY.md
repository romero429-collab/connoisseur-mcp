# Security Policy

## Zero-Trust Security Architecture

Connoisseur AI is engineered with defense-in-depth controls suitable for commercial hospitality deployments:

1. **Subprocess Credential Scrubbing (Least-Privilege Env)**
   - Both the Gradio concierge host (`app.py`) and reference MCP client (`client.py`) spawn `server.py` over stdio using an explicit OS environment allowlist (`build_scrubbed_env()`).
   - Host secrets (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `WATSONX_APIKEY`, and all non-allowlisted variables) are **never** forwarded to the MCP server subprocess.
2. **Strict Read-Only Path Containment**
   - `data_loader.safe_resolve_path()` and `get_data_dir()` enforce canonical path resolution (`Path.resolve(strict=True)`) and verify `is_relative_to(PROJECT_ROOT)` and `is_relative_to(data_dir)`.
   - Parent directory traversal (`..`), absolute paths, drive-letter paths, UNC paths, null bytes, symlink escapes, and non-regular files are unconditionally rejected.
   - Catalog reads are strictly read-only with a hard 5 MB file size limit (`MAX_FILE_SIZE_BYTES`).
3. **Runtime Tool Allowlist & Prompt Isolation**
   - MCP tool schemas are discovered dynamically at runtime (`discover_mcp_tools`). Every LLM-emitted tool call is verified against the live server allowlist before `call_tool()` executes.
   - Tool payloads are isolated inside structured `ToolMessage` turns and never interpolated into `SystemMessage`.
4. **Bounded Execution & Sanitized Error Boundaries**
   - Hard runtime limits enforce `MAX_TOOL_ITERATIONS = 6`, `TOOL_CALL_TIMEOUT_SEC = 15.0`, `MAX_USER_PROMPT_CHARS = 2000`, `MAX_QUERY_LENGTH = 500`, and `max_results` clamping `[1, 20]`.
   - Unexpected exceptions are logged to `stderr` and returned as sanitized messages with zero stack traces exposed to end users.
5. **Network & Container Hardening**
   - `app.py` defaults to localhost (`127.0.0.1`) with `share=False` hardcoded to prevent accidental public tunnels.
   - The Google Cloud Run container (`cloud/gcp/Dockerfile`) executes as a non-root user (`appuser`, UID `10001`) with `allowPrivilegeEscalation: false`.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 1.0.x   | Yes       |

## Reporting a Vulnerability

If you discover a security vulnerability in Connoisseur AI:

1. **Do not** open a public GitHub issue with exploit details or exposed credentials.
2. Use GitHub's **Private Vulnerability Reporting** ("Report a vulnerability" under the repository Security tab) or contact the maintainer directly.
3. Include a clear description of the issue, reproduction steps, affected files, and any suggested mitigation.

We aim to acknowledge reports within 48 hours and publish verified patches promptly.
