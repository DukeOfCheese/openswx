"""Physical properties and the saved display list of a SOLIDWORKS model (docs/re §3.2)."""
from __future__ import annotations

import math
import re
import struct
from xml.etree import ElementTree as ET

import numpy as np

from openswx.core.materials import lookup
from openswx.exchange.sldprt import _active_config

_FIELDS = {"EX": "elastic_modulus", "NUXY": "poisson", "DENS": "density", "KX": "thermal_conductivity",
           "C": "specific_heat", "SIGXT": "tensile_strength", "SIGYLD": "yield_strength"}
_VISUAL = b"\xff\xff\x01\x00\x14\x00moVisualProperties_c"
_STRING = b"\xff\xfe\xff"
_LINK = struct.pack("<II", 1, 0xffffffff)
_STRIPS = struct.pack("<III", 4, 8, 2)
_VERTICES = struct.pack("<III", 12, 100, 2)


def _materials(raw):
    try:
        tree = ET.fromstring(raw)
    except (ET.ParseError, ValueError, LookupError):
        return {}
    result = {}
    for group in tree.iterfind(".//{*}classification"):
        for record in group.findall("{*}material"):
            name = record.get("name", "").split("|")[-1].strip()
            if not name:
                continue
            data = {"name": name, "category": group.get("name", "")}
            swatch = record.find("{*}swatchcolor")
            if swatch is not None and re.fullmatch("[0-9a-fA-F]{6}", swatch.get("RGB", "")):
                data["color"] = "#" + swatch.get("RGB").lower()
            for entry in record.findall("{*}physicalproperties/*"):
                key = entry.tag.split("}")[-1]
                if key not in _FIELDS:
                    continue
                try:
                    value = float(entry.get("value", ""))
                except ValueError:
                    continue
                if math.isfinite(value):
                    data[_FIELDS[key]] = value / 1e6 if key in ("EX", "SIGXT", "SIGYLD") else value
            if data.get("density", 0) > 0:
                result[name.casefold()] = data
    return result


def _material(records, lw, grade, custom):
    density = None
    if lw.startswith(b"\xff\xff\x01\x00\x0a\x00gcXhatch_c", 92):
        value = struct.unpack_from("<d", lw, 84)[0]
        if 0 < value < 1e6:
            density = value
    # The tree includes other configurations. Match the selected density first.
    if density:
        records = {k: v for k, v in records.items() if math.isclose(v["density"], density, rel_tol=1e-6)}
    selected = records.get(grade.casefold()) or records.get(custom.casefold())
    if not selected and density and len(records) == 1:
        selected = next(iter(records.values()))
    if selected:
        return {**(lookup(selected["name"]) or {}), **selected}
    library = (lookup(grade) if grade else None) or (lookup(custom) if custom else None)
    if library:
        return {**library, "density": density or library["density"]}
    if density and density != 1000:
        return {"name": grade or None, "density": density}
    return None


def _string(data, start):
    if not data.startswith(_STRING, start) or start + 4 > len(data):
        return None, start
    size = data[start + 3]
    pos = start + 4
    if size == 255:
        if pos + 2 > len(data):
            return None, start
        size = struct.unpack_from("<H", data, pos)[0]
        pos += 2
    end = pos + 2 * size
    if end > len(data):
        return None, start
    return data[pos:end].decode("utf-16le", "replace"), end


def _visual(data, pos):
    if pos + 12 > len(data) or data[pos + 3] or data[pos + 11]:
        return None, ""
    shader, end = _string(data, pos + 12)
    if shader is None:
        return None, ""
    material, _ = _string(data, end)
    if material is None:
        return None, ""
    fields = material.split("|")
    return "#" + data[pos:pos + 3].hex(), fields[1] if len(fields) > 1 else ""


def _tessellations(data):
    for match in re.finditer(re.escape(_STRIPS), data):
        start = match.start() - 8
        if start < 2 or start + 24 > len(data):
            continue
        triangles, strips = struct.unpack_from("<II", data, start)
        header = start + 24 + 4 * strips
        if not 0 < strips <= triangles or data[start + 4:start + 8] != data[start + 20:start + 24]:
            continue
        if header + 16 > len(data) or not data.startswith(_VERTICES, header):
            continue
        count = struct.unpack_from("<I", data, header + 12)[0]
        if count == triangles + 2 * strips and header + 16 + 12 * count <= len(data):
            yield start, header + 16, count


def _face_styles(data):
    """Resolve the face object links before matching geometry. Body and face order can differ from XT."""
    faces = list(_tessellations(data))
    if not faces:
        return
    # First declaration consumes the class ID. Subsequent face headers repeat that class word.
    first = faces[0][0]
    declared = data.endswith(b"uoTempFaceTessData_c", 0, first)
    number = 0
    if declared and len(faces) > 1:
        number = (struct.unpack_from("<H", data, faces[1][0] - 2)[0] & 0x7fff) + 1
    objects = {}
    for index, (start, offset, count) in enumerate(faces):
        end = faces[index + 1][0] if index + 1 < len(faces) else len(data)
        if index and data[start - 5] & 0x80:
            # Each new body can introduce extra property objects. Re-anchor its local table.
            declared = False
            objects.clear()
            number = 0
        pos = data.find(_LINK, offset + count * 12, end)
        number += 1
        if pos < 0 or pos + 10 > end:
            continue
        link = struct.unpack_from("<H", data, pos + 8)[0]
        if not link:
            continue
        if link & 0x8000:
            style = _visual(data, pos + 10)
            objects[number] = style
            number += 1
        else:
            # An assembly block starts part way through the object table. The first repeated
            # link identifies the absolute ID when the block has introduced just one style.
            if not declared and len(objects) == 1 and link not in objects:
                old, style = objects.popitem()
                number += link - old
                objects[link] = style
                declared = True
            style = objects.get(link)
        if style and style[0]:
            points = np.frombuffer(data, "<f4", count * 3, offset).reshape(-1, 3).astype(float) * 1000
            if np.isfinite(points).all():
                yield points, style


def _apply_faces(doc, data, base):
    from openswx.core.geom import face_ref
    from scipy.spatial import cKDTree

    styles = [(points, style) for points, style in _face_styles(data) if style[0] != base]
    if not styles or doc.body is None:
        return
    faces = doc.body.faces()
    if not faces:
        return
    # Compare local extrema, allowing for chord error on curved surfaces. Skip ambiguous
    # or missing matches, e.g. surfaces removed by a cut or merged during sewing.
    try:
        boxes = [face.bounding_box() for face in faces]
    except (ValueError, RuntimeError):
        return
    bounds = np.array([[*box.min, *box.max] for box in boxes])
    if not np.isfinite(bounds).all():
        return
    tree = cKDTree(bounds)
    used = set()
    for points, (color, _) in styles:
        low, high = points.min(axis=0), points.max(axis=0)
        distances, indices = tree.query(np.r_[low, high], k=2, p=np.inf)
        index = int(indices[0])
        if index in used or distances[0] > max(0.01, np.linalg.norm(high - low) * 0.02):
            continue
        if distances[1] <= distances[0] + 1e-5:
            continue
        used.add(index)
        try:
            ref = face_ref(faces[index], doc.body)
        except (ValueError, RuntimeError):
            continue
        doc.appearance["faces"].append({"index": index, "ref": ref, "color": color})


def apply_appearance(doc, streams, config=None):
    """Transfer the physical material independently of the displayed finish."""
    active = _active_config(streams)
    data = streams.get("Contents/DisplayLists", b"")
    pos = data.find(_VISUAL)
    color, grade = _visual(data, pos + len(_VISUAL)) if pos >= 0 else (None, "")
    other_config = config is not None and active is not None and config != active
    if other_config:
        data = b""
        color, grade = None, ""
    config = active if config is None else config
    lw = streams.get(f"Contents/Config-{config}-LWDATA", b"")
    records = _materials(streams.get("swXmlContents/MATERIALTREE", b""))
    material = _material(records, lw, grade, str(doc.properties.get("Material", "")).strip())
    if color and not doc.appearance.get("part"):
        doc.appearance["part"] = color
    if not doc.appearance.get("faces"):
        _apply_faces(doc, data, doc.appearance.get("part"))
    if material and not doc.material.get("name"):
        doc.material = material
