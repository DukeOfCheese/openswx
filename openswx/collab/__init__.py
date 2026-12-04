"""Live collaboration: cloud documents that several people edit at once through an openswx-collab server.

Optional: it needs the `collab` extra (`pip install openswx[collab]`: the sync engine package
`openswx-collab-core` and `websockets`). Without it, or while no document is shared, openswx works exactly
as it does alone: nothing here but ids.py is imported until a collab_* command runs.

    auth.py              server address, sign-in (password, or Google / GitHub in the browser), the saved token
    doc.py               one client per cloud part: the sync engine, the local store, the command hook, the applier
    asmdoc.py            the client of a cloud assembly: doc.py's client, its pinned parts resolved and filled in
    asmform.py           a cloud assembly as a dict: filled from pinned states, renames, the engine's operations
    states.py            the state cache: other documents at the states cloud assemblies pin
    resolve.py           resolving an assembly's pinned tree into the state cache, off the command lock
    protected.py         the paths each user keeps for themself (never shared)
    net.py               the network thread: every cloud part's WebSocket, reconnecting with back-off
    store.py             each cloud part's saved state and queue of changes on disk
    blobs.py             long strings (imported bodies) as blobs: references, the local cache, uploads and downloads
    patch.py             applies the engine's operations to an open part in place
    copies.py            kept copies of your edits after a rollback ("Sync copies")
    issues.py            the Sync issues list: refused changes (with Apply again), held queues, kept copies, failed moves
    backup.py            local .oswprt snapshots of every cloud document
    ids.py               new ids (<user id>.<client id>.<n>) and the installation id (stdlib only: core uses it)
    commands_collab.py   the collab_* commands
"""

from __future__ import annotations

MISSING = ("live collaboration needs the collab extra: pip install openswx[collab] (packages openswx-collab-core "
           "and websockets)")


def available() -> bool:
    """Are the sync engine (openswx_collab_core) and the WebSocket client installed?"""
    try:
        import openswx_collab_core  # noqa: F401
        import websockets.asyncio.client  # noqa: F401
    except ImportError:
        return False
    return True


def shutdown() -> None:
    """The app is ending: stop every cloud part's sync and the network thread. Imports nothing when no collab_*
    command ran (doc.py was never loaded)."""
    import sys
    doc = sys.modules.get("openswx.collab.doc")
    if doc is not None:
        doc.shutdown()
