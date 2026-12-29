"""One openswx for the live collaboration tests: a separate process (each has its own APP), driven over
stdin/stdout (tests/collab_server.py starts it).

Requests are JSON lines:
    {"call": name, "args": {...}}       run a command as the UI would; -> {"result": ...} or {"error": "..."},
                                        with "seconds": how long the command took in this process
    {"mcp": tool, "args": {...}}        the same through the MCP server (M.build_mcp("core,collab,assembly"), server.call_tool:
                                        schema, argument coercion, refusal as a tool error); -> {"result": the tool's
                                        JSON} or {"error": the tool error's text}
    {"settle": seq, "timeout": s}       wait until the active cloud document is up to date with the server (at
                                        least at `seq`, nothing pending, nothing received waiting to be shown);
                                        -> {"digest": ...}
    {"digest": true}                    -> {"digest": ...} now
    {"offline": s}                      wait until the connection is seen to be lost; -> {"state": ...}
    {"dump": true}                      -> {"live": the shown part, "confirmed": the engine's} as the server keeps them
    {"builds": true}                    -> {"builds": {feature name: times built}} since the last such request
                                        (features rebuilt from cache are not counted)
Every answer is one JSON line. The active document is the one these look at; a cloud assembly's digest has its
components (name, pin, pose), failing mates and placeholders in place of a part's faces and features.

OPENSWX_TEST_PART_FORMAT=3 in the environment makes this openswx one of part format 3, with a test-only 2 -> 3
migration (migrate.use_test_format): the format upgrade tests run an old and a new openswx side by side.

The digest compares documents as the server keeps them: without the keys each user keeps for themself (rollback
bar, active configuration, name, ...), with long strings as blob references.
"""

from __future__ import annotations

import contextlib
import faulthandler
import hashlib
import json
import os
import sys
import tempfile
import time

os.environ.setdefault("OPENSWX_HOME", tempfile.mkdtemp(prefix="openswx-collab-peer-"))
for _k in ("OPENSWX_PLUGINS", "OPENSWX_AUTOSAVE", "OPENSWX_LOG", "OPENSWX_CACHE"):
    os.environ.setdefault(_k, "off")
os.environ.setdefault("OPENSWX_ISOLATE", "off")

from collab_server import fingerprint  # noqa: E402
from openswx import session as S  # noqa: E402

if os.environ.get("OPENSWX_TEST_PART_FORMAT") == "3":
    from openswx.exchange import migrate
    migrate.use_test_format()

OUT = sys.stdout
sys.stdout = sys.stderr  # (only answers on the real stdout)
BUILDS: dict[str, int] = {}


def _count_builds() -> None:
    """Count each feature built (PartDocument.rebuild calls its builder only for a feature not in its cache)."""
    from openswx.core.features import BUILDERS

    def counted(fn):
        def build(ctx, params, name):
            BUILDS[name] = BUILDS.get(name, 0) + 1
            return fn(ctx, params, name)
        return build
    for kind, fn in list(BUILDERS.items()):
        BUILDERS[kind] = counted(fn)


def _client():
    from openswx.collab import doc as client
    return client.client_for(S.APP.documents.get(S.APP.active)) if S.APP.active else None


def asm_digest(doc, c) -> dict:
    """digest() of a cloud assembly: its document as the server keeps it, each component's name, pin and pose (as
    shown), the failing mates, the placeholders and the volume."""
    st = c.status()
    with c.mu:
        confirmed = c.engine.confirmed()
    return {"seq": c.seq, "doc": fingerprint(c._content()), "confirmed": fingerprint(confirmed),
            "components": [[x.name, x.ref, [round(float(v), 6) for v in doc.shown_pose(x)]] for x in doc.components],
            "failing": sorted(doc.status.get("failing", [])), "volume": round(doc.summary()["volume_mm3"], 6),
            "placeholders": sorted(x.name for x in doc.components if x.placeholder is not None),
            "pending": st.get("pending"), "state": st.get("state")}


def digest() -> dict:
    from openswx.collab import doc as client
    from openswx.core.assembly import AssemblyDocument
    with S.APP.lock:
        doc = S.APP.active_doc
        c = client.client_for(doc)
        if isinstance(doc, AssemblyDocument) and c is not None:
            return asm_digest(doc, c)
        live = client.plain(c.blobs.externalize(doc.to_dict(as_shared=True), full=True)) if c else client.plain(doc.to_dict())
        topo = doc.topology()
        names = sorted(str(f.get("name")) for f in topo["faces"]) + sorted(str(e.get("name")) for e in topo["edges"])
        st = c.status() if c else {}
        confirmed = None
        if c is not None:
            with c.mu:
                confirmed = c.engine.confirmed()
        return {"seq": c.seq if c else None, "doc": fingerprint(live),
                "confirmed": fingerprint(confirmed) if c else None,
                "names": hashlib.sha256("\n".join(names).encode()).hexdigest(), "faces": len(topo["faces"]),
                "volume": round(S.call("get_mass_properties")["volume"], 6) if doc.body is not None else 0.0,
                "features": [[f["id"], f["name"]] for f in doc.features],
                "errors": {f["name"]: (doc.state.get(f["name"]) or {}).get("error") for f in doc.features
                           if (doc.state.get(f["name"]) or {}).get("error")},
                "pending": st.get("pending"), "state": st.get("state")}


def dump() -> dict:
    from openswx.collab import doc as client
    with S.APP.lock:
        c = _client()
        live = c._content() if c.KIND == "assembly" else client.plain(
            c.blobs.externalize(S.APP.active_doc.to_dict(as_shared=True), full=True))
        with c.mu:
            confirmed = c.engine.confirmed()
    from openswx.collab import protected
    strip = protected.strip
    return {"live": strip(live), "confirmed": strip(confirmed)}


def settle(seq: int | None, timeout: float) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        c = _client()
        if c is not None and c.settled() and (seq is None or (c.seq or 0) >= seq):
            with S.APP.lock:  # (the applier may be about to show a change: take it between commands)
                if c.settled():
                    return digest()
        time.sleep(0.05)
    c = _client()
    raise TimeoutError(f"not settled after {timeout} s: {c.status() if c else 'no cloud document'}")


MCP = None


def mcp_call(tool: str, args: dict) -> dict:
    """One tool call through the MCP server of this process (core, collab and assembly toolsets)."""
    import asyncio

    global MCP
    if MCP is None:
        from openswx.server import mcp_server
        MCP = mcp_server.build_mcp("core,collab,assembly")
    try:
        r = asyncio.run(MCP.call_tool(tool, args))
    except Exception as exc:  # noqa: BLE001  (a refusal is a ToolError: the agent sees its text)
        return {"error": str(exc)}
    if getattr(r, "isError", False):
        return {"error": "".join(getattr(c, "text", "") for c in r.content)}
    return {"result": json.loads(r.content[0].text) if r.content else None}


def main() -> None:
    _count_builds()
    OUT.write(json.dumps({"ready": True}) + "\n")
    OUT.flush()
    for line in sys.stdin:
        req = json.loads(line)
        faulthandler.dump_traceback_later(150, file=sys.stderr)  # (stuck: show where, for the test's report)
        try:
            if "call" in req:
                t0 = time.perf_counter()
                try:
                    out = {"result": S.call(req["call"], req.get("args") or {}, origin="ui")}
                except S.CommandError as exc:
                    out = {"error": str(exc)}
                out["seconds"] = time.perf_counter() - t0
            elif "mcp" in req:
                out = mcp_call(req["mcp"], req.get("args") or {})
            elif "settle" in req:
                out = {"digest": settle(req["settle"], req.get("timeout", 60))}
            elif "offline" in req:
                # (the socket is marked closed first, the client's state follows a moment later, on the
                # network's worker thread: wait for both)
                end = time.time() + req["offline"]
                while time.time() < end and (c := _client()) is not None and (c.online or c.state == "online"):
                    time.sleep(0.05)
                out = {"state": _client().state if _client() else None}
            elif "kept" in req:  # (the open cloud part is on disk whole: its snapshot holds every change)
                c = _client()
                with c.mu if c is not None else contextlib.nullcontext():
                    out = {"kept": c is not None and c.store is not None and c._unsaved_at is None
                           and (c.store.dir / "snapshot.bin").exists()}
            elif "dump" in req:
                out = dump()
            elif "builds" in req:
                with S.APP.lock:
                    out = {"builds": dict(BUILDS)}
                    BUILDS.clear()
            else:
                out = {"digest": digest()}
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            out = {"crash": f"{type(exc).__name__}: {exc}"}
        faulthandler.cancel_dump_traceback_later()
        OUT.write(json.dumps(out, default=str) + "\n")
        OUT.flush()


if __name__ == "__main__":
    main()
