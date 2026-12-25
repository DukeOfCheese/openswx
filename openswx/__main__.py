"""openswx command line.

  openswx [FILE]                               desktop application (native window; default)
  python -m openswx serve [--port 8765]        web UI + REST + MCP (streamable HTTP at /mcp)
  python -m openswx mcp [--port 8765] [--no-ui] MCP over stdio for agents, plus the live web UI
  python -m openswx sldinfo FILE.SLDPRT [--extract DIR]
  python -m openswx token                      the token agents send to MCP over HTTP (Authorization: Bearer)
  openswx-cli register-file-types [--exe EXE] [--solidworks]  .oswprt/.oswasm open in openswx; Open with for STEP/Parasolid (and SOLIDWORKS files with --solidworks)
  openswx-cli unregister-file-types           remove those file associations again
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="openswx")
    sub = ap.add_subparsers(dest="cmd")
    d = sub.add_parser("desktop", help="run openswx as a desktop application (default)")
    d.add_argument("file", nargs="?", help="document to open")
    d.add_argument("--port", type=int, default=8765)
    s = sub.add_parser("serve", help="run the web UI (and MCP over HTTP at /mcp)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--open", action="store_true", help="open the browser")
    s.add_argument("--file", help="part to open on start (.oswprt/.step)")
    s.add_argument("--no-token", action="store_true", help="do not ask for the token (this computer only)")
    s.add_argument("--share", action="store_true", help="also print a view-only link: whoever opens it sees the model live but cannot change it")
    s.add_argument("--workspace", help="folder agents (MCP) may read and write files in; elsewhere is refused")
    s.add_argument("--toolsets", help="MCP tools listed at first: core (default), all, or e.g. core,assembly,drawing")
    s.add_argument("--allow-remote", action="store_true", help="allow --host to be an address other computers can reach")
    t = sub.add_parser("token", help="print the token for agents (MCP over HTTP)")
    t.add_argument("--page", action="store_true", help="print the whole link to your openswx page instead: keep it to yourself")
    t.add_argument("--port", type=int, default=8765, help="with --page: the port openswx runs on")
    m = sub.add_parser("mcp", help="run the MCP server over stdio")
    m.add_argument("--host", default="127.0.0.1")
    m.add_argument("--port", type=int, default=8765)
    m.add_argument("--no-ui", action="store_true",
                   help="do not offer the live web UI (with --standalone, do not start it at all)")
    m.add_argument("--standalone", action="store_true",
                   help="always serve MCP from this process over stdio (by default it relays to the openswx window open on "
                        "this computer, and the agent can move to one later with connect_window)")
    m.add_argument("--workspace", help="folder agents (MCP) may read and write files in; elsewhere is refused")
    m.add_argument("--toolsets", help="MCP tools listed at first: core (default), all, or e.g. core,assembly,drawing")
    i = sub.add_parser("sldinfo", help="inspect a SOLIDWORKS file container")
    i.add_argument("file")
    i.add_argument("--extract", help="directory to extract streams and Parasolid data into")
    r = sub.add_parser("register-file-types", help="open .oswprt/.oswasm in openswx and add it to Open with (this user)")
    r.add_argument("--exe", help="program to register (default: openswx.exe next to this program)")
    r.add_argument("--solidworks", action="store_true",
                   help="also offer openswx in Open with for SOLIDWORKS files (.sldprt/.sldasm/.slddrw); their default program is never changed")
    sub.add_parser("unregister-file-types", help="remove the file associations register-file-types added")
    from openswx.shell import cli  # (headless one-shot tools: convert, render, massprops, check, drawing, script, diff)
    cli.add_parsers(sub)
    argv = [x for x in (sys.argv[1:] if argv is None else argv) if not x.startswith("-psn_")]  # (macOS Finder launch)
    if not argv or (argv[0] not in ("desktop", "serve", "mcp", "token", "sldinfo", "register-file-types", "unregister-file-types", "-h", "--help", *cli.COMMANDS)):
        argv = ["desktop", *argv]  # double-clicking openswx.exe (or opening a file with it) starts the app
    a = ap.parse_args(argv)
    if getattr(a, "workspace", None):
        os.environ["OPENSWX_WORKSPACE"] = str(Path(a.workspace).resolve())
    if getattr(a, "toolsets", None):
        os.environ["OPENSWX_TOOLSETS"] = a.toolsets

    if a.cmd in cli.COMMANDS:
        return cli.run(a)

    in_browser = False  # (the desktop app without a window of its own)

    if a.cmd == "desktop":
        from openswx.shell import desktop
        try:
            return desktop.run(a.port, a.file)
        except desktop.NoWebView:  # (Linux without GTK or Qt for Python, as in the packed app: use the browser)
            print("openswx: no web view (GTK or Qt) for a window of its own; opening in the browser instead. "
                  "Quit from the tray icon, or with Ctrl+C here.", file=sys.stderr)
        port, file = desktop._free_port(a.port), a.file
        a = ap.parse_args(["serve", "--open", "--port", str(port)])
        a.file, in_browser = file, True

    if a.cmd == "serve":
        from openswx.server import security
        remote = not security.is_loopback(a.host)
        if remote and not a.allow_remote:
            print(f"openswx: --host {a.host} lets other computers reach openswx; add --allow-remote if that is intended",
                  file=sys.stderr)
            return 2
        if remote and a.no_token:
            print("openswx: --no-token is only for this computer (not with --allow-remote)", file=sys.stderr)
            return 2
        token = None if a.no_token else security.user_token()
        from openswx import session as S
        from openswx.server.web_server import run
        if a.file:
            try:
                r = S.call("open_part", {"path": a.file}, "ui")  # (the file named on the command line: the user's)
                if r.get("needs") == "network_shares":  # (the page asks)
                    from openswx.system import shareask
                    shareask.at_start(a.file, r)
            except Exception as exc:  # noqa: BLE001 - as in the window: the app still opens, the error is reported
                if not in_browser:
                    raise
                print(f"openswx: could not open {a.file}: {exc}", file=sys.stderr)
        url = f"http://{a.host}:{a.port}/"
        link = url + (f"?token={token}&page={security.page_key()}" if token else "")
        if a.open:
            from openswx.system.browser import open_url
            threading.Timer(1.0, lambda: open_url(link)).start()
        print(f"openswx UI: {link}\nMCP (streamable HTTP): {url}mcp"
              + ("   header  Authorization: Bearer <token>  (the token: `openswx token`)" if token else ""), file=sys.stderr)
        view = security.view_token() if a.share and token else None
        if a.share and not token:
            print("openswx: --share needs the token (not with --no-token)", file=sys.stderr)
            return 2
        if view:
            print(f"view-only link: {url}?view={view}" + ("" if remote else "   (this computer only; for others add --host and --allow-remote)"),
                  file=sys.stderr)
        if token:  # (agents' `openswx mcp` relays with the user's token: a --no-token server is not offered to them)
            from openswx.server import windows
            windows.register(a.port, "serve")
        if in_browser:  # (no window to close: the tray icon quits it)
            from openswx.shell import tray
            tray.start("openswx is running", url=link)
        run(a.host, a.port, token=token, view_token=view, page_key=security.page_key() if token else None)
        return 0

    if a.cmd == "token":
        from openswx.server import security
        token = security.user_token()
        print(f"http://127.0.0.1:{a.port}/?token={token}&page={security.page_key()}" if a.page else token)
        return 0

    if a.cmd == "mcp":
        from openswx.shell import tray  # (MCP clients start this in the background: the tray icon shows it and quits it)
        if not (a.standalone or a.workspace or a.toolsets):  # (those options are this process's own: never relayed)
            from openswx.server import mcp_bridge, security
            if not security.is_loopback(a.host):
                print("openswx: the live UI of `mcp` is for this computer only (use `serve --allow-remote`)", file=sys.stderr)
                return 2
            mcp_bridge.main(a.host, a.port, quiet=a.no_ui)  # (the open window, or headless with the agent told to ask)
            return 0
        from openswx.server.mcp_server import build_mcp
        if not a.no_ui:
            from openswx.server import security
            if not security.is_loopback(a.host):
                print("openswx: the live UI of `mcp` is for this computer only (use `serve --allow-remote`)", file=sys.stderr)
                return 2
            token = security.user_token()

            def ui():
                try:
                    from openswx.server.web_server import run
                    run(a.host, a.port, mount_mcp=False, log_level="error", token=token, page_key=security.page_key())
                except (OSError, SystemExit) as exc:  # port busy: agents still work headless
                    print(f"openswx: web UI not started ({exc})", file=sys.stderr)
            threading.Thread(target=ui, daemon=True).start()
            link = f"http://{a.host}:{a.port}/?token={token}&page={security.page_key()}"
            print(f"openswx: live UI at http://{a.host}:{a.port}/  ({security.how_to_open(a.port)})", file=sys.stderr)
        tray.start("openswx MCP server running", url=None if a.no_ui else link)
        build_mcp().run("stdio")
        return 0

    if a.cmd == "sldinfo":
        from openswx.exchange.sldprt import extract, read_info
        info = read_info(a.file)
        if a.extract:
            info["extracted"] = extract(a.file, a.extract)
        print(json.dumps(info, indent=1))
        return 0
    if a.cmd in ("register-file-types", "unregister-file-types"):
        from openswx.system import fileassoc, plugins
        plugins.load_all()  # (formats plugins can open are offered in "Open with" too)
        if a.cmd == "unregister-file-types":
            print(json.dumps({"removed": fileassoc.unregister()}, indent=1))
            return 0
        exe = a.exe
        if not exe and getattr(sys, "frozen", False):  # the windowed app beside openswx-cli.exe (or its launcher)
            launcher = os.environ.get("OPENSWX_LAUNCHER_DIR")
            gui = Path(launcher) / "openswx.exe" if launcher else Path(sys.executable).with_name("openswx.exe")
            exe = str(gui if gui.exists() else Path(sys.executable))
        if not exe:
            print("pass --exe (the program files should open with) when running from source", file=sys.stderr)
            return 2
        print(json.dumps({"registered": fileassoc.register(exe, solidworks=a.solidworks)}, indent=1))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
