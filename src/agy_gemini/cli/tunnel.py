"""Tailscale Funnel helpers and ``agy-gemini tunnel`` command."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any

from agy_gemini.cli._args import parse_args
from agy_gemini.core import config, winplat


def tailscale_exe() -> str | None:
    if found := shutil.which("tailscale"):
        return found
    for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if os.path.isfile(p):
            return p
    return None


def tailscale_status() -> dict[str, Any]:
    out: dict[str, Any] = {
        "exe": tailscale_exe(),
        "backend": "not installed",
        "dns_name": "",
        "funnel_on": False,
        "funnel_ports": [],
        "funnel_rules": [],
        "serve_error": None,
    }
    ts = out["exe"]
    if not ts:
        return out
    try:
        r = winplat.run_hidden([ts, "status", "--json"], timeout=10)
        if r.returncode == 0:
            data = json.loads(r.stdout or "{}")
            out["backend"] = str(data.get("BackendState") or "unknown")
            out["dns_name"] = str((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
        else:
            out["backend"] = f"error: {(r.stderr or r.stdout or '').strip()[:160]}"
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        out["backend"] = f"error: {e}"
    try:
        r = winplat.run_hidden([ts, "serve", "status"], timeout=10)
        text = (r.stdout or "") + (r.stderr or "")
        if r.returncode == 0:
            out["funnel_ports"] = sorted(
                {int(m.group(1)) for m in re.finditer(r"proxy\s+https?://(?:127\.0\.0\.1|localhost):(\d+)", text)}
            )
            out["funnel_on"] = "Funnel on" in text
            out["funnel_rules"] = [s for line in text.splitlines() if (s := line.strip())]
        else:
            out["serve_error"] = text.strip()[:200] or f"exit {r.returncode}"
    except (OSError, subprocess.SubprocessError) as e:
        out["serve_error"] = str(e)
    return out


def funnel_targets_port(ts: dict[str, Any], port: int) -> bool:
    return bool(ts.get("funnel_on")) and int(port) in (ts.get("funnel_ports") or [])


def cmd_tunnel(argv: list[str]) -> int:
    sub = argv[0] if argv else "status"
    rest = argv[1:] if argv else []
    settings = config.server_settings()
    port = settings["PORT"]

    if sub == "status":
        if rest:
            print("usage: agy-gemini tunnel status", file=sys.stderr)
            return 2
        ts = tailscale_status()
        print(
            f"Tunnel type:  {'tailscale' if ts['exe'] else 'none detected'}\n"
            f"Public URL:   {settings['PUBLIC_URL']}\nLocal server: http://127.0.0.1:{port}"
        )
        if not ts["exe"]:
            print("Tailscale:    not installed (install Tailscale or expose PUBLIC_URL another way)")
            return 0
        print(f"Tailscale:    {ts['backend']}" + (f" ({ts['dns_name']})" if ts["dns_name"] else ""))
        if ts.get("serve_error"):
            print(f"Funnel check: unavailable ({ts['serve_error']})")
        elif funnel_targets_port(ts, port):
            print(f"Funnel:       present (a Funnel mapping proxies to 127.0.0.1:{port})")
        else:
            extra = f" (serve targets: {', '.join(str(p) for p in ts['funnel_ports'])})" if ts["funnel_ports"] else ""
            print(f"Funnel:       no mapping to 127.0.0.1:{port}{extra}")
        return 0
    if sub == "url":
        if rest:
            print("usage: agy-gemini tunnel url", file=sys.stderr)
            return 2
        print(settings["PUBLIC_URL"])
        return 0
    if sub == "up":
        if rest:
            print("usage: agy-gemini tunnel up", file=sys.stderr)
            return 2
        ts = tailscale_status()
        if not ts["exe"]:
            print("agy-gemini tunnel up: tailscale is not installed", file=sys.stderr)
            return 1
        if ts["backend"] == "Running":
            print(f"Tailscale is Running ({ts['dns_name'] or 'connected'}).")
            return 0
        try:
            r = subprocess.run(
                [ts["exe"], "up", "--timeout=30s"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=45,
                creationflags=winplat.no_window_flags(),
            )
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini tunnel up: tailscale up failed: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            print(
                "agy-gemini tunnel up: tailscale up did not connect. Run `tailscale up` in your own terminal"
                " and sign in if it asks.",
                file=sys.stderr,
            )
            for line in ((r.stdout or "") + "\n" + (r.stderr or "")).strip().splitlines()[-5:]:
                print(f"  {line}", file=sys.stderr)
            return 1
        ts = tailscale_status()
        if ts["backend"] == "Running":
            print(f"Tailscale is Running ({ts['dns_name'] or 'connected'}).")
            return 0
        print(f"Tailscale state: {ts['backend']}", file=sys.stderr)
        return 1
    if sub == "funnel":
        a = parse_args(
            "agy-gemini tunnel funnel",
            rest,
            lambda p: (
                p.add_argument("--port", type=int, default=port),
                p.add_argument("--https-port", type=int, default=8443),
                p.add_argument("--yes", action="store_true"),
            ),
        )
        if isinstance(a, int):
            return a
        ts = tailscale_status()
        if not ts["exe"]:
            print("agy-gemini tunnel funnel: tailscale is not installed", file=sys.stderr)
            return 1
        cmd = [ts["exe"], "funnel", "--bg", f"--https={a.https_port}", str(a.port)]
        print(
            f"This will run: {' '.join(cmd)}\nIt changes Tailscale's Funnel mapping for this machine. "
            "Stop any old server using the same public port first."
        )
        if not a.yes:
            print("Re-run with --yes to apply.")
            return 0
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=winplat.no_window_flags(),
            )
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini tunnel funnel: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            print(f"agy-gemini tunnel funnel: {(r.stderr or r.stdout or '').strip()[:400]}", file=sys.stderr)
            return 1
        print((r.stdout or "").strip() or "Funnel mapping applied.")
        return 0
    print(f"unknown tunnel command {sub!r}; choose status, up, url or funnel", file=sys.stderr)
    return 2
