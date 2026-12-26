# AGY-Gemini

**Run the Gemini web app as a native Windows coding agent.** AGY-Gemini connects `gemini.google.com` to your local workspace through a Streamable HTTP [MCP](https://modelcontextprotocol.io) server, a direct Chrome DevTools Protocol (CDP) browser bridge, an [Agent Client Protocol (ACP)](https://agentclientprotocol.com) stdio agent (for editors like T3 Code and Zed), and a terminal CLI.

> Inspired by and ported from [Wizhill05/agy-at-home](https://github.com/Wizhill05/agy-at-home) for native Windows.
> Not affiliated with or endorsed by Google. "AGY" is only this project's name.

> [!WARNING]
> **Use at your own risk.** Automating the Gemini web app may go against Google's Terms of Service and could result in account limits, suspension, or bans. Consider using a secondary Google account; AGY-Gemini already isolates its own Chromium profile (`%LOCALAPPDATA%\AGY-Gemini\browser-profile`) from your daily browser.

## Architecture

```mermaid
flowchart LR
    CLI["Terminal CLI<br/>agy-gemini ask"] --> Runner["Runner & Bridge<br/>(Python + CDP)"]
    ACP["ACP Clients<br/>(T3 Code, Zed, etc.)"] --> Runner
    Runner -- "CDP WebSocket" --> Chrome["Dedicated Chromium<br/>gemini.google.com"]
    Chrome -- "MCP tool calls<br/>(HTTPS / OAuth 2.1)" --> Tunnel["Public HTTPS Tunnel<br/>(Tailscale Funnel)"]
    Tunnel --> MCP["Local MCP Server<br/>(AppContainer / Full)"]
    MCP --> WS["Workspace<br/>Files & Shell"]
    MCP -. "activity.jsonl &<br/>submit_answer" .-> Runner
```

## Features

- **Native Windows 10/11** — Direct filesystem, Chromium CDP WebSocket automation, and Python 3.12+ runtime with no WSL or external Node helper daemon.
- **ACP + CLI** — Use interactively from any ACP-compatible editor (`agy-gemini acp`, with ready-made snippets for generic ACP, T3 Code, and Zed) or directly in your terminal (`agy-gemini ask`).
- **Dynamic model discovery** — Reads available models live from your Gemini web UI picker instead of hardcoding model tiers.
- **Local MCP server** — Streamable HTTP server with OAuth 2.1 + PKCE, file/search/shell tools, structured `submit_answer` delivery, and optional **Windows AppContainer** sandboxing (`ACCESS=sandbox` or `ACCESS=full`).
- **Session & browser lifecycle** — Headed bottom-left non-focus-stealing Chromium by default (`AGY_GEMINI_HEADLESS=0`; opt-in headless via `AGY_GEMINI_HEADLESS=1`), optional warm tab preloading, persistent per-session conversations, automatic background cleanup of retired Gemini web chats, and automatic visible-browser recovery if Google verification appears.

## Quick Start

### Prerequisites

- **Windows 10/11** and **Python 3.12+**
- A **Chromium-based browser** (Chrome, Edge, or Brave)
- A **public HTTPS tunnel** to reach your local MCP server (e.g., [Tailscale Funnel](https://tailscale.com/kb/1223/funnel))
- A **Google account** with custom connectors enabled in the Gemini web app

### Install & Setup

```powershell
git clone https://github.com/Chandresh726/AGY-Gemini.git
cd AGY-Gemini
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

Run the guided setup wizard (resumable if interrupted):

```powershell
.\.venv\Scripts\agy-gemini.exe setup
.\.venv\Scripts\agy-gemini.exe doctor
```

### Usage

```powershell
# Ask from the terminal
agy-gemini ask "why does the build fail?"

# Print an ACP client config snippet
agy-gemini config acp          # generic ACP (default)
agy-gemini config t3           # T3 Code
agy-gemini config zed          # Zed

# Everyday management
agy-gemini status
agy-gemini browser open        # open visible browser for Google sign-in
agy-gemini browser restart     # return to headless mode
agy-gemini server status|start|stop|restart|logs
agy-gemini chats status|clean|drain
agy-gemini tunnel status
```

## Configuration & Security

State and configuration live under `%LOCALAPPDATA%\AGY-Gemini` (override with `AGY_GEMINI_HOME`):

- `config.env` — agent/browser settings (`AGY_GEMINI_HEADLESS`, `AGY_GEMINI_WARM_TAB`, `AGY_GEMINI_AUTO_DELETE_CHATS`, `AGY_GEMINI_CHAT_TTL_HOURS`, etc.)
- `server.env` — MCP server settings (`PORT`, `PUBLIC_URL`, `ACCESS=sandbox|full`, `WORKSPACE`, `ALLOW_NETWORK`, `CLIENT_PROFILE`, `SANDBOX_EXTRA_ROOTS`, `SANDBOX_EXTRA_RX`)

Run `agy-gemini config list` to inspect active settings. See [SECURITY.md](SECURITY.md) for sandbox boundaries, `ACCESS=full` caveats, and AppContainer details.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
