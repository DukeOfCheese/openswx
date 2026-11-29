"""Live collaboration: cloud documents that several people edit at once through an openswx-collab server.

Optional: it needs the `collab` extra (`pip install openswx[collab]`: the sync engine package
`openswx-collab-core` and `websockets`). Without it, or while no document is shared, openswx works exactly
as it does alone: nothing here but ids.py is imported until a collab_* command runs.

    auth.py              server address, sign-in (password, or Google / GitHub in the browser), the saved token
    client.py            one connection per cloud document: sends local changes, applies everyone else's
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
        import websockets.sync.client  # noqa: F401
    except ImportError:
        return False
    return True
