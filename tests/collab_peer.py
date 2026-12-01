"""One openswx for the live collaboration tests: a separate process (each has its own APP), driven over
stdin/stdout (tests/collab_server.py starts it).

Requests are JSON lines:
    {"call": name, "args": {...}}       run a command as the UI would; -> {"result": ...} or {"error": "..."},
                                        with "seconds": how long the command took in this process
    {"settle": seq, "timeout": s}       wait until the active cloud document is up to date with the server (at
                                        least at `seq`, nothing pending, nothing received waiting to be shown);
                                        -> {"digest": ...}
    {"digest": true}                    -> {"digest": ...} now
    {"offline": s}                      wait until the connection is seen to be lost; -> {"state": ...}
    {"dump": true}                      -> {"live": the shown part, "confirmed": the engine's} as the server keeps them
    {"builds": true}                    -> {"builds": {feature name: times built}} since the last such request
                                        (features rebuilt from cache are not counted)
    {"files": op, "args": [...]}        call the Cloud root's provider (openswx/files/cloud.py) as the browser
                                        does: list, stat, mkdir, rename, move or delete; -> {"result": entries}
                                        or {"error": "..."}
Every answer is one JSON line.

The digest compares documents as the server keeps them: without the keys each user keeps for themself (rollback
bar, active configuration, name, ...), with long strings as blob references.
"""

from __future__ import annotations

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


def digest() -> dict:
    from openswx.collab import doc as client
    with S.APP.lock:
        doc = S.APP.active_doc
        c = client.client_for(doc)
        live = client.plain(c.blobs.externalize(doc.to_dict(), full=True)) if c else client.plain(doc.to_dict())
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
        live = client.plain(c.blobs.externalize(S.APP.active_doc.to_dict(), full=True))
        with c.mu:
            confirmed = c.engine.confirmed()
    strip = lambda d: {k: v for k, v in d.items() if k not in client.PROTECTED}  # noqa: E731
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


def files_call(op: str, args: list) -> dict:
    import dataclasses

    from openswx import files

    def plain(e):
        return {k: sorted(v) if isinstance(v, frozenset) else v for k, v in dataclasses.asdict(e).items()}
    cloud = next(r for r in files.roots() if r.id == "cloud")
    if op not in ("list", "stat", "mkdir", "rename", "move", "delete"):
        raise ValueError(f"not a provider operation: {op}")
    try:
        got = getattr(cloud, op)(*args)
    except (ValueError, FileNotFoundError) as exc:  # (DocumentError and OfflineError are ValueErrors)
        return {"error": str(exc)}
    if isinstance(got, list):
        return {"result": [plain(e) for e in got],
                "parent": plain(got.parent) if getattr(got, "parent", None) is not None else None}
    return {"result": plain(got) if got is not None else None}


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
            elif "settle" in req:
                out = {"digest": settle(req["settle"], req.get("timeout", 60))}
            elif "offline" in req:
                # (the socket is marked closed first, the client's state follows a moment later, on the
                # network's worker thread: wait for both)
                end = time.time() + req["offline"]
                while time.time() < end and (c := _client()) is not None and (c.online or c.state == "online"):
                    time.sleep(0.05)
                out = {"state": _client().state if _client() else None}
            elif "files" in req:
                out = files_call(req["files"], req.get("args") or [])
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
