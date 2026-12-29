"""Reader for the SOLIDWORKS 2015+ document container (.sldprt/.sldasm/.slddrw).

Implements the format described in docs/re/README.md: ZIP-like local records (method 8, raw deflate)
with a non-standard signature and nibble-swapped stream names; geometry is Parasolid binary transmit
data inside zlib streams. Every stream is verified against its CRC-32 and size.
"""

from __future__ import annotations

import glob
import html
import os
import re
import struct
import zlib
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree as ET

from openswx.exchange import limits
from openswx.system import jobs, shareask, shares

RECORD = b"\x14\x00\x06\x00\x08\x00"  # version 20, flags 6, method 8


def _swap(b: bytes) -> bytes:
    return bytes(((x & 0x0F) << 4) | (x >> 4) for x in b)


def read_streams(path: str, budget: limits.Budget | None = None) -> dict[str, bytes]:
    """The document's streams by name. A record that states more than limits.MAX_STREAM bytes is skipped; ValueError
    when all of them come to more than limits.MAX_TOTAL (or than what is left of `budget`)."""
    data = Path(path).read_bytes()
    out: dict[str, bytes] = {}
    budget = budget or limits.Budget()
    i = data.find(RECORD)
    while i != -1:
        if i + 30 <= len(data):
            _dos, crc, csize, usize, nlen = struct.unpack_from("<5I", data, i + 6)
            start = i + 26
            if 0 < nlen < 1024 and start + nlen + csize <= len(data) and usize <= limits.MAX_STREAM:
                name = _swap(data[start:start + nlen])
                if all(32 <= c < 127 for c in name):
                    raw, _size, _end = limits.inflate(data, budget, start + nlen, start + nlen + csize, wbits=-15,
                                                      limit=usize + 1)
                    if raw is not None and len(raw) == usize and zlib.crc32(raw) == crc:
                        out[name.decode()] = raw
                        i = data.find(RECORD, start + nlen + csize)
                        continue
        i = data.find(RECORD, i + 1)
    if not out:
        raise ValueError("not a SOLIDWORKS 2015+ container (no valid records found)")
    return out


def _chunks(raw: bytes, budget: limits.Budget | None = None):
    """Consecutive zlib chunks of a geometry stream as (offset, inflated bytes). Each chunk is preceded by an
    8-byte header (uncompressed size, compressed size); a large transmit file is split over several chunks
    (the first 1 MiB, the rest in 4 KiB pieces). ValueError when they come to more than limits.MAX_TOTAL, or more than
    limits.MAX_FAILED places look like a chunk and are none, both counted on in `budget` when the file has more such
    streams."""
    budget = budget or limits.Budget()
    start = re.compile(rb"\x78[\x01\x5e\x9c\xda]")
    k = 0
    while m := start.search(raw, k):
        out, _size, end = limits.inflate(raw, budget, m.start())
        if end is None:
            budget.fail()
            k = m.start() + 1
            continue
        yield m.start(), out
        k = end


def parasolid_blocks(streams: dict[str, bytes], budget: limits.Budget | None = None) -> list[dict]:
    """Find zlib-compressed Parasolid transmit data inside the geometry streams: a blob starts at a chunk that
    inflates to a 'PS' transmit header and continues through the following chunks up to the next header."""
    blocks = []
    budget = budget or limits.Budget()  # (one for the file, not one for each stream)
    for name, raw in streams.items():
        if "Partition" not in name and "Bodies" not in name and "Body" not in name:
            continue
        cur = None
        for off, out in _chunks(raw, budget):
            if out.startswith(b"PS") and b"TRANSMIT FILE" in out[:128]:
                cur = {"stream": name, "offset": off, "parts": [out]}
                blocks.append(cur)
            elif cur is not None:
                cur["parts"].append(out)
        for blk in blocks:
            if "parts" not in blk:
                continue
            xt = b"".join(blk.pop("parts"))
            kind = re.search(rb"TRANSMIT FILE(?: \((\w+)\))?", xt[:128])
            schema = re.search(rb"SCH_[0-9_]+", xt[:256])
            version = re.search(rb"modeller version (\d+)", xt[:128])
            blk.update({"size": len(xt), "kind": (kind.group(1) or b"bodies").decode() if kind else "unknown",
                        "schema": schema.group(0).decode() if schema else None,
                        "modeller_version": version.group(1).decode() if version else None, "data": xt})
    return blocks


def _xml_props(raw: bytes) -> dict:
    try:
        root = ET.fromstring(limits.check_xml(raw).lstrip(b"\x86").decode("utf-8", "replace"))
    except ET.ParseError:
        return {}
    out = {}
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if el.text and el.text.strip() and len(el) == 0:
            name = el.attrib.get("name") or tag
            out[name] = el.text.strip()
        if tag == "property" and "name" in el.attrib:
            vals = [c.text for c in el.iter() if c is not el and c.text]
            if vals:
                out[el.attrib["name"]] = vals[0]
    return out


def file_properties(streams: dict[str, bytes]) -> dict:
    """The file's summary and custom properties, by name."""
    out = {}
    for key in ("docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"):
        if key in streams:
            out.update(_xml_props(streams[key]))
    return out


def read_info(path: str, streams: dict[str, bytes] | None = None) -> dict:
    """What the file `path` says of itself. streams: its streams, when they were read already."""
    streams = read_streams(path) if streams is None else streams
    info = {"file": str(Path(path).resolve()), "streams": {k: len(v) for k, v in sorted(streams.items())}}
    feat_xml = streams.get("swXmlContents/Features")
    if feat_xml:
        try:
            root = ET.fromstring(limits.check_xml(feat_xml).lstrip(b"\x86").decode("utf-8", "replace"))
            ns = {"sw": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
            pre = "sw:" if ns else ""
            f = root.find(f".//{pre}swFile", ns)
            info["document_type"] = f.attrib.get("swDocType") if f is not None else None
            info["sw_version"] = root.attrib.get("swVersion")
            info["configurations"] = [c.attrib.get("swName") for c in root.iterfind(f".//{pre}swConfiguration", ns)]
        except ET.ParseError:
            pass
    if any(key in streams for key in ("docProps/core.xml", "docProps/app.xml", "docProps/custom.xml")):
        info["properties"] = file_properties(streams)
    info["has_preview_png"] = "PreviewPNG" in streams
    info["parasolid"] = [{k: v for k, v in b.items() if k != "data"} for b in parasolid_blocks(streams)]
    info["geometry_note"] = ("B-rep geometry is stored as Parasolid binary transmit data (see 'parasolid'), "
                             "read natively by read_sldprt(); `sldinfo --extract` writes it as .x_b files. "
                             "The feature history is decoded and rebuilt where possible when the file is opened "
                             "(open_part; tested on files saved by SOLIDWORKS 2025 only).")
    return info


def configurations(path: str, streams: dict | None = None) -> list[dict]:
    """The configurations of a SOLIDWORKS part that have geometry stored: [{"id", "name", "active"}], in file
    order. (A configuration that was never activated since the last rebuild has no partition of its own and is
    left out: SOLIDWORKS would rebuild it on demand, which needs the feature history.)"""
    if streams is None:
        streams = read_streams(path)
    have = _stored(streams)
    return [c for c in _listed_configurations(streams) if c["id"] in have]


def _listed_configurations(streams: dict) -> list[dict]:
    """Every configuration the part's own list names (swXmlContents/Features): [{"id", "name", "active"}]."""
    out = []
    text = streams.get("swXmlContents/Features", b"").lstrip(b"\x86").decode("utf-8", "replace")
    for m in re.finditer(r"<swConfiguration [^>]*>", text):
        tag = m.group(0)
        idm, nm = re.search(r'swID="(\d+)"', tag), re.search(r'swName="([^"]*)"', tag)
        if idm:
            out.append({"id": int(idm.group(1)), "name": html.unescape(nm.group(1)) if nm else f"Config {idm.group(1)}",
                        "active": 'swMostRecentConfiguration="YES"' in tag})
    return out


def _stored(streams: dict) -> set[int]:
    """Ids of the configurations that have a partition of their own."""
    return {int(m.group(1)) for n in streams if (m := re.fullmatch(r"Contents/Config-(\d+)-Partition", n))}


def component_configuration(streams: dict, wanted: list[tuple[str | None, int | None]]) -> tuple[int | None, bool]:
    """(the id of the stored configuration of a part to show in an assembly, whether it is another one than asked for).
    `wanted`: (name, id) of the configuration the component asks for, then of the model the assembly links it to. An id in
    an assembly can be out of date, so a name the part lists decides, and its id only where the part does not list the
    name. A negative or missing id says nothing. (None, False): the assembly does not say, so the part's active one.
    EmptyPartition when the part has no stored body for any of them."""
    have, named = _stored(streams), {}
    if not have:  # (not a part that openswx reads: the reader says so)
        return None, False
    for c in _listed_configurations(streams):
        named.setdefault(c["name"], c["id"])
        named.setdefault(c["name"].casefold(), c["id"])
    said = False
    for i, (name, cid) in enumerate(wanted):
        found = named.get(name, named.get(name.casefold())) if name else None
        if found is None:
            found = cid if cid is not None and cid >= 0 else None
        if found is None:
            said = said or bool(name)
            continue
        if found in have:
            return found, said and i > 0
        said = True
    if said:
        raise EmptyPartition(f"no stored geometry for configuration {next((n for n, _ in wanted if n), None) or wanted[0][1]}")
    return None, False


MAX_SIZE_NAME = 1000  # characters of a configuration's name that tells the sizes of a part apart


def size_name(streams: dict, wanted: list[tuple[str | None, int | None]]) -> str | None:
    """The name of the configuration a component uses, as the part lists it, to tell the sizes of one part apart. `wanted`: as
    for `component_configuration`. None when the part lists only one, or none of those."""
    listed = _listed_configurations(streams)
    for name, cid in wanted if len(listed) > 1 else ():
        same = [c for c in listed if name and c["name"] == name] or [c for c in listed if name and c["name"].casefold() == name.casefold()] \
            or [c for c in listed if c["id"] == cid]
        if same:
            return same[0]["name"] if same[0]["name"].strip() and len(same[0]["name"]) <= MAX_SIZE_NAME else None
    return None


def shown_size(path: str) -> str | None:
    """`size_name` of the configuration that `read_sldprt` shows of the part when none is asked for."""
    streams = read_streams(path)
    return size_name(streams, [(None, _partition(streams, None)[0])]) if _stored(streams) else None


def _active_config(streams: dict) -> int | None:
    """Id of the active configuration (swMostRecentConfiguration in swXmlContents/Features): the one
    SOLIDWORKS opens. Its geometry is Contents/Config-<id>-Partition."""
    raw = streams.get("swXmlContents/Features")
    if not raw:
        return None
    text = raw.lstrip(b"\x86").decode("utf-8", "replace")
    for m in re.finditer(r"<swConfiguration [^>]*>", text):
        tag = m.group(0)
        if 'swMostRecentConfiguration="YES"' in tag:
            idm = re.search(r'swID="(\d+)"', tag)
            return int(idm.group(1)) if idm else None
    return None


def active_configuration(path: str) -> int | None:
    """Id of the configuration a part opens in, when it has a body stored for it."""
    streams = read_streams(path)
    active = _active_config(streams)
    return active if active in _stored(streams) else None


def read_sldprt(path: str, config: int | None = None):
    """B-rep geometry of a .sldprt without SOLIDWORKS: (build123d shape in mm, notes). Results are kept in the
    disk cache (openswx/system/cache.py), so a part read before opens at once."""
    from openswx.system import cache
    k = cache.key(path, "sldprt-body", config)
    hit = cache.get_shape("body", k)
    if hit is not None:
        return hit[0], hit[1].get("notes", [])
    shape, notes = _read_sldprt(path, config)
    cache.put_shape("body", k, shape, {"notes": notes})
    return shape, notes


class EmptyPartition(ValueError):
    """The part has no body stored for the configuration: it has only sketches and planes, or was not saved in it."""


def _partition(streams: dict, config: int | None) -> tuple[int, str]:
    """(configuration id, name of its partition stream). Without `config` the active configuration (the one SOLIDWORKS
    opens), else the lowest id. The body of another configuration never stands in for one that is asked for."""
    have = _stored(streams)
    if not have:
        raise ValueError("the document holds no Parasolid partition (is it a part file?)")
    if config is None:
        config = _active_config(streams)
        config = config if config in have else min(have)
    elif config not in have:
        raise EmptyPartition(f"no stored geometry for configuration {config}")
    return config, f"Contents/Config-{config}-Partition"


def _read_sldprt(path: str, config: int | None = None):
    """B-rep geometry of a .sldprt without SOLIDWORKS: (build123d shape in mm, notes).

    Reads the Parasolid partition of `Contents/Config-<n>-Partition` (see `_partition` for n) with the clean-room XT
    reader in parasolid.py. Solid bodies are returned when there are any, otherwise sheet bodies; several bodies come
    back as a Compound. EmptyPartition when the file stores no body for the configuration."""
    from build123d import Compound, Shape

    from openswx.exchange.parasolid import XTError
    streams = read_streams(path)
    n_cfg, name = _partition(streams, config)
    notes, stored = [], 0
    # the partition normally holds the bodies; some parts (e.g. plastics studies) keep an empty partition and
    # store them as plain body transmit files in Config-<n>-FeatureBodies/LocalBodies
    local = f"Config-{n_cfg}-FeatureBodies/LocalBodies"
    sources = [(name, "partition")] + ([(local, "bodies")] if local in streams else [])
    for stream, kind in sources:
        found = []
        for blk in parasolid_blocks({stream: streams[stream]}):
            if blk["kind"] != kind:
                continue  # rollback deltas
            try:
                model, b, built = _build(path, stream, blk)
            except XTError as exc:
                notes.append(f"{stream}: {exc}")
                continue
            bodies = [(model.nodes[i][1]["body_type"], s) for i, s in zip(b.body_ids(), built)]
            stored += len(bodies)
            chosen = [Shape.cast(s) for t, s in bodies if t == 1] or [Shape.cast(s) for t, s in bodies if t in (3, 6)]
            found += [s for s in chosen if s.faces()]
            notes += b.warnings
            if found and kind == "partition":
                break
        if found:
            return (found[0] if len(found) == 1 else Compound(found)), notes
    if not stored and not notes:
        raise EmptyPartition(f"no bodies found in {name}")
    raise ValueError(f"no bodies found in {name}" + (f" ({'; '.join(notes)})" if notes else ""))


_BUILD_CACHE: dict = {}


def _build(path: str, stream: str, blk: dict):
    """Parsed transmit model, its builder and its rebuilt bodies, cached per file version and blob (opening
    an assembly reads each part's geometry and then its face ids from the same rebuild)."""
    from pathlib import Path as _P
    from openswx.exchange.parasolid import _Builder, read_xt_bytes
    p = _P(path)
    key = (str(p.resolve()), p.stat().st_mtime_ns, stream, blk["offset"])
    hit = _BUILD_CACHE.get(key)
    if hit is None:
        model = read_xt_bytes(blk["data"])
        b = _Builder(model)
        hit = (model, b, b.bodies())
        if len(_BUILD_CACHE) > 32:
            _BUILD_CACHE.clear()
        _BUILD_CACHE[key] = hit
    return hit


def part_face_ids(path: str, config: int | None = None, body=None) -> list[dict]:
    """SOLIDWORKS face ids of a part (FACE_ID_2001 attributes in its Parasolid partition), what assembly
    mate references resolve against. The geometry of an entry (centre, normal, surface type in part
    coordinates, mm) is worked out on demand by face_geometry(), since mates name only a few faces. body: the part's
    body as it was read already (a component's): it is not built a second time, and the bodies stored beside an empty
    partition count too, as they do in `read_sldprt`. With it, `path` can also be the transmit file of a cut body
    (`assembly_cuts`)."""
    from openswx.exchange.parasolid import face_attributes
    if body is not None and path.lower().endswith(".x_b"):
        return _face_entries([Path(path).read_bytes()], body)
    streams = read_streams(path)
    try:
        n_cfg, name = _partition(streams, config)
    except EmptyPartition:
        raise
    except ValueError:
        return []
    blk = next((b for b in parasolid_blocks({name: streams[name]}) if b["kind"] == "partition"), None)
    if body is not None:
        out = _face_entries([blk["data"]], body) if blk is not None else []
        local = f"Config-{n_cfg}-FeatureBodies/LocalBodies"
        if not out and local in streams:
            out = _face_entries([b["data"] for b in parasolid_blocks({local: streams[local]}) if b["kind"] == "bodies"], body)
        return out
    if blk is None:
        return []
    model, b, built = _build(path, name, blk)
    ctx = {"model": model, "builder": b, "built": built}
    return [{"ids": ids, "_ctx": ctx, "_idx": idx} for idx, ids in face_attributes(model).items()]


def _face_entries(transmits: list[bytes], body) -> list[dict]:
    """The entries of `part_face_ids` for the transmit files `transmits`, whose bodies were read as `body`."""
    from openswx.exchange.parasolid import _Builder, face_attributes, read_xt_bytes
    out = []
    shared = {"built": [body.wrapped]}  # (the body's own faces, looked up once for all of them)
    for data in transmits:
        model = read_xt_bytes(data)
        ctx = {"model": model, "builder": _Builder(model), "in": shared}
        out += [{"ids": ids, "_ctx": ctx, "_idx": idx} for idx, ids in face_attributes(model).items()]
    return out


def face_geometry(entry: dict) -> dict | None:
    """Centre, normal and surface type (part coordinates, mm) of a part_face_ids entry: the XT face is paired
    with the repaired face lying on its surface (a raw face has no pcurves yet); candidates are ranked by how
    well their vertices match first, so only a few face centres (surface integrals) are computed."""
    if "center" in entry:
        return entry
    from build123d import Face, Shape
    from nanocct.GeomAPI import GeomAPI_ProjectPointOnSurf
    ctx, idx = entry["_ctx"], entry["_idx"]
    model, b = ctx["model"], ctx["builder"]
    ctx = ctx.get("in", ctx)
    if "fixed" not in ctx:
        ctx["fixed"] = [f for s in ctx["built"] for f in Shape.cast(s).faces()]
        ctx["fverts"] = [f.vertices() for f in ctx["fixed"]]
        ctx["centres"] = {}
    try:
        geo = b.surface(model.nodes[idx][1]["surface"])
        verts = list(Face(b.face(idx)).vertices())
    except Exception:
        return None
    score = lambda fv: sum(min((abs(v.X - w.X) + abs(v.Y - w.Y) + abs(v.Z - w.Z) for w in fv), default=1e9)  # noqa: E731
                           for v in verts)
    ranked = sorted(range(len(ctx["fixed"])), key=lambda k: score(ctx["fverts"][k]))
    for k in ranked[:6] if verts else ranked:
        f = ctx["fixed"][k]
        if k not in ctx["centres"]:
            ctx["centres"][k] = f.center()
        c = ctx["centres"][k]
        pr = GeomAPI_ProjectPointOnSurf(b._pnt([c.X / 1000, c.Y / 1000, c.Z / 1000]), geo) if geo is not None else None
        if pr is None or not pr.NbPoints() or pr.LowerDistance() > 1e-5:
            continue
        n = f.normal_at(c) if f.geom_type.name == "PLANE" else f.normal_at()
        entry.update({"center": (c.X, c.Y, c.Z), "normal": (n.X, n.Y, n.Z), "type": f.geom_type.name})
        return entry
    return None


def match_face_ref(faces: list[dict], numbers: list[int]) -> dict | None:
    """The face a mate reference 'kind,F,a,b,...' names: its id holds a record for feature F followed (after
    the time stamp and 0) by a, b, ... When several faces carry that record (a shell copies the faces it
    offsets), the one with the shortest id, the original face, wins."""
    if not numbers:
        return None
    F, rest = numbers[0], numbers[1:]
    hits = []
    for f in faces:
        ids = f["ids"]
        for i in range(1, len(ids) - 2):
            if ids[i] == F and ids[i + 2] == 0 and ids[i + 3:i + 3 + len(rest)] == rest:
                hits.append(f)
                break
    return min(hits, key=lambda f: len(f["ids"])) if hits else None


_MATE_TYPES = {"moMateCoincident": "coincident", "moMateConcentric": "concentric", "moMateParallel": "parallel",
               "moMatePerpendicular": "perpendicular", "moMateTangent": "tangent", "moMateDistanceDim_c": "distance",
               "moMatePlanarAngleDim_c": "angle", "moMateLock_c": "lock", "moMateWidth": "width"}


# SOLIDWORKS' default mate names -> mate class (longest prefixes first)
_NAME_CLASS = [("LimitDistance", "moMateLimitDistanceDim_c"), ("Perpendicular", "moMatePerpendicular"),
               ("Coincident", "moMateCoincident"), ("Concentric", "moMateConcentric"), ("Parallel", "moMateParallel"),
               ("Distance", "moMateDistanceDim_c"), ("Tangent", "moMateTangent"), ("Angle", "moMatePlanarAngleDim_c"),
               ("Width", "moMateWidth"), ("Lock", "moMateLock_c")]


MAX_PREVIOUS = 32  # references kept from before the last one of a mated entity (the 12th is the furthest that was needed)
_PLACED = struct.pack("<IIB", 0, 1, 1)  # after a component's path: its position in the assembly follows


_LISTED = re.compile(rb"\xff\xff\x01\x00..([A-Za-z_][A-Za-z0-9_]+)|\xff\xfe\xff|((?:[\x20-\x7e]\x00){3,})", re.S)


def _mate_strings(raw: bytes):
    """What a list of mates is made of, in its order: (where it ends, class name or None, text, tag). Each line of a string is
    one text. The tag is the two bytes before a string: a reference to the class of what holds it, the same for the names
    of all mates and another one for a document's path, name and configuration. None for text without a stated length.
    ValueError for more than limits.MAX_MATE_STRINGS."""
    at = count = 0

    def counted() -> None:
        nonlocal count
        count += 1
        if count > limits.MAX_MATE_STRINGS:
            raise ValueError(f"the list of mates has more than {limits.MAX_MATE_STRINGS} strings, which is over the limit")
        if count % 1000 == 0:
            jobs.progress(None)

    while m := _LISTED.search(raw, at):
        counted()
        at = m.end()
        if m[1]:
            yield at, m[1].decode(), "", None
            continue
        if m[2]:
            yield at, None, m[2].decode("utf-16-le"), None
            continue
        size, start = raw[at] if at < len(raw) else 0, at + 1
        if size == 255:
            size, start = int.from_bytes(raw[start:start + 2], "little"), start + 2
        if start + 2 * size > len(raw):
            continue
        at, tag = start + 2 * size, raw[max(0, m.start() - 2):m.start()]
        for k, line in enumerate(raw[start:at].decode("utf-16-le", "replace").split("\n")):
            if k:
                counted()
            if line:
                yield at, None, line, tag


def _is_mate(cls: str) -> bool:
    return cls.startswith("moMate") and not cls.endswith(("Data_c", "HelpData_c"))


def _holder(raw: bytes, end: int, text: str) -> bytes:
    """The reference to the class of what has the name `text` (one that is new gives the end of its class's name)."""
    at = max(0, end - 2 * len(text) - 8)  # (before the length, the string's mark and the name's own tag)
    return raw[at:at + 2]


def _default_class(name: str) -> str | None:
    """The class of a mate that has the name SOLIDWORKS gave it."""
    return next((c for prefix, c in _NAME_CLASS if name.startswith(prefix) and name[len(prefix):].isdecimal()), None)


def _mated_component(text: str, before: str | None) -> tuple[str | None, str]:
    """(the name of its plane, axis or origin or None, the component as in `assembly_tree`) of a component's path in a list of
    mates: 'part-2@asm', in a subassembly 'sub-1@asm/part-2@sub', and with a plane 'Front Plane@sub-1@asm/part-2@sub'.
    before: the path just before it, which introduces the component whose plane follows."""
    name = None
    if before is not None and text[-len(before) - 1:].casefold() == "@" + before.casefold():
        name, text = text[:-len(before) - 1], before
    elif text.split("/", 1)[0].count("@") > 1:
        name, text = text.split("@", 1)
    return name, "/".join(x.split("@")[0] for x in text.split("/"))


def assembly_mates(path: str, config: int = 0) -> list[dict]:
    """Mates of a .sldasm from Contents/Config-<n>-MatesList: type, name and, per mated entity, the face
    reference (kind and numbers) and component name, as in `assembly_tree`. Values are not decoded: the saved
    positions satisfy the mates, so they are measured from the geometry instead. A reference can also have `derived` (the
    feature that made the face from the one the numbers name), `previous` (references written just before it, which
    may still name the face when it does not: [(numbers, derived)], the nearest first) and `transform` (where the component was:
    three axes, a translation in metres and a scale). The kind is "refgeom" for a plane, axis or origin with a `name`, and
    "unread" where the file names a component and nothing of it that can be read. ValueError for a list over the limits."""
    raw = read_streams(path).get(f"Contents/Config-{config}-MatesList", b"")
    if len(raw) > limits.MAX_MATE_LIST:
        raise ValueError(f"the list of mates holds {len(raw)} bytes, which is over the limit of {limits.MAX_MATE_LIST}")
    found = list(_mate_strings(raw))
    named, seen, folders = None, False, set()  # the tag of the mates' names; what holds the names of the tree's folders
    for end, cls, text, tag in found:
        seen = seen or bool(cls and _is_mate(cls))
        if seen and cls is None and named is None:
            named = tag or b""
        if named and tag == named and text.endswith("___EndTag___"):
            folders.add(_holder(raw, end, text))
    mates, cur, pending, skip, entity, before = [], None, None, 0, "face", None

    def finish() -> None:
        if cur is not None and pending is not None:  # (a face of something without a name: that side is not to be guessed)
            cur["refs"].append({"kind": "unread", "numbers": [], "component": "(unnamed)"})

    def begin(mate: dict) -> dict:
        finish()
        if len(mates) >= limits.MAX_MATES:
            raise ValueError(f"the assembly has more than {limits.MAX_MATES} mates, which is over the limit")
        mates.append(mate)
        return mate

    instances: set[str] = set()  # component names met in paths: they come again on their own
    for end, cls, text, tag in found:
        if cls is not None:
            if _is_mate(cls):
                cur = begin({"class": cls, "type": _MATE_TYPES.get(cls), "name": None, "refs": [], "_at": end})
                pending = before = None
            elif "Ref" in cls and not cls.endswith("Data_c"):  # the kind of the entity the next reference names
                entity = "line" if "Line" in cls else "point" if ("Point" in cls or "SketchEnt" in cls) else "face"
            continue
        if cur is None:
            continue
        reference = text.startswith("mo") and "," in text or "@" in text
        if named and not reference:  # (only a mate's name says where a mate starts; D1 is the name of its dimension)
            if tag != named or re.fullmatch(r"D\d+", text) or _holder(raw, end, text) in folders:
                continue
        elif not named:
            if ":" + chr(92) in text or text.lower().endswith((".sldprt", ".sldasm")):
                skip = 2  # a referenced document, followed by its name and configuration
                continue
            if skip and _default_class(text) is None:
                skip -= 1
                continue
            skip = 0
        if text.startswith("mo") and "," in text:  # face reference; its component follows
            kind, *nums = [x for x in text.split(",") if x.strip()]
            derived = re.fullmatch(r"moDerivedSurfIdRep_c,(\d+),<\w+,([-\d,]+)>,\s*", text)
            previous = [(pending["numbers"], pending["derived"]), *pending["previous"]][:MAX_PREVIOUS] if pending else []
            try:
                pending = {"kind": kind, "numbers": [int(x) for x in (derived[2].split(",") if derived else nums)],
                           "entity": entity, "previous": previous, "derived": int(derived[1]) if derived else None}
            except ValueError:  # (kept: without this side the mate would look like one to the assembly's own plane)
                pending = {"kind": kind, "numbers": [], "entity": entity, "previous": previous, "derived": None}
        elif "@" in text:
            of, component = _mated_component(text, before)
            instances.update(component.split("/"))
            if of is not None:
                finish()
                if before is not None and cur["refs"][-1]["component"] == component:  # (the one that introduced it)
                    cur["refs"].pop()
                cur["refs"].append({"kind": "refgeom", "numbers": [], "name": of, "component": component})
                pending = before = None
            elif pending is not None:
                at = end
                if raw.startswith(_PLACED, at) and len(raw) >= at + len(_PLACED) + 104:
                    placed = struct.unpack_from("<13d", raw, at + len(_PLACED))
                    if placed[12] == 1.0:
                        pending["transform"] = placed
                cur["refs"].append({**pending, "component": component})
                pending, entity, before = None, "face", None
            else:  # it introduces the component of a plane, axis or origin that follows, or of something that is not read
                cur["refs"].append({"kind": "unread", "numbers": [], "component": component})
                before = text
        elif not named and text in instances:
            continue
        elif cur["name"] is None:
            cur["name"] = text
        else:  # a class name is written only once: a later mate starts with just its name, so its class is
            # taken from SOLIDWORKS' default mate name when it has one, else from the previous mate
            cls = _default_class(text) or cur["class"]
            cur = begin({"class": cls, "type": _MATE_TYPES.get(cls), "name": text, "refs": [], "_at": end})
            pending = before = None
    finish()
    # the numbers in each mate's record (its value is among them: metres / radians; which one is not decoded)
    import numpy as np
    for i, mt in enumerate(mates):
        jobs.progress(None)
        a, b = mt.pop("_at"), (mates[i + 1]["_at"] if i + 1 < len(mates) else len(raw))
        vals = set()
        for k in range(8):
            chunk = raw[a + k:b]
            arr = np.frombuffer(chunk[:len(chunk) // 8 * 8], "<f8")
            with np.errstate(invalid="ignore", over="ignore"):
                ok = np.isfinite(arr) & (np.abs(arr) > 1e-7) & (np.abs(arr) < 10.0)
            vals.update(float(v) for v in arr[ok])
        mt["numbers"] = sorted(vals)
    # a mate with four references is two pairs: a hinge has them (its axes and its end faces), and in a list without the tags
    # of `_mate_strings` it can be two mates whose boundary was missed. Split them (the first pair keeps the tagged class,
    # the second takes the class its default name implies)
    out = []
    for m in mates:
        if len(m["refs"]) == 4 and m["type"] not in ("width",):
            name_cls = next((c for prefix, c in _NAME_CLASS if (m["name"] or "").startswith(prefix)), m["class"])
            out.append({**m, "name": None, "refs": m["refs"][:2]})
            out.append({**m, "class": name_cls, "type": _MATE_TYPES.get(name_cls), "refs": m["refs"][2:]})
        else:
            out.append(m)
    mates = out
    return mates


def _transform(text: str, row_major: bool = True):
    """Component transform from swTransform: a row-major 4x4 matrix, 16 numbers in metres. Rows 1-3 are the
    component's X, Y and Z axes in parent coordinates, each followed by 0; row 4 is the translation and 1.
    Returns (R mapping component -> parent coordinates, t in mm). The row layout reproduces the stored assembly
    bounding boxes exactly on the SOLIDWORKS sample assemblies; reading the axes as columns is off by up to
    87 mm. ValueError for a number that is not finite."""
    import numpy as np
    v = [float(x) for x in text.split()]
    if not np.isfinite(v).all():
        raise ValueError("a component's position in the assembly holds a number that is not finite")
    if len(v) < 15:
        return np.eye(3), np.zeros(3)
    m = np.array(v[:12]).reshape(3, 4)[:, :3]  # rows = component axes
    R = m.T if row_major else m
    with np.errstate(over="ignore"):  # (`_placed` refuses what is no longer finite)
        t = np.array(v[12:15]) * 1000.0
    return R, t


def _placed(R0, t0, R, t):
    """A component's rotation and translation in the coordinates of what holds it, itself at R0, t0. ValueError when a
    number of the result is not finite."""
    import numpy as np
    with np.errstate(over="ignore", invalid="ignore"):
        Rw, tw = R0 @ R, R0 @ t + t0
    if not (np.isfinite(Rw).all() and np.isfinite(tw).all()):
        raise ValueError("a component's position in the assembly comes to a number that is not finite")
    return Rw, tw


def _find_component(stored: str, here: Path, within: Path | None = None) -> tuple[str | None, str | None]:
    """(the file on this computer that the path `stored` in the assembly file `here` stands for, None), or (None, why
    the stored path was not looked at, if it was not). The stored path itself, else a file of that name beside the
    assembly or in a folder below it. `within`: only files in that folder (an agent's workspace)."""
    if not stored:
        return None, None
    why, stored = None, shares.ordinary(stored)
    if not shares.may_read(stored, here, known=False):
        why = shares.why_not(stored, known=False)
    elif not shares.inside(stored, within):
        why = shares.OUTSIDE
    elif Path(stored).is_file():
        return str(Path(stored)), None
    name = Path(stored.replace("\\", "/")).name
    if name in ("", "..") or "*" in name or "?" in name:  # (no file's name)
        return None, why
    for cand in [here.parent / name, *here.parent.rglob(glob.escape(name))]:
        if shares.inside(cand, within) and cand.is_file():
            return str(cand), None
    return None, why


class _Opened:
    """What reading the files of one assembly may unpack: each file once as any file, and all that is read again of a file
    limits.MAX_OPENED together."""

    def __init__(self):
        self.again = limits.Budget(limits.MAX_OPENED)
        self.seen: set = set()

    def budget(self, file) -> limits.Budget:
        """The budget to read `file` with. One file can be reached under several names: it is known by what the disk says."""
        there = os.stat(file)
        key = (there.st_dev, there.st_ino) if there.st_ino else os.path.normcase(os.path.realpath(file))
        first = key not in self.seen
        self.seen.add(key)
        return limits.Budget(parent=None if first else self.again)


class _TreeSize:
    """What `assembly_tree` has met so far, the subassemblies in files of their own included."""

    def __init__(self):
        self.count = self.names = 0
        self.files: list[Path] = []  # the assembly files being read, from the top down
        self.found: dict = {}  # (stored path, folder) -> what `_find_component` said
        self.trees: dict = {}  # (assembly file, how deep, configuration) -> (its tree, how many were counted)
        self.parsed: dict[Path, _TreeFile] = {}  # assembly file -> what `read` gave, the first limits.MAX_XML bytes of it
        self.xml = self.kept = 0
        self.opened = _Opened()
        self.notes: dict[str, None] = {}  # what to say of the files, each once

    def read(self, file: Path) -> _TreeFile:
        if file in self.parsed:
            return self.parsed[file]
        jobs.progress(None)  # (raises when the open was cancelled)
        raw = read_streams(str(file), self.opened.budget(file)).get("swXmlContents/COMPINSTANCETREE")
        if not raw:
            raise ValueError("the document has no component tree (is it an assembly?)")
        self.xml += len(limits.check_xml(raw))
        if self.xml > limits.MAX_TREE_XML:
            raise ValueError(f"the assembly's files hold more than {limits.MAX_TREE_XML} bytes of XML, which is over the limit")
        out = _TreeFile(ET.fromstring(raw.lstrip(b"\x86").decode("utf-8", "replace")), file.name)
        if self.kept + len(raw) <= limits.MAX_XML:  # (parsed XML takes many times its size)
            self.kept += len(raw)
            self.parsed[file] = out
        return out

    def said(self) -> list[str]:
        notes = list(self.notes)
        return notes[:5] + ([f"and {len(notes) - 5} more like these"] if len(notes) > 5 else [])

    def add(self, n: int = 1) -> None:
        self.count += n
        if self.count > limits.MAX_COMPONENTS:
            raise ValueError(f"too many components: an assembly may have {limits.MAX_COMPONENTS}")


    def full_name(self, prefix: str, name: str) -> str:
        size = len(prefix) + len(name)
        if size > limits.MAX_COMPONENT_NAME:
            raise ValueError(f"a component's name in the assembly is longer than {limits.MAX_COMPONENT_NAME} characters")
        self.names += size
        if self.names > limits.MAX_ALL_NAMES:
            raise ValueError(f"the names of the assembly's components have more than {limits.MAX_ALL_NAMES} characters together")
        return prefix + name


def _number(text: str | None) -> int | None:
    return int(text) if text else None


class _TreeFile:
    """The component tree of an assembly file, and what each use of the file asks of it, worked out once."""

    def __init__(self, root, name: str):
        self.name = name
        self.models = {el.get("id"): el for el in root.findall(".//{*}swModel")}
        self.files = {el.get("id"): el for el in root.findall(".//{*}swFile")}
        self._parts: dict = {}  # a model's id -> (its references, the ids of the files that its own cuts may go through)
        self.saved = 0  # which of `choices` the file was saved in
        # its configurations: (name, id, top model). The file's own list links each one to its model
        listed = [(c, self.models.get(c.get("swModelRef"))) for c in root.findall(".//{*}swConfigurationList/{*}swConfiguration")]
        listed = [(c, m) for c, m in listed if m is not None]
        self.listed = bool(listed)
        if listed:
            self.choices = [(c.get("swName"), c.get("swID"), m) for c, m in listed]
            self.saved = next((i for i, (c, _) in enumerate(listed) if c.get("swMostRecentConfiguration") == "YES"), 0)
        else:
            self.choices = [(m.get("swConfigurationName"), m.get("swConfigurationId"), m) for m in self._unlisted()]
        self.by_name: dict[str, int] = {}
        for i, (called, _, _) in enumerate(self.choices):
            self.by_name.setdefault((called or "").casefold(), i)

    def _unlisted(self) -> list:
        """Without a list: the models of the file itself, those that no other model holds before those that are held."""
        models, files = self.models.values(), self.files
        held = {r.get("swModelRef") for m in models for r in m.findall("{*}swReference")}

        def is_assembly(m):
            f = files.get(m.get("swFileRef"))
            return f is not None and f.get("swDocType") == "ASSEMBLY"

        def own(m):
            return PureWindowsPath(files[m.get("swFileRef")].get("swPath", "")).name.casefold() == self.name.casefold()

        found = [m for m in models if is_assembly(m)]
        free = [m for k, m in self.models.items() if k not in held and is_assembly(m)]
        return ([m for m in free if own(m)] or [m for m in found if own(m)] or free
                or [m for m in models if m.find("{*}swReference") is not None])

    def parts(self, model) -> tuple[list, set]:
        key = model.get("id")
        if key not in self._parts:
            self._parts[key] = (model.findall("{*}swReference"), set((model.get(_CUT_SCOPE) or "").split()))
        return self._parts[key]

    def top(self, wanted: str | None) -> tuple:
        """(top model, its configuration's name, its id, a note or None) of the configuration `wanted`, else of the one the
        file was saved in."""
        if not self.choices:
            raise ValueError("no top-level assembly model in the component tree")
        at = self.by_name.get(wanted.casefold()) if wanted else None
        note = None
        if self.listed and wanted and at is None:
            note = f"{shareask.shown(self.name)} has no configuration {shareask.shown(wanted)}; it is shown as it was saved"
        called, number, model = self.choices[self.saved if at is None else at]
        if not self.listed and at is None and len(self.choices) > 1:
            note = (f"{shareask.shown(self.name)} does not say which configuration it was saved in; "
                    f"{shareask.shown(called or 'the first one')} is shown")
        return model, called, max(_number(number) or 0, 0), note


def assembly_tree(path: str, within: Path | None = None, _size: _TreeSize | None = None,
                  configuration: str | None = None) -> dict:
    """Structure of a .sldasm from its published XML summary (swXmlContents/COMPINSTANCETREE), in `configuration` (default:
    the one it was saved in): component names, the part/assembly file and configuration each one uses, and its
    transform, flattened through subassemblies to world coordinates (mm). Paths are resolved next to the assembly when
    the stored absolute path does not exist, or is on a network share the assembly is not on (`_find_component`). ValueError
    for more than limits.MAX_COMPONENTS components and for an assembly that contains itself. `within`: the agent
    workspace when an agent opens the file, and then a component's file outside it is not looked at.

    Returns {"assembly", "configuration", "configuration_id", "cuts", "components", "subassemblies", "notes"}. `cuts`, of it and of
    each subassembly: whether it has cuts of its own that go through its components (see `assembly_cuts`). A virtual component is
    stored in the document that holds it: `path` is that document's file, `virtual` the names of the documents to follow
    inside it, one in the other (`embedded_stream`), and `named` the path as stored of the file that `path` was looked for."""
    import numpy as np
    size = _size or _TreeSize()
    here = Path(path).resolve()
    if here in size.files:
        raise ValueError(f"the assembly {here.name} contains itself")
    tree = size.read(here)
    models, files = tree.models, tree.files
    top, config, config_id, note = tree.top(configuration)
    if note:
        size.notes[note] = None
    out, subs = [], []

    def find(stored):
        key = (stored, here.parent)
        if key not in size.found:
            size.found[key] = _find_component(stored, here, within)
        return size.found[key]

    def held(file, cfg):
        """The tree of a subassembly with a file of its own: read once, counted for every use."""
        key = (Path(file).resolve(), len(size.files), cfg)  # (how deep it is decides which files are followed below it)
        if key in size.trees:
            size.add(size.trees[key][1])
        else:
            before = size.count
            size.trees[key] = (assembly_tree(file, within, size, cfg), size.count - before)
        return size.trees[key][0]

    def walk(model, R0, t0, prefix, holders, owner, skip0, hide0, out0):
        references, scope = tree.parts(model)
        for ref in references:
            size.add()
            jobs.progress(None)
            sub = models.get(ref.get("swModelRef"))
            if sub is not None and any(sub is h for h in holders):
                raise ValueError(f"the model {sub.get('swName')} contains itself")
            fil = files.get(sub.get("swFileRef")) if sub is not None else None
            R, t = _transform(ref.get("swTransform", ""))
            Rw, tw = _placed(R0, t0, R, t)
            name = size.full_name(prefix, ref.get("swComponentName", ref.get("swName", "?")) + "-" + ref.get("swReferenceNumber", "1"))
            stored = fil.get("swPath", "") if fil is not None else None
            if ref.get("swIsVirtualComponent") == "YES":  # (never looked for on the disk: its stored path is a temporary one)
                file = {**owner, "virtual": (*owner["virtual"], PureWindowsPath(stored or "").name)}
            else:
                found, why = find(stored) if fil is not None else (None, None)
                file = {"path": found, "named": stored, "not_looked_at": why, "virtual": ()}
            skip, hide = skip0 or ref.get("swSuppressed") == "YES", hide0 or ref.get("swHidden") == "YES"
            no_row = out0 or ref.get("swExcludeFromBOM") == "YES"
            cfg, cid = ref.get("swConfigurationName"), _number(ref.get("swConfigurationId"))
            linked = (sub.get("swConfigurationName"), _number(sub.get("swConfigurationId"))) if sub is not None else (None, None)
            if (not cfg or cfg.casefold() == (linked[0] or "").casefold()) and linked[1] is not None and linked[1] >= 0:
                cfg, cid = cfg or linked[0], linked[1]  # (the id in the reference can be out of date)
            entry = {"name": name, "id": _number(ref.get("swID")), "suppressed": skip, "hidden": hide,
                     "exclude_from_bom": no_row,
                     "configuration": cfg, "configuration_id": cid, "linked_configuration": linked,
                     "stored_path": fil.get("swPath") if fil is not None else None, **file,
                     "type": fil.get("swDocType") if fil is not None else None, "error": None,
                     "in_scope": sub is not None and sub.get("swFileRef") in scope,
                     "rotation": Rw.tolist(), "translation": tw.tolist()}
            if entry["type"] == "ASSEMBLY":
                entry["cuts"] = sub is not None and bool(sub.get(_CUT_SCOPE))
                subs.append(entry)
            if len(file["virtual"]) > limits.MAX_EMBEDDED_DEPTH:
                entry["error"] = f"virtual components are nested more than {limits.MAX_EMBEDDED_DEPTH} deep"
                out.append(entry)
            elif sub is not None and tree.parts(sub)[0]:
                walk(sub, Rw, tw, name + "/", [*holders, sub], file, skip, hide, no_row)  # a subassembly: its own references follow, in world coordinates
            elif entry["type"] == "ASSEMBLY" and entry["path"] and not file["virtual"] and not skip and len(size.files) <= 8:
                inner = held(entry["path"], cfg)  # subassembly in its own file
                entry["configuration_id"], entry["cuts"] = inner["configuration_id"], inner["cuts"]
                for to, items in ((out, inner["components"]), (subs, inner["subassemblies"])):
                    for c in items:
                        Rc, tc = _placed(Rw, tw, np.array(c["rotation"]), np.array(c["translation"]))
                        to.append({**c, "name": size.full_name(name + "/", c["name"]), "rotation": Rc.tolist(),
                                   "translation": tc.tolist(), "hidden": hide or c["hidden"],
                                   "exclude_from_bom": no_row or c["exclude_from_bom"]})
            else:
                out.append(entry)

    size.files.append(here)
    walk(top, np.eye(3), np.zeros(3), "", [top],
         {"path": str(here), "named": str(here), "not_looked_at": None, "virtual": ()}, False, False, False)
    size.files.pop()
    return {"assembly": top.get("swName"), "configuration": config, "configuration_id": config_id,
            "cuts": bool(top.get(_CUT_SCOPE)), "components": out,
            "subassemblies": subs, "notes": size.said()}


_CUT_SCOPE = "swAssemblyFeatureEffectedComponents"  # of a model: the components that its own cuts and holes may go through
_CUT_BODY = re.compile(r"Config-\d+_caBodyPartition_[0-9a-fA-F]+")


def cut_streams(streams: dict) -> dict[str, set[str]]:
    """The streams of the bodies that cuts leave, by the configuration in their names."""
    out: dict[str, set[str]] = {}
    for name in streams:
        if m := re.match(r"Attachments/Config-(\d+)_caBodyPartition_", name):
            out.setdefault(m[1], set()).add(name)
    return out


def assembly_cuts(streams: dict, config: int, instances: set[tuple[int, str]], suppressed: frozenset | set = frozenset(),
                  stored: dict[str, set[str]] | None = None) -> tuple[dict[tuple[int, str], tuple[str, bytes | None]], int]:
    """The bodies that the cuts of an assembly leave of its components, in its configuration `config`: {(id, name with its number)
    of the component: (its stream, what that holds: see `Embedded.cut`)}, and how many stored bodies are of no component.
    `instances`: the assembly's own components; a record that names no single one of them is no component's. The data is
    None when it is not in the file, or when two records of a component name different bodies. `suppressed`: components
    further down that are not shown, so that a body of theirs is not missed. `stored`: the `cut_streams` of the file, when it
    is asked for several configurations."""
    raw = streams.get(f"Contents/Config-{config}-Attachment", b"")
    if len(raw) > limits.MAX_CUT_LIST:
        raise ValueError(f"the list of cut components holds {len(raw)} bytes, which is over the limit of {limits.MAX_CUT_LIST}")
    first = raw.find(b"moReplaceBodyPosition_c")
    found: dict[tuple[int, str], set[str]] = {}
    met: set[tuple[int, str]] = set()  # the components named since the last body
    unused = set((cut_streams(streams) if stored is None else stored).get(str(config), ()))
    at = raw.find(b"\xff\xfe\xff") if first >= 0 else -1
    while at >= 0:
        start, end = at + 4, at + 4 + 2 * raw[at + 3] if at + 3 < len(raw) else len(raw) + 1
        text = raw[start:end].decode("utf-16-le", "replace") if end <= len(raw) else ""
        if _CUT_BODY.fullmatch(text):
            if at > first and len(met) == 1 and text.startswith(f"Config-{config}_"):
                key = next(iter(met))
                unused.discard("Attachments/" + text)
                if key in instances:
                    found.setdefault(key, set()).add("Attachments/" + text)
            met.clear()
        elif at >= 6 and raw[at - 1] == 0x80:  # (before the name: the component's id and a reference to its class)
            key = (struct.unpack_from("<I", raw, at - 6)[0], text)
            if key in instances or key in suppressed:
                met.add(key)
        at = raw.find(b"\xff\xfe\xff", at + 3)
    return {key: (min(names), streams.get(min(names)) if len(names) == 1 else None) for key, names in found.items()}, len(unused)


class Embedded:
    """The documents stored inside others that opening one assembly needs, as files in the folder `scratch` (their names
    there are ours, never the document's). Each is unpacked once, and all of them together count against the limits."""

    def __init__(self, scratch: Path):
        self.scratch, self.files = Path(scratch), {}  # (file, stored name) -> the embedded document's file
        self.failed: dict[tuple, str] = {}  # the same -> why there is none
        self.owners: dict[str, dict] = {}  # file -> {stream name in lower case: the files written of streams so named}
        self.named: dict[str, dict] = {}  # file -> the same by the names the embedded documents give themselves
        self.cuts = 0
        self.unread: dict[str, str] = {}  # file -> why its embedded documents could not be written
        self.count = 0  # documents written
        self.opened = _Opened()
        self.written, self.unpacked = limits.Budget(), limits.Budget(limits.MAX_EMBEDDED, self.opened.again)
        self.held = limits.Budget(limits.MAX_CUT_BODIES)  # the bodies of cuts that are kept until their components are read

    def read(self, file: str) -> dict[str, bytes]:
        """The streams of one of the assembly's files."""
        if Path(file).parent == self.scratch:  # (one we wrote: a small assembly can hold many that unpack to much)
            return read_streams(file, limits.Budget(parent=self.opened.again))
        return read_streams(file, self.opened.budget(file))

    def file(self, path: str, virtual: tuple[str, ...]) -> str:
        """The file of the document that is reached from `path` through the names `virtual`. ValueError when it is not there."""
        for stored in virtual:
            key = (path, stored)
            if len(stored) > limits.MAX_STORED_NAME:
                raise ValueError(f"the name of a virtual component is longer than {limits.MAX_STORED_NAME} characters")
            if key not in self.files and key not in self.failed:
                try:
                    self.files[key] = self._one(path, stored)
                except (OSError, ValueError) as exc:
                    self.failed[key] = str(exc)
            if key in self.failed:  # (it is not looked for again)
                raise ValueError(self.failed[key])
            path = self.files[key]
        return path

    def cut(self, name: str, data: bytes) -> str:
        """A Parasolid file with the body in the stream `name` of `assembly_cuts`; ValueError when it holds none."""
        data = next((b["data"] for b in parasolid_blocks({name: data}, limits.Budget(parent=self.unpacked)) if b["kind"] == "partition"), None)
        if data is None:
            raise ValueError(f"no body in {name}")
        self.written.take(len(data))
        self.cuts += 1
        file = self.scratch / f"cut-{self.cuts}.x_b"
        file.write_bytes(data)
        return str(file)

    def _write(self, path: str) -> dict[str, list[Path]]:
        """Write the documents that are stored in the file `path`."""
        inner: dict[str, list[Path]] = {}
        docs = [x for x in read_streams(path, limits.Budget(parent=self.unpacked)).items() if x[0].startswith("VirtualComp/")]
        self.count += len(docs)
        if self.count > limits.MAX_EMBEDDED_COUNT:
            raise ValueError(f"more than {limits.MAX_EMBEDDED_COUNT} documents are stored inside the assembly, which is over the limit")
        for k, (name, data) in enumerate(docs):
            jobs.progress(None)
            self.written.take(len(data))
            file = self.scratch / f"{len(self.owners)}-{k}{'.sldasm' if name.lower().endswith('-sldasm') else '.sldprt'}"
            file.write_bytes(data)
            inner.setdefault(name.casefold(), []).append(file)
        return inner

    def _one(self, path: str, stored: str) -> str:
        if path in self.unread:
            raise ValueError(self.unread[path])
        if path not in self.owners:
            try:
                self.owners[path] = self._write(path)
            except (OSError, ValueError) as exc:
                self.unread[path] = str(exc)
                raise
        hit = self.owners[path].get(embedded_stream(stored).casefold())
        if not hit:  # (a long name is cut short in the stream's name: the document says its own)
            if path not in self.named:
                names: dict[str, list[Path]] = {}
                for file in [f for files in self.owners[path].values() for f in files]:
                    jobs.progress(None)
                    names.setdefault(self._own_name(file), []).append(file)
                self.named[path] = names
            hit = self.named[path].get(stored.casefold())
        if not hit or len(hit) > 1:
            raise ValueError(f"the virtual component {shareask.shown(stored.split('^', 1)[0])} is not stored in the document")
        return str(hit[0])

    def _own_name(self, file: Path) -> str | None:
        try:
            streams = read_streams(str(file), limits.Budget(parent=self.unpacked))
            raw = streams.get("swXmlContents/Features") or streams.get("swXmlContents/COMPINSTANCETREE")
            root = ET.fromstring(limits.check_xml(raw).lstrip(b"\x86").decode("utf-8", "replace")) if raw else None
        except (ET.ParseError, ValueError):
            return None  # (a document that cannot be read has no name to go by)
        found = root.find(".//{*}swFile") if root is not None else None
        return PureWindowsPath(found.get("swPath", "")).name.casefold() if found is not None else None


def embedded_stream(stored: str) -> str:
    """The stream of a virtual component's document in the document that holds it, from its file name `stored`
    ('Pin^Holder.SLDPRT' is in 'VirtualComp/Pin-sldprt')."""
    stem, _, ext = stored.rpartition(".")
    return f"VirtualComp/{stem.split('^', 1)[0]}-{ext.lower()}"


def extract(path: str, outdir: str) -> list[str]:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    streams = read_streams(path)
    written = []
    for name, raw in streams.items():
        dst = out / "streams" / name.replace("/", "_")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
        written.append(str(dst))
    if "PreviewPNG" in streams:
        (out / "preview.png").write_bytes(streams["PreviewPNG"]); written.append(str(out / "preview.png"))
    for k, b in enumerate(parasolid_blocks(streams)):
        dst = out / f"parasolid_{k}_{b['kind']}.x_b"
        dst.write_bytes(b["data"]); written.append(str(dst))
    return written
