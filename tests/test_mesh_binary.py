"""The binary mesh document: /api/mesh.bin carries exactly the mesh of /api/mesh, with typed-array buffers."""
import copy
import hashlib
import json
import os
import math
import struct

import pytest
from fastapi.testclient import TestClient

from openswx import session as S
from openswx.server.mesh_binary import MAGIC, VERSION, decode_mesh, encode_mesh
from openswx.server.web_server import create_app


def _part():
    """A part with fillets, a cut hole, sketches, reference geometry and a coloured face."""
    S.new_part("BinaryMesh")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [80, 50])
    S.extrude(sk, 20)
    S.fillet(6, edges=["Edge0"])
    hole = S.create_sketch("Front")["sketch"]
    S.sketch_circle(hole, [40, 10], 7)
    S.cut_extrude(hole, end_condition="ThroughAll")
    S.reference_axis(planes=["Front", "Top"])
    S.reference_point(coords=[5, 5, 5])
    S.coordinate_system(origin=[0, 0, 0], x_axis=[1, 0, 0], y_axis=[0, 1, 0])
    S.curve_through_points([[0, 0, 25], [20, 10, 25], [40, 0, 25]])
    S.set_appearance("#ff8800", "face", face="Face0")
    return S.get_mesh()


def _same(decoded, original, where="mesh"):
    if isinstance(original, list):
        assert isinstance(decoded, list), where
        assert len(decoded) == len(original), f"{where}: {len(decoded)} != {len(original)}"
        for i, (a, b) in enumerate(zip(decoded, original)):
            _same(a, b, f"{where}[{i}]")
    elif isinstance(original, dict):
        assert isinstance(decoded, dict) and set(decoded) == set(original), where
        for key in original:
            _same(decoded[key], original[key], f"{where}.{key}")
    elif isinstance(original, str) or original is None or isinstance(original, bool):
        assert decoded == original, where
    else:  # a number: positions are float32, indices stay exact
        assert isinstance(decoded, (int, float)), where
        assert math.isclose(decoded, original, rel_tol=1e-6, abs_tol=1e-4), f"{where}: {decoded} != {original}"


def test_binary_document_matches_get_mesh():
    mesh = _part()
    assert mesh["faces"] and mesh["edges"] and len(mesh["sketches"]) >= 2 and mesh["planes"]
    assert any(f.get("color") for f in mesh["faces"]) and any(r["kind"] == "curve" for r in mesh["refs"])

    data = encode_mesh(mesh)
    assert data[:8] == MAGIC and struct.unpack_from("<I", data, 8)[0] == VERSION
    back = decode_mesh(data)
    _same(back, mesh)

    header_length = struct.unpack_from("<I", data, 12)[0]
    header = json.loads(data[16:16 + header_length])
    assert header["buf"] and set(back) == set(mesh)


def test_a_damaged_document_is_rejected():
    with pytest.raises(ValueError):
        decode_mesh(b"this is not a mesh document, just some bytes")
    S.new_part("Empty")
    data = bytearray(encode_mesh(S.get_mesh()))
    data[8:12] = struct.pack("<I", 99)
    with pytest.raises(ValueError, match="version"):
        decode_mesh(bytes(data))


def test_mesh_bin_route_serves_the_same_mesh():
    with TestClient(create_app(mount_mcp=False, token=None), base_url="http://127.0.0.1:8765") as c:
        json_mesh = _part()
        r = c.get("/api/mesh.bin")
        assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
        assert r.content[:8] == MAGIC
        _same(decode_mesh(r.content), json_mesh)
        # the existing JSON route is unchanged, and both are gzipped on the wire
        assert c.get("/api/mesh").json()["faces"]
        assert r.headers.get("content-encoding") == "gzip"
        assert c.get("/api/mesh", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding") == "gzip"


def test_mesh_bin_route_carries_assembly_faces():
    _part()
    part = S.get_model()["name"]
    S.new_assembly("BinaryAsm")
    S.insert_component(part)
    S.insert_component(part, position=[100, 0, 0])
    with TestClient(create_app(mount_mcp=False, token=None), base_url="http://127.0.0.1:8765") as c:
        back = decode_mesh(c.get("/api/mesh.bin").content)
        _same(back, c.get("/api/mesh").json())
        assert {f["component"] for f in back["faces"]} == {f"{part}-1", f"{part}-2"}
        assert all("/" in f["id"] for f in back["faces"])


def test_assembly_frame_reused_across_tabs_until_linked_part_or_pose_changes(monkeypatch):
    from openswx.server.web_server import _viewport_mesh
    S.new_part("Block")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    feature = S.extrude(sk, 5)["feature"]
    S.new_assembly("Cached")
    S.insert_component("Block", fixed=False)
    asm = S.APP.asm
    original = asm.mesh
    calls = []

    def counted():
        calls.append(1)
        return original()

    monkeypatch.setattr(asm, "mesh", counted)
    frame = _viewport_mesh()
    S.activate_document("Block")
    S.activate_document("Cached")
    assert _viewport_mesh() == frame and len(calls) == 1
    S.activate_document("Block")
    S.edit_feature(feature, {"depth": 8})
    S.activate_document("Cached")
    changed = _viewport_mesh()
    assert changed != frame and len(calls) == 2
    S.move_component("Block-1", position=[30, 0, 0])
    moved = decode_mesh(_viewport_mesh())
    assert len(calls) == 3
    assert min(x for f in moved["faces"] for x in f["v"][::3]) == pytest.approx(30)


def test_embedded_assembly_reopens_from_disk_and_invalidates(tmp_path, monkeypatch):
    from build123d import Box
    from openswx.core.features import encode_shape
    from openswx.server.web_server import _viewport_mesh

    folder = tmp_path / "cache"
    monkeypatch.setenv("OPENSWX_CACHE", str(folder))
    S.new_part("Block")
    S.APP.doc.add_feature("import", {"brep": encode_shape(Box(10, 20, 5))}, name="Imported1")
    S.new_assembly("Pair")
    S.insert_component("Block")
    S.insert_component("Block", position=[50, 0, 0], rotation_deg=[0, 0, 90])
    data = S.APP.asm.to_dict()
    for c in data["components"]:
        c["link"] = None
    path = tmp_path / "Pair.oswasm"
    path.write_text(json.dumps(data))

    def reopen(stored):
        S.call("close_document", {"name": "Pair"})
        model = S.call("open_part", {"path": str(path), "include_volume": False})
        # (with no frame on disk the parts are loaded as the file opens)
        assert model.get("bodies") == (None if stored else 2) and ("volume_mm3" in model) != stored
        return S.APP.asm

    first = reopen(False)
    origins = []
    make_mesh = first.mesh

    def observed(**kwargs):
        origins.append(S.by_agent())
        return make_mesh(**kwargs)

    monkeypatch.setattr(first, "mesh", observed)
    frame = _viewport_mesh("ui")
    assert origins == [False]
    mesh = decode_mesh(frame)
    _same(mesh, S.get_mesh())
    assert len(mesh["faces"]) == 12 and len(mesh["edges"]) == 24
    assert max(x for f in mesh["faces"] for x in f["v"][::3]) == pytest.approx(60)
    assert first.components[0].doc().body is first.components[1].doc().body
    assert S.get_model()["volume_mm3"] == pytest.approx(2 * 10 * 20 * 5)

    warm = reopen(True)
    assert _viewport_mesh() == frame and all(c._doc is None for c in warm.components)
    S.call("open_component", {"component": "Block-1", "include_volume": False})
    S.call("activate_document", {"name": "Pair", "include_volume": False})
    assert _viewport_mesh() == frame and warm.components[1]._doc is None
    assert S.get_model()["volume_mm3"] == pytest.approx(2000)
    warm.components[0].doc().edit_feature("Imported1", {"brep": encode_shape(Box(10, 20, 12))})
    assert S.get_model()["volume_mm3"] == pytest.approx(10 * 20 * (5 + 12))
    edited = decode_mesh(_viewport_mesh())
    assert max(z for f in edited["faces"] for z in f["v"][2::3]) == pytest.approx(6)
    assert warm.components[1].doc().body.volume == pytest.approx(1000)

    entry, = folder.glob("assembly-mesh-*.bin")
    entry.write_bytes(frame[:100])
    repaired = reopen(True)
    assert _viewport_mesh() == frame and entry.stat().st_size > len(frame)
    repaired.components[1].x[3] = 70
    moved = decode_mesh(_viewport_mesh())
    assert max(x for f in moved["faces"] for x in f["v"][::3]) == pytest.approx(80)

    data["components"][0]["part"]["features"][0]["params"]["brep"] = encode_shape(Box(10, 20, 8))
    path.write_text(json.dumps(data))
    reopen(False)
    replaced = decode_mesh(_viewport_mesh())
    assert max(z for f in replaced["faces"] for z in f["v"][2::3]) == pytest.approx(4)

    monkeypatch.setenv("OPENSWX_CACHE", "off")
    S.call("close_document", {"name": "Pair"})
    model = S.call("open_part", {"path": str(path), "include_volume": False})
    assert model["bodies"] == 2
    _same(decode_mesh(_viewport_mesh()), replaced)


def test_linked_part_changes_without_changing_the_assembly_file(tmp_path, monkeypatch):
    from build123d import Box
    from openswx.core.features import encode_shape
    from openswx.server.web_server import _viewport_mesh

    folder = tmp_path / "cache"
    monkeypatch.setenv("OPENSWX_CACHE", str(folder))
    S.call("new_part", {"name": "Block"})
    S.APP.doc.add_feature("import", {"brep": encode_shape(Box(10, 20, 4))})
    part = tmp_path / "Block.oswprt"
    S.call("save_part", {"path": str(part)})
    S.call("new_assembly", {"name": "Linked"})
    S.call("insert_component", {"source": "Block"})
    path = tmp_path / "Linked.oswasm"
    S.call("save_part", {"path": str(path)})
    S.call("close_document", {"name": "Linked"})
    S.call("close_document", {"name": "Block"})
    data = json.loads(part.read_text())
    for height in (4, 12):
        data["features"][0]["params"]["brep"] = encode_shape(Box(10, 20, height))
        part.write_text(json.dumps(data))
        S.call("open_part", {"path": str(path), "include_volume": False})
        mesh = decode_mesh(_viewport_mesh("ui"))
        assert max(z for f in mesh["faces"] for z in f["v"][2::3]) == pytest.approx(height / 2)
        assert not list(folder.glob("assembly-mesh-*.bin"))
        S.call("close_document")


def _embedded_pair(tmp_path, monkeypatch, heights=(5, 5)):
    """A saved, self-contained assembly of two imported 10 x 20 mm blocks, with the disk cache in tmp_path."""
    from build123d import Box
    from openswx.core.features import encode_shape

    folder = tmp_path / "cache"
    monkeypatch.setenv("OPENSWX_CACHE", str(folder))
    S.new_part("Block")
    S.APP.doc.add_feature("import", {"brep": encode_shape(Box(10, 20, 5))}, name="Imported1")
    S.new_assembly("Pair")
    S.insert_component("Block")
    S.insert_component("Block", position=[50, 0, 0])
    data = S.APP.asm.to_dict()
    for c, height in zip(data["components"], heights):
        c["link"] = None
        c["part"] = copy.deepcopy(c["part"])
        c["part"]["features"][0]["params"]["brep"] = encode_shape(Box(10, 20, height))
    path = tmp_path / "Pair.oswasm"
    path.write_text(json.dumps(data), encoding="utf-8")
    _close_all()
    return folder, path, data


def _close_all():
    for name in list(S.APP.documents):
        S.call("close_document", {"name": name})


def _open(path):
    _close_all()
    return S.call("open_part", {"path": str(path), "include_volume": False})


def _components(frame):
    return {f["component"] for f in decode_mesh(frame)["faces"]}


@pytest.mark.parametrize("heights", [(5, 5), (5, 8)], ids=["one shared part", "two parts"])
def test_a_failed_component_load_is_not_cached(tmp_path, monkeypatch, heights):
    from openswx.core.features import misc
    from openswx.server.web_server import _viewport_mesh

    folder, path, _ = _embedded_pair(tmp_path, monkeypatch, heights)
    real = misc.import_brep
    failures = []

    def once(source):
        if not failures:
            failures.append(1)
            raise OSError("no space left on device")
        return real(source)

    monkeypatch.setattr(misc, "import_brep", once)
    _open(path)
    assert _components(_viewport_mesh()) != {"Block-1", "Block-2"} and failures
    assert not list(folder.glob("assembly-mesh-*.bin"))

    monkeypatch.setattr(misc, "import_brep", real)
    _open(path)
    assert _components(_viewport_mesh()) == {"Block-1", "Block-2"}
    assert len(list(folder.glob("assembly-mesh-*.bin"))) == 1


def _small_pool(monkeypatch):
    from openswx.core import assembly

    monkeypatch.setattr(assembly, "_PARALLEL_MIN_PARTS", 2)
    monkeypatch.setattr(assembly, "_PARALLEL_MIN_FACES", 1)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)


@pytest.mark.parametrize("large", [False, True])
def test_parallel_first_display_matches_serial_occurrences(tmp_path, monkeypatch, large):
    from build123d import Cylinder
    from openswx.core import assembly
    from openswx.core.features import encode_shape
    from openswx.server.web_server import _viewport_mesh

    _, path, data = _embedded_pair(tmp_path, monkeypatch)
    a, b = data["components"]
    b["part"]["name"] = "Pin"
    b["part"]["features"][0]["params"]["brep"] = encode_shape(Cylinder(3, 8))
    for c, color in ((a, "#123456"), (b, "#987654")):
        c["part"]["appearance"]["part"] = color
    data["large_assembly_mode"] = large
    data["components"].append({**a, "name": "Copy", "x": [0, 0, math.pi / 2, 30, 7, -1]})
    path.write_text(json.dumps(data), encoding="utf-8")
    _small_pool(monkeypatch)
    prepared = []
    original = assembly.AssemblyDocument._parallel_meshes

    def observe(*args):
        meshes = original(*args)
        prepared.append(len(meshes))
        return meshes

    monkeypatch.setattr(assembly.AssemblyDocument, "_parallel_meshes", observe)
    _open(path)
    assert all(c._doc is not None for c in S.APP.asm.components)
    frame = _viewport_mesh("ui")
    assert prepared == [3] and assembly.packing_assembly.get() is None
    assert frame == encode_mesh(S.call("get_mesh"))
    mesh = decode_mesh(frame)
    assert len(mesh["faces"]) == 15 and len(mesh["edges"]) == (0 if large else 27)
    for f in mesh["faces"]:
        assert f["color"] == ("#987654" if f["component"] == "Block-2" else "#123456")
    copy_faces = [f for f in mesh["faces"] if f["component"] == "Copy"]
    for axis, bounds in enumerate(((20, 40), (2, 12), (-3.5, 1.5))):
        values = [v for f in copy_faces for v in f["v"][axis::3]]
        assert (min(values), max(values)) == pytest.approx(bounds)
    _same(mesh, S.call("get_mesh"))
    _open(path)
    assert _viewport_mesh() == frame and all(c._doc is None for c in S.APP.asm.components)
    assert prepared == [3]


def test_repeated_or_modified_imports_do_not_start_workers(tmp_path, monkeypatch):
    from concurrent.futures import ProcessPoolExecutor
    from openswx.server.web_server import _viewport_mesh

    _, path, data = _embedded_pair(tmp_path, monkeypatch)
    _small_pool(monkeypatch)
    monkeypatch.setattr(ProcessPoolExecutor, "submit", lambda *args: pytest.fail("unexpected worker"))
    _open(path)
    assert _components(_viewport_mesh()) == {"Block-1", "Block-2"}
    other = data["components"][1]["part"]
    other["name"] = "Replacement"
    other["features"][0]["params"]["op"] = "replace"
    path.write_text(json.dumps(data), encoding="utf-8")
    _open(path)
    assert _components(_viewport_mesh()) == {"Block-1", "Block-2"}


def test_few_faces_do_not_start_workers(tmp_path, monkeypatch):
    from concurrent.futures import ProcessPoolExecutor
    from openswx.core import assembly
    from openswx.server.web_server import _viewport_mesh

    _, path, _ = _embedded_pair(tmp_path, monkeypatch, (5, 8))
    _small_pool(monkeypatch)
    monkeypatch.setattr(assembly, "_PARALLEL_MIN_FACES", 13)
    monkeypatch.setattr(ProcessPoolExecutor, "submit", lambda *args: pytest.fail("only twelve faces"))
    _open(path)
    assert _components(_viewport_mesh()) == {"Block-1", "Block-2"}


def test_worker_failure_retries_locally_before_storing(tmp_path, monkeypatch):
    from concurrent.futures import ProcessPoolExecutor
    from openswx.server.web_server import _viewport_mesh

    _, path, data = _embedded_pair(tmp_path, monkeypatch, (5, 8))
    data["components"][1]["part"]["name"] = "Tall"
    path.write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def unavailable(*args):
        calls.append(1)
        raise OSError("cannot start worker")

    monkeypatch.setattr(ProcessPoolExecutor, "submit", unavailable)
    _open(path)
    _small_pool(monkeypatch)
    frame = _viewport_mesh()
    assert calls and _components(frame) == {"Block-1", "Block-2"}
    _same(decode_mesh(frame), S.call("get_mesh"))
    _open(path)
    assert _viewport_mesh() == frame and all(c._doc is None for c in S.APP.asm.components)


def test_a_frame_over_the_limit_is_neither_written_nor_read(tmp_path, monkeypatch):
    from openswx.system import cache

    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path))
    monkeypatch.setattr(cache, "BYTES_LIMIT", 100, raising=False)
    cache.put_bytes("frame", "over", b"x" * 101)
    assert not list(tmp_path.iterdir())
    cache.put_bytes("frame", "at", b"x" * 100)
    assert cache.get_bytes("frame", "at") == b"x" * 100
    (tmp_path / "frame-big.bin").write_bytes(hashlib.sha256(b"x" * 101).digest() + b"x" * 101)
    assert cache.get_bytes("frame", "big") is None


def test_a_cache_entry_that_cannot_be_looked_at_is_a_miss(tmp_path, monkeypatch):
    from openswx.system import cache

    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path))
    cache.put_bytes("frame", "kept", b"x")
    assert cache.has_bytes("frame", "kept") and not cache.has_bytes("frame", "other")
    stat = os.stat

    def refused(p, *args, **kwargs):
        if str(p).endswith(".bin"):
            raise PermissionError(13, "refused", str(p))
        return stat(p, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refused)
    assert not cache.has_bytes("frame", "kept")


def _explode(data, value):
    data["explode"] = value


def _part_field(data, value):
    # (a part of its own name: parts of one name are compared while the file is read, which hides the error)
    data["components"][1]["name"] = "Other-1"
    data["components"][1]["part"] |= {"name": "Other", "configurations": value}


@pytest.mark.parametrize("damage, value", [
    (_part_field, 5),
    (_part_field, {"Default": {"suppressed": {}, "values": {}, "parent": []}}),
    (_explode, 5),
    (_explode, {"active": True, "steps": [{"components": 5}]}),
    (_explode, {"active": True, "steps": [{"components": ["Block-1"]}]}),
    (_explode, {"active": True, "steps": [{"components": ["Block-1"], "direction": [10 ** 400, 0, 0], "distance": 0.5}]}),
], ids=["configurations", "configuration parent", "explode", "explode components", "explode step", "explode too far"])
def test_a_damaged_file_opens_the_same_with_and_without_the_cache(tmp_path, monkeypatch, damage, value):
    folder, path, data = _embedded_pair(tmp_path, monkeypatch)
    damage(data, value)
    path.write_text(json.dumps(data), encoding="utf-8")

    def outcome():
        try:
            return "opened", _open(path)
        except Exception as exc:  # (whatever it is, the cache must not change it)
            return type(exc).__name__, str(exc)

    cached = outcome()
    monkeypatch.setenv("OPENSWX_CACHE", "off")
    assert cached == outcome()


def test_a_known_volume_stays_in_the_summary_of_a_warm_open(tmp_path, monkeypatch):
    from openswx.server.web_server import _viewport_mesh

    _, path, _ = _embedded_pair(tmp_path, monkeypatch)
    assert _open(path)["bodies"] == 2
    _viewport_mesh()
    warm = _open(path)
    assert "bodies" not in warm and "volume_mm3" not in warm
    for _ in range(2):  # (the first call loads the parts)
        assert S.get_model()["volume_mm3"] == pytest.approx(2 * 10 * 20 * 5)
        again = S.call("get_model", {"include_volume": False})
        assert again["volume_mm3"] == pytest.approx(2 * 10 * 20 * 5) and again["bodies"] == 2


def _move_and_undo():
    from openswx.server.web_server import _viewport_mesh
    S.call("move_component", {"name": "Block-2", "position": [70, 0, 0]})
    moved = decode_mesh(_viewport_mesh())
    assert max(x for f in moved["faces"] for x in f["v"][::3]) == pytest.approx(70 + 10 / 2)
    S.call("undo")


def _colour():
    S.call("edit_in_context", {"component": "Block-1"})
    S.call("set_appearance", {"color": "#ff0000"})
    S.call("return_to_assembly")


@pytest.mark.parametrize("change", [
    lambda: S.call("set_exploded", {"exploded": True}),
    lambda: S.call("show_alternate_position", {"name": "Apart"}),
    lambda: S.call("suppress_component", {"name": "Block-2"}),
    lambda: S.call("set_envelope", {"component": "Block-2"}),
    lambda: S.call("large_assembly_mode", {"on": True}),
    _colour,
    _move_and_undo,
], ids=["exploded", "alternate position", "suppressed", "envelope", "large assembly mode", "colour", "undo"])
def test_a_change_after_a_warm_open_gives_the_frame_of_an_uncached_one(tmp_path, monkeypatch, change):
    from openswx.server.web_server import _viewport_mesh

    _, path, data = _embedded_pair(tmp_path, monkeypatch)
    data["explode"] = {"active": False, "steps": [{"name": "Explode Step1", "components": ["Block-2"],
                                                   "direction": [0, 0, 1], "distance": 30}]}
    data["alternate_positions"] = {"Apart": {"Block-2": [0, 0, 0, 90, 0, 0]}}
    path.write_text(json.dumps(data), encoding="utf-8")
    _open(path)
    _viewport_mesh()
    _open(path)
    before = decode_mesh(_viewport_mesh())
    assert all(c._doc is None for c in S.APP.asm.components)  # (served from disk)
    change()
    warm = decode_mesh(_viewport_mesh())
    # (an undone move must show the picture from before; every other change must show)
    assert ((warm["faces"], warm["edges"]) == (before["faces"], before["edges"])) == (change is _move_and_undo)
    monkeypatch.setenv("OPENSWX_CACHE", "off")
    _open(path)
    change()
    _same(warm, decode_mesh(_viewport_mesh()))


def test_binary_payload_is_smaller_than_json():
    mesh = _part()
    raw = json.dumps(mesh, separators=(",", ":")).encode("utf-8")
    binary = encode_mesh(mesh)
    assert len(binary) < len(raw)


def test_only_triangle_data_travels_as_buffers():
    """Edge polylines and sketch geometry stay JSON number lists at full precision: the UI sends a picked vertex
    (edges[].p) back as a command argument and flattens sketch points (entities[].p) for the extrude handle, which
    a typed array breaks (it serialises as {"0": .., "1": ..} and does not flatten). Only the triangle data of
    faces, surfaces and context goes in buffers."""
    _part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [12.3, 4.56], 7.89)
    S.sketch_arc(sk, [0, 0], [10.1, 0], [0, 10.1]) if hasattr(S, "sketch_arc") else None
    mesh = S.get_mesh()
    assert any(len(e["p"]) >= 8 for e in mesh["edges"])
    assert any(len(e["p"]) >= 8 for s in mesh["sketches"] for e in s["entities"] if "p" in e)
    data = encode_mesh(mesh)
    header = json.loads(data[16:16 + struct.unpack_from("<I", data, 12)[0]])

    def buffers(value, path):
        if isinstance(value, dict):
            if set(value) == {"$buf"}:
                yield path
            for k, v in value.items():
                yield from buffers(v, f"{path}.{k}")
        elif isinstance(value, list):
            for v in value:
                yield from buffers(v, f"{path}[]")
    packed = set(buffers(header["mesh"], "mesh"))
    assert packed and packed <= {"mesh.faces[].v", "mesh.faces[].t", "mesh.surfaces[].v", "mesh.surfaces[].t",
                                 "mesh.context[].v", "mesh.context[].t"}, packed
    back = decode_mesh(data)
    assert back["edges"] == mesh["edges"] and back["sketches"] == mesh["sketches"]  # (exactly: no float32 rounding)
