"""The physical material and the display colours saved in a SOLIDWORKS part (docs/re §3.2)."""
from __future__ import annotations

import itertools
import math
import re
import struct
from xml.etree import ElementTree as ET

import numpy as np

from openswx.core.materials import lookup
from openswx.exchange import limits
from openswx.exchange.sldprt import _active_config
from openswx.system import jobs

_FIELDS = {"EX": "elastic_modulus", "NUXY": "poisson", "DENS": "density", "KX": "thermal_conductivity",
           "C": "specific_heat", "SIGXT": "tensile_strength", "SIGYLD": "yield_strength"}
_PASCAL = {"EX", "SIGXT", "SIGYLD"}  # (openswx keeps these in MPa)
_UNSET = (1.0, 1000.0)  # kg/m3: what a part without a material stores
_HATCH = b"\xff\xff\x01\x00\x0a\x00gcXhatch_c"
_VISUAL = b"\xff\xff\x01\x00\x14\x00moVisualProperties_c"
_STRING = b"\xff\xfe\xff"
_LINK = struct.pack("<II", 1, 0xffffffff)
_STRIPS = struct.pack("<III", 4, 8, 2)
_VERTICES = struct.pack("<III", 12, 100, 2)
ON_FACE = 0.01  # mm: how far a saved vertex may be from the flat face it is of
ON_CURVED = 0.005  # and from a curved one, as a part of the face's size (0.0027 in the samples: they are display points)
MAX_SAVED = 100_000  # faces read from the saved display (the first ones)


def _materials(raw: bytes) -> dict[str, dict]:
    """The materials of a part's MATERIALTREE by name in lower case, as openswx has them (MPa, kg/m3)."""
    try:
        tree = ET.fromstring(limits.check_xml(raw).lstrip(b"\x86").decode("utf-8", "replace"))
    except (ET.ParseError, ValueError):
        return {}
    out = {}
    for group in tree.iterfind(".//{*}classification"):
        for record in group.findall("{*}material"):
            name = record.get("name", "").split("|")[-1].strip()
            data = {"name": name, "category": group.get("name", "")}
            swatch = record.find("{*}swatchcolor")
            if swatch is not None and re.fullmatch("[0-9a-fA-F]{6}", swatch.get("RGB", "")):
                data["color"] = "#" + swatch.get("RGB").lower()
            for entry in record.findall("{*}physicalproperties/*"):
                key = entry.tag.split("}")[-1]
                try:
                    value = float(entry.get("value", "")) if key in _FIELDS else math.nan
                except ValueError:
                    continue
                if math.isfinite(value):
                    data[_FIELDS[key]] = value / 1e6 if key in _PASCAL else value
            if name and data.get("density", 0) > 0:
                out[name.casefold()] = data
    return out


def _density(lightweight: bytes) -> float | None:
    """A configuration's density in kg/m3 (its LWDATA stream), None when it is not there or stands for no material."""
    if not lightweight.startswith(_HATCH, 92):
        return None
    value = struct.unpack_from("<d", lightweight, 84)[0]
    return value if 0 < value < 1e6 and not any(math.isclose(value, u, rel_tol=1e-9) for u in _UNSET) else None


def _material(records: dict, density: float | None, names: list[str]) -> dict | None:
    """The material of the configuration with `density`, that the display or a property calls one of `names`."""
    if density:  # (the tree has the other configurations' materials too)
        records = {k: v for k, v in records.items() if math.isclose(v["density"], density, rel_tol=1e-6)}
    named = next((records[n.casefold()] for n in names if n.casefold() in records), None)
    if named is None and density and len(records) == 1:
        named = next(iter(records.values()))
    if named is not None:
        return {**(lookup(named["name"]) or {}), **named}
    library = next((m for n in names if (m := lookup(n))), None)
    if library is not None:
        return {**library, "density": density or library["density"]}
    return {"name": next(iter(names), None), "density": density} if density else None


def _string(data: bytes, at: int) -> tuple[str | None, int]:
    if not data.startswith(_STRING, at) or at + 4 > len(data):
        return None, at
    size, start = data[at + 3], at + 4
    if size == 255:
        if start + 2 > len(data):
            return None, at
        size, start = struct.unpack_from("<H", data, start)[0], start + 2
    end = start + 2 * size
    return (data[start:end].decode("utf-16le", "replace"), end) if end <= len(data) else (None, at)


def _visual(data: bytes, at: int) -> tuple[str | None, str]:
    """(colour, material name) of the display properties at `at`; (None, "") when they are not there."""
    if at + 12 > len(data) or data[at + 3] or data[at + 11]:
        return None, ""
    shader, end = _string(data, at + 12)
    material = _string(data, end)[0] if shader is not None else None
    if material is None:
        return None, ""
    fields = material.split("|")
    return "#" + data[at:at + 3].hex(), fields[1].strip() if len(fields) > 1 else ""


def _tessellations(data: bytes):
    """(start, start of the vertices, number of vertices) of each face's triangle strips."""
    done = 0
    for match in re.finditer(re.escape(_STRIPS), data):
        start = match.start() - 8
        if start < max(done, 5) or start + 24 > len(data):  # (one inside the last is not one: each byte is read once)
            continue
        triangles, strips = struct.unpack_from("<II", data, start)
        header = start + 24 + 4 * strips
        if not 0 < strips <= triangles or data[start + 4:start + 8] != data[start + 20:start + 24]:
            continue
        if header + 16 > len(data) or not data.startswith(_VERTICES, header):
            continue
        count = struct.unpack_from("<I", data, header + 12)[0]
        if count == triangles + 2 * strips and header + 16 + 12 * count <= len(data):
            done = header + 16 + 12 * count
            yield start, header + 16, count


def _face_styles(data: bytes):
    """(vertices in mm, colour) of each face that has a colour of its own. A face links to its display properties by
    their number in the file's list of objects, in which every class name and every object counts for one."""
    faces = list(itertools.islice(_tessellations(data), MAX_SAVED))
    if not faces:
        return
    declared = data.endswith(b"uoTempFaceTessData_c", 0, faces[0][0])
    number = (struct.unpack_from("<H", data, faces[1][0] - 2)[0] & 0x7fff) + 1 if declared and len(faces) > 1 else 0
    objects: dict[int, str | None] = {}
    for k, (start, offset, count) in enumerate(faces):
        end = faces[k + 1][0] if k + 1 < len(faces) else len(data)
        if k and data[start - 5] & 0x80:  # another body: objects of other kinds came between, so counting starts again
            declared, number = False, 0
            objects.clear()
        at = data.find(_LINK, offset + count * 12, end)
        number += 1
        if at < 0 or at + 10 > end:
            continue
        link = struct.unpack_from("<H", data, at + 8)[0]
        if not link:  # the part's own colour
            continue
        if link & 0x8000:
            color = objects[number] = _visual(data, at + 10)[0]
            number += 1
        else:
            if not declared and len(objects) == 1 and link not in objects:
                # only one was met since counting started again, so it is the one meant: its number sets the count
                old, color = objects.popitem()
                number += link - old
                objects[link] = color
                declared = True
            color = objects.get(link)
        if color:
            points = np.frombuffer(data, "<f4", count * 3, offset).reshape(-1, 3).astype(float) * 1000
            if np.isfinite(points).all():
                yield points, color


def _is_on(face, points: np.ndarray) -> bool:
    """Whether the vertices saved for a face are on `face`: all of them for a flat one, else five of them. A wall's other
    side has nearly the same extent, and only this tells the two apart."""
    from build123d import Vector
    if face.geom_type.name.lower() == "plane":
        at, normal = face.center(), face.normal_at()
        off = (points - np.array([at.X, at.Y, at.Z])) @ np.array([normal.X, normal.Y, normal.Z])
        return bool(np.abs(off).max() <= ON_FACE)
    some = points[np.unique(np.linspace(0, len(points) - 1, 5).astype(int))]
    limit = max(ON_FACE, ON_CURVED * float(np.linalg.norm(np.ptp(points, axis=0))))
    return all(face.distance_to(Vector(*p)) <= limit for p in some)


def _apply_faces(doc, data: bytes, base: str | None) -> None:
    """Colour the faces of the body whose own colour is saved. A saved face is found by its extent, where the chords of a
    curved edge may make it a little smaller, and by its vertices being on the face. One that fits no face (a cut took
    it away) or two equally well is left out."""
    from scipy.spatial import cKDTree
    from openswx.core.geom import face_ref
    styles = (style for style in _face_styles(data) if style[1] != base)
    first = next(styles, None) if doc.body is not None else None
    faces = doc.body.faces() if first is not None else []
    if not faces:
        return
    try:
        bounds = np.array([[*box.min, *box.max] for box in (f.bounding_box() for f in faces)])
    except (ValueError, RuntimeError):
        return
    if not np.isfinite(bounds).all():
        return
    tree, used, near = cKDTree(bounds), set(), min(4, len(faces))
    looks = 4 * len(faces) + 1000  # (how often a face is compared with saved vertices: about once for each in the samples)
    for points, color in itertools.chain([first], styles):
        jobs.progress(None)
        low, high = points.min(axis=0), points.max(axis=0)
        off, at = tree.query(np.r_[low, high], k=near, p=np.inf)
        limit = max(0.01, float(np.linalg.norm(high - low)) * 0.02)
        close = [(d, int(i)) for d, i in zip(np.atleast_1d(off), np.atleast_1d(at)) if d <= limit and int(i) not in used]
        looks -= len(close)
        if looks < 0:
            break
        fits = [(d, i) for d, i in close if _is_on(faces[i], points)]
        if not fits or len(fits) > 1 and fits[1][0] <= fits[0][0] + 1e-5:
            continue
        index = fits[0][1]
        try:
            ref = face_ref(faces[index], doc.body)
        except (ValueError, RuntimeError):
            continue
        used.add(index)
        doc.appearance["faces"].append({"index": index, "ref": ref, "color": color})


def apply_appearance(doc, streams: dict[str, bytes], config: int | None = None) -> None:
    """Give the part `doc` the material and the colours saved for the configuration `config` (default: the active one, the
    only one whose colours are in the file). What the document has already stays."""
    active = _active_config(streams)
    config = active if config is None else config
    data = streams.get("Contents/DisplayLists", b"") if active is None or config == active else b""
    at = data.find(_VISUAL)
    color, grade = _visual(data, at + len(_VISUAL)) if at >= 0 else (None, "")
    if not doc.material.get("name"):
        names = [n for n in (grade, str(doc.properties.get("Material", "")).strip()) if n]
        material = _material(_materials(streams.get("swXmlContents/MATERIALTREE", b"")),
                             _density(streams.get(f"Contents/Config-{config}-LWDATA", b"")), names)
        if material:
            doc.material = material
    if color and not doc.appearance.get("part"):
        doc.appearance["part"] = color
    if not doc.appearance.get("faces"):
        _apply_faces(doc, data, doc.appearance.get("part"))
