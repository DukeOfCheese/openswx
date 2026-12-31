"""Background jobs: long commands (simulation, flow, CAM, plastics) run on a worker thread, report progress and
can be cancelled, while the application keeps answering.

A solver calls `jobs.progress(fraction, message)` now and then; when the job was cancelled that call raises
`Cancelled`, which ends the command. Called outside a job it does nothing, so solvers need not care how they
were started.

How a job ends after a cancel says what happened. Stopped at a progress report: "cancelled". Finished all the same:
it ends as it did ("done" with its result, or "error"), with `cancel_too_late` true, since what it did is there: a
changed document, a file, or a result that later commands use (cam_gcode writes the last cam_generate). Only the few
calculations of `_LEAVES_NOTHING` are "cancelled" then too, and their result dropped.
"""

from __future__ import annotations

import itertools
import threading
import time

_TL = threading.local()
_jobs: dict[str, dict] = {}
_ids = itertools.count(1)
_lock = threading.Lock()
KEEP = 50  # finished jobs remembered
TOO_LATE = "finished before it could be cancelled; what it did was kept"
# The calculations that can take a while and whose answer is all there is of them: finished after a cancel, nothing is
# left behind. `mutates=False` does not say that (session.COMMANDS): most studies keep their result for the commands
# that plot it, probe it or write it out, and some only-reading commands write files. A command not listed here is taken
# to have done something, which is always safe to say. tests/test_cloud_open_twice.py runs each of these and looks.
_LEAVES_NOTHING = frozenset({
    "harmonic_run", "step_response_run", "plastics_gate_advisor", "print_orientation", "thickness_analysis",
    "undercut_analysis", "clearance_verification", "body_interference", "check_interference"})


class Cancelled(RuntimeError):
    pass


def progress(fraction: float | None = None, message: str | None = None) -> None:
    """Report how far the running job is (0..1) and what it is doing; raises Cancelled if it was cancelled."""
    job = getattr(_TL, "job", None)
    if job is None:
        return
    if job["cancel"].is_set():
        raise Cancelled("cancelled")
    if fraction is not None:
        job["progress"] = max(0.0, min(1.0, float(fraction)))
    if message is not None:
        job["message"] = message


def running() -> bool:
    """Whether this thread runs a job's command."""
    return getattr(_TL, "job", None) is not None


def cancelled() -> bool:
    """Whether the running job was cancelled, for a command that then ends a wait its own way. Outside a job: no."""
    job = getattr(_TL, "job", None)
    return job is not None and job["cancel"].is_set()


def handled_cancel() -> None:
    """The running job has answered its cancel by finishing another way (a SOLIDWORKS part whose history rebuild
    was cancelled opens its stored body instead): it ends as done, with its result. Outside a job: nothing."""
    job = getattr(_TL, "job", None)
    if job is not None:
        job["cancel"].clear()


def start(name: str, fn, label: str | None = None) -> str:
    """Run fn() on a worker thread as job `name`; returns the job id."""
    with _lock:
        jid = f"job{next(_ids)}"
        job = {"id": jid, "name": name, "label": label or name, "state": "running", "started": time.time(),
               "finished": None, "progress": None, "message": None, "result": None, "error": None,
               "cancel_too_late": False, "cancel": threading.Event()}
        _jobs[jid] = job
        done = [k for k, j in _jobs.items() if j["state"] != "running"]
        for k in done[:-KEEP]:
            del _jobs[k]

    def end(state: str, result=None, error: str | None = None):
        # with _lock, which cancel() takes too: a cancel comes before the end (and the job is cancelled, or says it was
        # too late) or after it (and is refused). The state goes last: whoever sees the job ended sees its result or
        # error as well.
        with _lock:
            if job["cancel"].is_set() and state != "cancelled":
                if name in _LEAVES_NOTHING:
                    state, result, error = "cancelled", None, None  # (its result is not wanted)
                else:
                    job["cancel_too_late"] = True
                    if state == "done":
                        job["message"] = TOO_LATE
            job.update(result=result, error=error, finished=time.time())
            if state == "done":
                job["progress"] = 1.0
            job["state"] = state

    def work():
        _TL.job = job
        try:
            end("done", fn())
        except Cancelled:
            end("cancelled")
        except Exception as exc:  # noqa: BLE001 - reported through the job
            if isinstance(exc.__cause__, Cancelled):
                end("cancelled")
            else:
                end("error", error=str(exc))  # (the text is made before the lock is taken)
        finally:
            _TL.job = None

    t = threading.Thread(target=work, name=f"openswx-{jid}", daemon=True)
    job["thread"] = t
    t.start()
    return jid


def public(job: dict, with_result: bool = True) -> dict:
    out = {k: job[k] for k in ("id", "name", "label", "state", "progress", "message", "error")}
    if job["cancel_too_late"]:
        out["cancel_too_late"] = True
    out["seconds"] = round((job["finished"] or time.time()) - job["started"], 2)
    if with_result and job["state"] == "done":
        out["result"] = job["result"]
    return out


def get(jid: str) -> dict | None:
    return _jobs.get(jid)


def all_jobs() -> list[dict]:
    return list(_jobs.values())


def cancel(jid: str) -> bool:
    job = _jobs.get(jid)
    if job is None:
        return False
    with _lock:  # (held for a moment only, and nothing else is taken inside: see `end` in start)
        if job["state"] != "running":
            return False
        job["cancel"].set()
        return True


def wait(jid: str, timeout: float | None = None) -> dict:
    job = _jobs[jid]
    job["thread"].join(timeout)
    return job
