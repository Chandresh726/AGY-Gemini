# Security Policy

## Security Model Overview

AGY-Gemini runs a local Streamable HTTP MCP server (typically exposed to the Gemini web app via a private tunnel such as Tailscale Funnel) secured by OAuth 2.1 with PKCE and a local passphrase stored in `%LOCALAPPDATA%\AGY-Gemini\state\passphrase`.

- **Default (`ACCESS=sandbox`)**: File tools are confined to `WORKSPACE` (and any explicitly configured `SANDBOX_EXTRA_ROOTS`), and `run_command` executes inside a Windows AppContainer with Job Object cleanup.
- **Full access (`ACCESS=full`)**: File tools can access the host filesystem (excluding protected paths), and `run_command` executes unsandboxed as the logged-in Windows user. Only enable `ACCESS=full` when you understand and accept that risk.
- **Credentials & State**: OAuth tokens, passphrases, and browser profiles are stored locally under `%LOCALAPPDATA%\AGY-Gemini` and are never committed to the repository.

## Reporting a Vulnerability

If you discover a security vulnerability (such as an OAuth bypass, path traversal out of `WORKSPACE`, or AppContainer escape), please **do not** open a public GitHub issue with exploit details.

Instead, report it privately via GitHub Security Advisories ("Report a vulnerability" in the repository's **Security** tab) with:

1. A description of the vulnerability and affected component.
2. Steps to reproduce or a minimal proof of concept.
3. Any suggested mitigation or patch.
