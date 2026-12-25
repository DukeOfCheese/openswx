"""Read foreign geometry, or do anything else the geometry kernel may crash on, in a child process with a time limit.

The readers for SOLIDWORKS and Parasolid files work on data openswx does not control, and the geometry
kernel can hang or crash on what they build (a ShapeFix that never returns, a boolean that segfaults); its
IGES reader crashes on some damaged files (found by the fuzz test in tests/test_print_and_gauges.py). Done
in the application's own process, a hang would freeze it for good while it holds the command lock; in a child
it costs that one file: the child is killed and the user is told which file and why.

`OPENSWX_ISOLATE=off` reads in-process (tests; debugging a reader). The child costs about the start-up time
of the geometry kernel per file (a few seconds), which the disk cache then saves on later opens.
"""

from __future__ import annotations

import os

DEFAULT_TIMEOUT = 180.0
ISOLATED_TYPES = (".sldprt", ".x_t", ".x_b", ".xmt_txt", ".xmt_bin", ".igs", ".iges")


class IsolationError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get("OPENSWX_ISOLATE", "on").strip().lower() not in ("off", "0", "no", "false")


def read_geometry_here(path: str, config: int | None = None):
    """(shape, notes) of a SOLIDWORKS part, Parasolid or IGES file, in this process."""
    from pathlib import Path
    ext = Path(path).suffix.lower()
    if ext in (".igs", ".iges"):  # (OpenCASCADE's IGES reader can crash outright on a damaged file)
        from openswx.session import _read_iges
        return _read_iges(path)
    if ext == ".sldprt":
        from openswx.exchange.sldprt import read_sldprt
        return read_sldprt(path, config)
    from openswx.exchange.parasolid import read_xt_shape
    return read_xt_shape(path)


def available() -> bool:
    """Whether to use a child process here: not when it is switched off, nor inside a child already."""
    import multiprocessing
    return enabled() and multiprocessing.current_process().name == "MainProcess"


def _worker(fn, args, conn) -> None:
    try:
        conn.send(("ok", fn(*args)))
    except BaseException as exc:  # noqa: BLE001 - whatever went wrong is the answer
        try:
            from openswx.exchange.sldprt import EmptyPartition
            conn.send(("empty", str(exc)) if isinstance(exc, EmptyPartition) else ("error", f"{type(exc).__name__}: {exc}"))
        except Exception:  # noqa: BLE001
            pass
    finally:
        conn.close()


def compute(fn, *args, doing: str, timeout: float | None = None):
    """fn(*args) in a child process (fn: a module's top-level function; arguments and result are pickled).
    IsolationError if it runs past `timeout` seconds or the child dies while `doing` that, ValueError if fn raises."""
    import multiprocessing as mp
    import time
    from multiprocessing.connection import wait
    timeout = float(timeout if timeout is not None else os.environ.get("OPENSWX_ISOLATE_TIMEOUT", DEFAULT_TIMEOUT))
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_worker, args=(fn, args, child), daemon=True)
    proc.start()
    result = None
    deadline = time.monotonic() + timeout
    try:
        # (the child end stays open until the child is done: see sw_rebuild.rebuild_isolated)
        while result is None:
            left = deadline - time.monotonic()
            ready = wait([parent, proc.sentinel], max(left, 0)) if left > 0 else []
            if not ready:
                raise IsolationError(f"{doing} took longer than {timeout:g} s and was stopped")
            if parent in ready or parent.poll():
                result = parent.recv()
            elif not proc.is_alive():
                break
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(5)
        child.close()
        parent.close()
    if result is None:
        raise IsolationError(f"the geometry kernel crashed while {doing}")
    status, data = result
    if status == "empty":  # (a part without a body is told from one that cannot be read, here as in this process)
        from openswx.exchange.sldprt import EmptyPartition
        raise EmptyPartition(data)
    if status != "ok":
        raise ValueError(data)
    return data


def _read_encoded(path: str, config, fn=None):
    from openswx.core.features import encode_shape
    shape, notes = (fn or read_geometry_here)(path, config)
    return encode_shape(shape), list(notes or [])


def read_geometry(path: str, config: int | None = None, timeout: float | None = None, _fn=None):
    """(shape, notes) read in a child process; IsolationError if it runs past `timeout` seconds or the child
    dies, an ordinary ValueError if the reader itself refuses the file."""
    from openswx.core.features import decode_shape
    data, notes = compute(_read_encoded, path, config, _fn, doing=f"reading {os.path.basename(path)}", timeout=timeout)
    return decode_shape(data), notes


# stand-ins for a reader that hangs / dies, for the tests (top level: the child imports them by name)
def _test_hang(path, config):
    import time
    time.sleep(120)


def _test_crash(path, config):
    os._exit(3)
