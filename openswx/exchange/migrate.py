"""Versions of the native file formats (.oswprt, .oswasm, .oswdrw) and the steps between them.

A file carries `"format"` and `"version"`. Opening one runs every step from its version to the current one;
a file written by a newer openswx is refused (reading it with older rules could silently drop what the newer
version added, and saving would then lose it), except where it is opened view-only (`newer_ok`: open_part, a cloud
part): then it is read as it is, its version kept, and it is never saved over. Keys this version does not know are
kept and written back.

To change a format: bump its number in CURRENT and add a function to STEPS[(format, old_version)] that turns
an old dictionary into the next version's. Add a file of the old version to tests/data/native/ so it keeps
opening (tests/test_migrate.py opens every file there).
"""

from __future__ import annotations

import copy
from typing import Callable

CURRENT = {"openswx-part": 2, "openswx-assembly": 1, "openswx-drawing": 1}


def _part_1_to_2(d: dict) -> dict:
    """Part format 2 keeps a sketch's input apart from the solver's output (openswx/core/sketch.py):

    - points: bare [x, y] -> {"xy": [x, y], "label": ...}, the label from the old `labels` map or the id;
    - entities, relations and dimensions get `label` = their id where they have none;
    - the solved geometry format 1 stored becomes the input (points, a circle's r, an ellipse's b, dimension
      values stay as they are) and is also kept as the first `~solved` (with the status), shown until the
      sketch is solved again."""
    d = copy.deepcopy(d)
    for f in d.get("features") or []:
        sk = f.get("params", {}).get("sketch") if isinstance(f, dict) and f.get("type") == "sketch" else None
        if not isinstance(sk, dict):
            continue
        labels = sk.pop("labels", None) or {}
        points = sk.get("points") or {}
        solved_pts = {}
        for pid, v in points.items():
            if isinstance(v, (list, tuple)):
                points[pid] = {"xy": [float(v[0]), float(v[1])], "label": labels.get(pid, pid)}
            solved_pts[pid] = list(points[pid].get("xy", []))
        for eid, e in (sk.get("entities") or {}).items():
            e.setdefault("label", eid)
        for c in (sk.get("relations") or []) + (sk.get("dimensions") or []):
            if isinstance(c, dict) and "id" in c:
                c.setdefault("label", c["id"])
        if "~solved" not in sk:
            ents = sk.get("entities") or {}
            out = {"points": solved_pts,
                   "r": {eid: e["r"] for eid, e in ents.items() if e.get("type") == "circle" and "r" in e},
                   "values": {c["id"]: c["value"] for c in sk.get("dimensions") or [] if "id" in c and "value" in c},
                   "status": sk.pop("status", None) or {}}
            b = {eid: e["b"] for eid, e in ents.items() if e.get("type") == "ellipse" and "b" in e}
            if b:
                out["b"] = b
            sk["~solved"] = out
    return d


# (format, from_version) -> function(dict) -> dict of version from_version + 1
STEPS: dict[tuple[str, int], Callable[[dict], dict]] = {("openswx-part", 1): _part_1_to_2}


# ---------------------------------------------------------------------------------------------- tests only
# Part format 3 does not exist yet; the cloud format upgrade (collab/doc.py) is tested with this one. Nothing in
# openswx calls use_test_format or uses TEST_STEP: the tests monkeypatch CURRENT and STEPS with them, and
# tests/collab_peer.py calls use_test_format in a process started with OPENSWX_TEST_PART_FORMAT=3.


def _test_part_2_to_3(d: dict) -> dict:
    """Tests only: a 2 -> 3 step that changes nothing but adds `test_migrated` (kept and written back as a key this
    version does not know)."""
    return {**copy.deepcopy(d), "test_migrated": "2 -> 3"}


TEST_STEP = _test_part_2_to_3


def use_test_format() -> None:
    """Tests only: this process reads and writes part format 3, with TEST_STEP from 2. Never called by openswx."""
    CURRENT["openswx-part"] = 3
    STEPS[("openswx-part", 2)] = TEST_STEP


class FormatError(ValueError):
    pass


def newer(d, fmt: str) -> int | None:
    """The version of `d` (as read from a file) when it is a `fmt` file newer than this program reads, else None."""
    if not isinstance(d, dict) or d.get("format") != fmt:
        return None
    v = d.get("version", 1)
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if v > CURRENT[fmt] else None


def migrate(d: dict, fmt: str, newer_ok: bool = False) -> dict:
    """`d` (as read from a file) brought to the current version of `fmt`. Raises FormatError for another
    format, a newer version, or a version there is no step from. newer_ok: a newer version is returned as it is
    (for a document opened view-only, which keeps that version and is never saved over)."""
    if not isinstance(d, dict) or d.get("format") != fmt:
        raise FormatError(f"not an {fmt.replace('-', ' ')} file")
    try:
        v = int(d.get("version", 1))
    except (TypeError, ValueError):
        raise FormatError(f"unreadable file version {d.get('version')!r}") from None
    cur = CURRENT[fmt]
    if v > cur and newer_ok:
        return d
    if v > cur:
        raise FormatError(f"this file was saved by a newer openswx (file version {v}, this program reads up to "
                          f"{cur}); update openswx to open it")
    if v < 1:
        raise FormatError(f"unreadable file version {v}")
    while v < cur:
        step = STEPS.get((fmt, v))
        if step is None:
            raise FormatError(f"no way to read file version {v} of {fmt}")
        d = step(d)
        v += 1
        d["version"] = v
    return d


def extras(d: dict, known: set[str]) -> dict:
    """The keys of a file this version does not use (kept so that saving writes them back)."""
    return {k: v for k, v in d.items() if k not in known}
