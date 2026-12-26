"""AGY-Gemini MCP server: lean app factory, entrypoint, and backwards-compatible facade (zero import-time side effects)."""

from __future__ import annotations

import atexit
import os
import secrets
import socket
import sys
from pathlib import Path

from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver.exceptions import ToolError

from agy_gemini.core import config, winplat
from agy_gemini.mcp import (
    client_proxy,
    confinement,
    fs_tools,
    oauth,
    routes,
    sandbox,
    tools,
)
from agy_gemini.mcp.activity import (
    _MAX_DIFF_OLD_BYTES,
    _PERM_LOCK,
    _RUN_PROGRESS_INTERVAL_S,
    _SESSION_ALLOW_ALWAYS,
    ACTIVITY_MAX,
    MAX_OUTPUT,
    _capture_write_diff_extra,
    _capture_write_old_text,
    _current_call_id,
    _current_mcp_session,
    _current_turn_sid,
    _estimate_chars,
    _mask_host_paths,
    _request_acp_permission,
    _result_ok,
    _tool_begin,
    _tool_fail,
    _truncate,
    activity,
    safe,
)
from agy_gemini.mcp.confinement import (
    _is_hidden,
    _matching_root,
    _matching_skill_root,
    _resolve_joined,
    _sandbox_roots,
    _sandbox_roots_cached,
    _sandbox_skill_roots,
    _session_default_cwd,
    _translate_sandbox_cwd,
    allowed,
    check,
    open_checked,
    resolve,
    shown,
)
from agy_gemini.mcp.proxy_server import (
    ProxyMCPServer,
    _build_client_tool_result,
    _extract_raw_output,
    _inject_session_id_schema,
    _require_bridge,
    _resolve_client_bridge,
    _should_expose_direct,
    _with_session_id_param,
)
from agy_gemini.mcp.routes import (
    _BROWSER_ENSURE_HEADER,
    _BROWSER_ENSURE_TOKEN,
    _PROXY_FORWARD_HEADERS,
    _header_items,
    _is_direct_loopback,
    _is_loopback_host_header,
    browser_ensure_endpoint,
    health,
    login,
    usage_endpoint,
)
from agy_gemini.mcp.tools import (
    _MAX_STREAM_BYTES,
    READ,
    SKIP_DIRS,
    SKIP_FILE_GLOBS,
    WRITE,
    _command_env,
    _iter_visible_tree,
    _run_popen_streaming,
    _shell_argv,
    ask_user,
    delete_file,
    edit_file,
    glob,
    list_files,
    mcp_call,
    mcp_search,
    read_file,
    report_progress,
    run_command,
    search,
    submit_answer,
    update_plan,
    write_file,
)

HERE = Path(__file__).resolve().parent.parent
_EFFECTIVE_ENV = {**config.read_env_file(config.SERVER_ENV), **{k: v for k, v in os.environ.items() if v != ""}}
_SETTINGS = config.server_settings(_EFFECTIVE_ENV)

FULL = _SETTINGS["ACCESS"] == "full"
HOME = str(Path.home())
PORT = int(_SETTINGS["PORT"])
PUBLIC_URL = _SETTINGS["PUBLIC_URL"]
STATE_DIR = Path(_SETTINGS["STATE_DIR"]).expanduser()
ROOT = "/" if FULL else _SETTINGS["WORKSPACE"]
CLIENT_PROFILE = _SETTINGS["CLIENT_PROFILE"]
EXTRA_ROOTS: tuple[tuple[str, str], ...] = () if FULL else tuple(_SETTINGS["SANDBOX_EXTRA_ROOTS"])
ALLOW_NETWORK = FULL or _SETTINGS["ALLOW_NETWORK"] == "1"
EXTRA_RX = _SETTINGS["SANDBOX_EXTRA_RX"]
SANDBOX_PATH = config.SANDBOX_PATH
SCOPE = "workspace"
ACCESS_TTL, REFRESH_TTL = 7 * 24 * 3600, 30 * 24 * 3600

PROXY_DIRECT_MODE, PROXY_DIRECT_SERVERS = client_proxy.parse_direct_servers(_EFFECTIVE_ENV.get("PROXY_DIRECT_SERVERS"))
PASSPHRASE_FILE = STATE_DIR / "passphrase"
ACTIVITY_LOG = STATE_DIR / "activity.jsonl"
BROWSER_ENSURE_TOKEN_FILE = STATE_DIR / "browser-ensure.token"
HIDDEN, UNHIDE, READONLY, WRITABLE = confinement.build_protection_lists(
    here=HERE,
    state_dir=STATE_DIR,
    full=FULL,
    client_profile=CLIENT_PROFILE,
)

SCOPE_NOTE = (
    "This grants whoever you authorize full access to this computer as the user running the server: "
    "every file that user can read or write, and a cmd.exe shell with network access."
    if FULL
    else "This grants file and sandboxed shell access to one folder on this computer."
)

Provider = oauth.Provider
_find_rg = fs_tools.find_rg

_PASSPHRASE: str | None = None
_PROVIDER: oauth.Provider | None = None
_MCP: ProxyMCPServer | None = None
_APP = None


def _instructions() -> str:
    if FULL:
        lead = "Coding agent connected to a full-access Windows workspace via AGY-Gemini."
    else:
        extra_roots = [p for p, _ in _sandbox_roots()[1:]]
        roots_note = f"{SANDBOX_PATH} (plus {', '.join(extra_roots)})" if extra_roots else SANDBOX_PATH
        lead = f"Coding agent connected to a sandboxed Windows workspace at {roots_note} ({'network on' if ALLOW_NETWORK else 'no network'}) via AGY-Gemini."
    return (
        f"{lead} "
        "Pass cwd=<project> or absolute paths (relative paths without cwd resolve against the user's home directory), "
        "and pass session_id=<id> (or agy_session_id when a tool already defines session_id) whenever sid: <id> appears in the prompt header. "
        f"Leave {config.STATE_FOLDER} untouched.\n\n"
        "Use workspace tools (read_file, edit_file, write_file, search, glob, run_command) to inspect, edit, and verify changes. "
        "For multi-step work, call report_progress at key milestones, use update_plan to track steps, and use ask_user only when blocked on a user decision. "
        "When a task involves an attached external MCP server listed in session context, use mcp_search and mcp_call. "
        "When a task matches a skill in [Available Skills], read its SKILL.md with read_file before proceeding.\n\n"
        'Deliver final answers for [qN | ...] prompts with submit_answer(project="<project>", question_id="<qN>", answer="<Markdown>").'
    )


def get_passphrase() -> str:
    global _PASSPHRASE
    if _PASSPHRASE is None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if not PASSPHRASE_FILE.exists():
            config.write_private(PASSPHRASE_FILE, secrets.token_urlsafe(18) + "\n")
        _PASSPHRASE = PASSPHRASE_FILE.read_text(encoding="utf-8").strip()
    return _PASSPHRASE


def get_provider() -> oauth.Provider:
    global _PROVIDER
    if _PROVIDER is None:
        _PROVIDER = oauth.Provider(
            STATE_DIR / "oauth.json",
            public_url=PUBLIC_URL,
            access_ttl=ACCESS_TTL,
            refresh_ttl=REFRESH_TTL,
        )
    return _PROVIDER


def get_mcp() -> ProxyMCPServer:
    global _MCP
    if _MCP is None:
        inst = ProxyMCPServer(
            name="agy-gemini",
            instructions=_instructions(),
            auth_server_provider=get_provider(),
            auth=AuthSettings(
                issuer_url=PUBLIC_URL,
                resource_server_url=f"{PUBLIC_URL}/mcp",
                validate_token_resource=False,
                client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
                revocation_options=RevocationOptions(enabled=True),
            ),
        )
        tools.register_tools(inst, full=FULL, allow_network=ALLOW_NETWORK)
        routes.register_routes(inst)
        _MCP = inst
    return _MCP


def init_runtime() -> None:
    """Perform runtime directory/passphrase/path initialization (deferred out of module import)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not FULL:
        os.makedirs(ROOT, exist_ok=True)
    get_passphrase()
    if STATE_DIR != config.STATE_DIR:
        client_proxy.configure_paths(STATE_DIR)


def create_app():
    return routes.build_asgi_app(get_mcp(), public_url=PUBLIC_URL, provider=get_provider())


def __getattr__(name: str):
    global _APP
    if name == "app":
        if _APP is None:
            _APP = create_app()
        return _APP
    if name == "mcp":
        inst = get_mcp()
        globals()["mcp"] = inst
        return inst
    if name == "provider":
        inst = get_provider()
        globals()["provider"] = inst
        return inst
    if name == "PASSPHRASE":
        val = get_passphrase()
        globals()["PASSPHRASE"] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _ensure_stdio_log() -> None:
    if sys.stdout is None or sys.stderr is None:
        log_f = os.fdopen(config.open_log_file(config.SERVER_LOG, 5 * 1024 * 1024), "a", encoding="utf-8", errors="replace", buffering=1)
        atexit.register(log_f.flush)
        if sys.stdout is None:
            sys.stdout = sys.__stdout__ = log_f
        if sys.stderr is None:
            sys.stderr = sys.__stderr__ = log_f


def main() -> None:
    import uvicorn

    _ensure_stdio_log()
    init_runtime()
    if not FULL:
        try:
            sandbox.ensure_profile()
        except Exception as exc:
            print(f"[agy-gemini server] warning: sandbox profile setup failed: {exc}", flush=True)
    roots_desc = " ".join(f"{pfx}={r}" for pfx, r in _sandbox_roots()) or f"workspace={ROOT}"
    print(f"[agy-gemini server] {PUBLIC_URL} port={PORT} mode={'full' if FULL else 'sandbox'} {roots_desc} network={ALLOW_NETWORK}", flush=True)
    uvicorn_config = uvicorn.Config(create_app(), host="127.0.0.1", port=PORT, log_level="info", proxy_headers=True)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if winplat.IS_WINDOWS else socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", PORT))
        config.write_private(config.SERVER_PID, str(os.getpid()))
        config.write_private(BROWSER_ENSURE_TOKEN_FILE, _BROWSER_ENSURE_TOKEN + "\n", fsync=False)
        try:
            uvicorn.Server(uvicorn_config).run(sockets=[listener])
        finally:
            if config.read_pid(config.SERVER_PID) == os.getpid():
                config.SERVER_PID.unlink(missing_ok=True)
                BROWSER_ENSURE_TOKEN_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.modules.setdefault("agy_gemini.mcp.server", sys.modules[__name__])
    main()


__all__ = [
    "ACCESS_TTL",
    "ACTIVITY_LOG",
    "ACTIVITY_MAX",
    "ALLOW_NETWORK",
    "BROWSER_ENSURE_TOKEN_FILE",
    "CLIENT_PROFILE",
    "EXTRA_ROOTS",
    "EXTRA_RX",
    "FULL",
    "HERE",
    "HIDDEN",
    "HOME",
    "MAX_OUTPUT",
    "PASSPHRASE_FILE",
    "PORT",
    "PROXY_DIRECT_MODE",
    "PROXY_DIRECT_SERVERS",
    "PUBLIC_URL",
    "Provider",
    "ProxyMCPServer",
    "READ",
    "READONLY",
    "REFRESH_TTL",
    "ROOT",
    "SANDBOX_PATH",
    "SCOPE",
    "SCOPE_NOTE",
    "SKIP_DIRS",
    "SKIP_FILE_GLOBS",
    "STATE_DIR",
    "ToolError",
    "UNHIDE",
    "WRITABLE",
    "WRITE",
    "_BROWSER_ENSURE_HEADER",
    "_BROWSER_ENSURE_TOKEN",
    "_EFFECTIVE_ENV",
    "_MAX_DIFF_OLD_BYTES",
    "_MAX_STREAM_BYTES",
    "_PERM_LOCK",
    "_PROXY_FORWARD_HEADERS",
    "_RUN_PROGRESS_INTERVAL_S",
    "_SESSION_ALLOW_ALWAYS",
    "_SETTINGS",
    "_build_client_tool_result",
    "_capture_write_diff_extra",
    "_capture_write_old_text",
    "_command_env",
    "_current_call_id",
    "_current_mcp_session",
    "_current_turn_sid",
    "_estimate_chars",
    "_extract_raw_output",
    "_find_rg",
    "_header_items",
    "_inject_session_id_schema",
    "_is_direct_loopback",
    "_is_hidden",
    "_is_loopback_host_header",
    "_iter_visible_tree",
    "_mask_host_paths",
    "_matching_root",
    "_matching_skill_root",
    "_request_acp_permission",
    "_require_bridge",
    "_resolve_client_bridge",
    "_resolve_joined",
    "_result_ok",
    "_run_popen_streaming",
    "_sandbox_roots",
    "_sandbox_roots_cached",
    "_sandbox_skill_roots",
    "_session_default_cwd",
    "_shell_argv",
    "_should_expose_direct",
    "_tool_begin",
    "_tool_fail",
    "_translate_sandbox_cwd",
    "_truncate",
    "_with_session_id_param",
    "activity",
    "allowed",
    "ask_user",
    "browser_ensure_endpoint",
    "check",
    "client_proxy",
    "config",
    "create_app",
    "delete_file",
    "edit_file",
    "get_mcp",
    "get_passphrase",
    "get_provider",
    "glob",
    "health",
    "init_runtime",
    "list_files",
    "login",
    "main",
    "mcp_call",
    "mcp_search",
    "open_checked",
    "read_file",
    "report_progress",
    "resolve",
    "run_command",
    "safe",
    "sandbox",
    "search",
    "shown",
    "submit_answer",
    "update_plan",
    "usage_endpoint",
    "write_file",
]
