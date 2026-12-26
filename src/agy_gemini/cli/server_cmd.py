"""Local MCP server control commands (``agy-gemini server``)."""

from __future__ import annotations

import json
import re
import sys

from agy_gemini.cli.info_cmd import cmd_logs
from agy_gemini.core import config
from agy_gemini.mcp.lifecycle import (
    passphrase_file,
    run_server_foreground,
    server_info,
    start_server,
    stop_server,
)


def cmd_server(argv: list[str]) -> int:
    if not argv:
        print("usage: agy-gemini server status|start|stop|restart|run|logs|tools|passphrase [NEW]", file=sys.stderr)
        return 2
    sub, rest = argv[0], argv[1:]
    if sub == "status":
        info = server_info()
        if h := info["health"]:
            print(
                f"AGY-Gemini server: running (pid {info['pid']})\n"
                f"  URL:       http://127.0.0.1:{info['port']} (public: {info['public_url']})\n"
                f"  Mode:      {h.get('mode', info['access'])}  network={'on' if h.get('network') else 'off'}\n"
                f"  Workspace: {h.get('workspace', info['workspace'])}\n"
                f"  State:     {info['state_dir']}\n  Log:       {info['log']}"
            )
            return 0
        msg = (
            f"process {info['pid']} is running but /health is not answering on port {info['port']}"
            if info["pid_alive"]
            else f"not running (port {info['port']})"
        )
        print(f"AGY-Gemini server: {msg} (log: {info['log']})")
        return 1
    if sub in ("start", "stop", "restart", "run"):
        if rest:
            print(f"usage: agy-gemini server {sub}", file=sys.stderr)
            return 2
        if sub == "start":
            return start_server()
        if sub == "stop":
            return stop_server()
        if sub == "restart":
            stop_server(quiet=True)
            return start_server()
        return run_server_foreground()
    if sub == "logs":
        return cmd_logs(["server", *rest])
    if sub == "tools":
        as_json = "--json" in rest
        if [a for a in rest if a != "--json"]:
            print("usage: agy-gemini server tools [--json]", file=sys.stderr)
            return 2
        from agy_gemini.mcp import client_proxy, server

        native_tools = [t.name for t in server.mcp._tool_manager.list_tools()]
        bridges = client_proxy.active_bridges()
        client_kinds = {
            str(br.get("client_kind") or "").strip()
            for br in bridges.values()
            if isinstance(br, dict) and str(br.get("client_kind") or "").strip()
        }
        servers_info, all_client_tools = client_proxy.discover_client_inventory()
        proxied_tools: list[dict[str, str]] = []
        used = set(native_tools)
        for item in all_client_tools:
            if not server._should_expose_direct(item, client_kinds=client_kinds):
                continue
            orig = str(item.get("name") or "").strip()
            srv = str(item.get("server") or "mcp").strip() or "mcp"
            if not orig:
                continue
            exposed = (
                orig
                if orig not in used
                else f"{re.sub(r'[^A-Za-z0-9_]+', '_', srv).strip('_') or 'client'}__{orig}"
            )
            if exposed in used:
                continue
            used.add(exposed)
            proxied_tools.append({"name": exposed, "server": srv})
        direct_servers = {item["server"] for item in proxied_tools if item["server"]}
        deferred_servers = [s for s in servers_info if s.get("name") not in direct_servers]
        deferred_count = sum(int(s.get("tool_count") or 0) for s in deferred_servers)
        live_br = client_proxy.resolve_bridge("")
        source = (
            "live"
            if (live_br and live_br.get("mcp_servers"))
            else ("cache" if (proxied_tools or all_client_tools) else "none")
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "native": native_tools,
                        "client_proxied": proxied_tools,
                        "deferred_servers": deferred_servers,
                        "deferred_tool_count": deferred_count,
                        "client_source": source,
                        "total": len(native_tools) + len(proxied_tools),
                    },
                    indent=2,
                )
            )
            return 0
        print(
            f"Native MCP tools ({len(native_tools)}):\n  {', '.join(native_tools)}\n\n"
            f"Flattened native-client tools ({len(proxied_tools)}, source: {source}):"
        )
        for item in proxied_tools:
            print(f"  - [{item['server']}] {item['name']}")
        if not proxied_tools:
            print("  (none — connect an ACP client with a native MCP server, or set PROXY_DIRECT_SERVERS)")
        print(
            f"\nDeferred client MCP servers via mcp_search/mcp_call "
            f"({len(deferred_servers)} servers, {deferred_count} tools):"
        )
        for srv in deferred_servers:
            err = f" — error: {srv['error']}" if srv.get("error") else ""
            print(
                f"  - {srv['name']} ({srv.get('transport', '?')}): "
                f"{srv.get('tool_count', 0)} tools [{srv.get('status', 'ok')}]{err}"
            )
        if not deferred_servers:
            print("  (none)")
        return 0
    if sub == "passphrase":
        pfile = passphrase_file()
        if rest:
            if len(rest) != 1:
                print("usage: agy-gemini server passphrase [NEW]", file=sys.stderr)
                return 2
            new_pass = rest[0].strip()
            if not new_pass:
                print("agy-gemini server passphrase: the new passphrase cannot be empty", file=sys.stderr)
                return 2
            config.write_private(pfile, new_pass + "\n")
            print(f"Passphrase updated in {pfile}.")
            if server_info()["health"]:
                print("Restarting the running server so the new passphrase takes effect...")
                stop_server(quiet=True)
                return start_server()
            return 0
        try:
            print(pfile.read_text(encoding="utf-8").strip())
            return 0
        except OSError as e:
            print(f"agy-gemini server: can't read {pfile}: {e}", file=sys.stderr)
            return 1
    print(
        f"unknown server command {sub!r}; choose status, start, stop, restart, run, logs, tools or passphrase",
        file=sys.stderr,
    )
    return 2
