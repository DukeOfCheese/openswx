"""What the readers accept from a file: how much it may unpack to, how many components an assembly may have, and the
numbers of a component's position. The limits are made small here, so no test needs a large file or much memory."""

import struct
import zipfile
import zlib

import pytest

from core_helpers import *  # noqa: F401,F403
from core_helpers import _sw_package
from test_open_feedback import IDENTITY, NS

from openswx.exchange import limits, sldprt


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(limits, "MAX_STREAM", 1000)
    monkeypatch.setattr(limits, "MAX_TOTAL", 2500)


def _file(tmp_path, streams, name="a.SLDPRT"):
    f = tmp_path / name
    f.write_bytes(_sw_package(streams))
    return str(f)


def _stated(package: bytes, size: int) -> bytes:
    """A package of one stream whose record states `size` bytes."""
    at = package.find(sldprt.RECORD) + 6 + 12
    return package[:at] + struct.pack("<I", size) + package[at + 4:]


def test_the_limits_leave_room_for_real_files():
    """In the 1118 documents of the SOLIDWORKS 2025 samples the largest stream has 7,938,610 bytes, the streams of one
    file come to 13,544,838 at most and the largest XML stream has 180,865."""
    mib = 2 ** 20
    assert (limits.MAX_XML, limits.MAX_STREAM, limits.MAX_TOTAL) == (32 * mib, 256 * mib, 1024 * mib)


def test_xml_over_its_limit_is_refused_before_it_is_parsed(tmp_path, monkeypatch):
    from openswx.exchange import fcstd

    def parse(text):
        raise AssertionError("parsed")
    path = _tree(tmp_path, {"asm": ["cyl"]})
    n = len(sldprt.read_streams(path)["swXmlContents/COMPINSTANCETREE"])
    monkeypatch.setattr(limits, "MAX_XML", n)
    assert len(sldprt.assembly_tree(path)["components"]) == 1
    doc = tmp_path / "a.FCStd"
    with zipfile.ZipFile(doc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Document.xml", b"<Document>" + b" " * n + b"</Document>")
    monkeypatch.setattr(limits, "MAX_XML", n - 1)
    monkeypatch.setattr(sldprt.ET, "fromstring", parse)
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.assembly_tree(path)
    with pytest.raises(ValueError, match="over the limit"):
        sldprt._xml_props(b"<a>" + b" " * n + b"</a>")
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.read_info(_file(tmp_path, {"swXmlContents/Features": b"<a>" + b" " * n + b"</a>"}))
    with pytest.raises(fcstd.FcstdError, match="over the limit"):
        fcstd.shape_files(str(doc))


def test_a_stream_at_the_limit_is_read_and_one_over_it_is_skipped(tmp_path, small):
    got = sldprt.read_streams(_file(tmp_path, {"at": bytes(1000), "over": bytes(1001), "empty": b"", "small": b"abc"}))
    assert {k: len(v) for k, v in got.items()} == {"at": 1000, "empty": 0, "small": 3}


@pytest.mark.parametrize("stated", [0, 10, 499])
def test_a_stream_is_unpacked_no_further_than_its_record_states(tmp_path, monkeypatch, stated):
    """500 bytes under a record that states fewer: at most one byte more than stated is unpacked, and the length
    check refuses it."""
    sizes, real = [], zlib.decompressobj

    class Counting:
        def __init__(self, *a):
            self.d = real(*a)

        def __getattr__(self, name):
            return getattr(self.d, name)

        def decompress(self, *a):
            out = self.d.decompress(*a)
            sizes.append(len(out))
            return out
    f = tmp_path / "a.SLDPRT"
    f.write_bytes(_stated(_sw_package({"x": bytes(500)}), stated))
    monkeypatch.setattr(sldprt.zlib, "decompressobj", Counting)
    with pytest.raises(ValueError, match="no valid records"):
        sldprt.read_streams(str(f))
    assert sum(sizes) == stated + 1


def _broken(size: int, wbits: int) -> bytes:
    """`size` zero bytes compressed, then a block that is none."""
    c = zlib.compressobj(9, zlib.DEFLATED, wbits)
    return c.compress(bytes(size)) + c.flush(zlib.Z_FULL_FLUSH) + b"\xff\xff\xff"


@pytest.fixture
def pieces(monkeypatch):
    """Limits of 10,000 bytes for a file, unpacked 100 at a time."""
    monkeypatch.setattr(limits, "PIECE", 100)
    monkeypatch.setattr(limits, "MAX_STREAM", 10_000)
    monkeypatch.setattr(limits, "MAX_TOTAL", 10_000)


def test_what_a_stream_unpacks_to_before_it_fails_is_counted(tmp_path, pieces):
    package = _stated(_sw_package({"x": b""}), 9000)
    payload = _broken(3000, -15)
    at = package.find(sldprt.RECORD)
    record = package[at:at + 26 + 1]
    record = record[:14] + struct.pack("<I", len(payload)) + record[18:] + payload
    f = tmp_path / "a.SLDPRT"
    f.write_bytes(record * 3)
    with pytest.raises(ValueError, match="no valid records"):
        sldprt.read_streams(str(f))
    f.write_bytes(record * 4)
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.read_streams(str(f))


def test_what_a_geometry_chunk_unpacks_to_before_it_fails_is_counted(pieces):
    assert list(sldprt._chunks(_broken(3000, 15) * 3)) == []
    with pytest.raises(ValueError, match="over the limit"):
        list(sldprt._chunks(_broken(3000, 15) * 4))
    cut = zlib.compress(bytes(3000))[:-4]  # (one that ends too soon)
    with pytest.raises(ValueError, match="over the limit"):
        list(sldprt._chunks(cut * 4))


def test_chunks_that_do_not_unpack_are_passed_over_up_to_a_number(monkeypatch):
    """None of the 1904 geometry streams in the SOLIDWORKS 2025 samples has one."""
    good = zlib.compress(b"geometry")
    monkeypatch.setattr(limits, "MAX_FAILED", 5)
    assert [out for _, out in sldprt._chunks(b"\x78\x9c\xff" * 5 + good)] == [b"geometry"]
    with pytest.raises(ValueError, match="damaged"):
        list(sldprt._chunks(b"\x78\x9c\xff" * 6 + good))
    with pytest.raises(ValueError, match="damaged"):  # (counted for the file)
        sldprt.parasolid_blocks({f"Partition-{i}": b"\x78\x9c\xff" * 3 for i in range(2)})


def test_each_start_reads_only_what_it_needs(monkeypatch):
    """The compressed bytes handed to zlib: a number of small pieces for each start, never the rest of the stream."""
    given, real = [], zlib.decompressobj

    class Counting:
        def __init__(self, *a):
            self.d = real(*a)

        def __getattr__(self, name):
            return getattr(self.d, name)

        def decompress(self, data, *a):
            given.append(len(data))
            return self.d.decompress(data, *a)
    raw = b"\x78\x9c" * 500 + bytes(1_000_000)
    monkeypatch.setattr(sldprt.zlib, "decompressobj", Counting)
    assert list(sldprt._chunks(raw)) == []
    assert len(given) >= 500 and max(given) <= 1 << 16


def test_a_chunk_longer_than_a_piece_is_read_whole(monkeypatch):
    import random
    data = random.Random(1).randbytes(300_000)  # (it does not compress: the input is long too)
    raw = b"head" + zlib.compress(data) + b"12345678" + zlib.compress(b"next")
    first = len(zlib.compress(data))
    assert list(sldprt._chunks(raw)) == [(4, data), (4 + first + 8, b"next")]
    monkeypatch.setattr(limits, "PIECE", 1000)
    assert list(sldprt._chunks(raw)) == [(4, data), (4 + first + 8, b"next")]


def test_a_file_whose_streams_come_to_more_than_the_limit_is_refused(tmp_path, small):
    assert len(sldprt.read_streams(_file(tmp_path, {"a": bytes(1000), "b": bytes(1000), "c": bytes(500)}))) == 3
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.read_streams(_file(tmp_path, {"a": bytes(1000), "b": bytes(1000), "c": bytes(501)}))


def test_geometry_chunks_that_come_to_more_than_the_limit_are_refused(small):
    chunk = zlib.compress(bytes(1250))
    assert [len(out) for _, out in sldprt._chunks(chunk * 2)] == [1250, 1250]
    with pytest.raises(ValueError, match="over the limit"):
        list(sldprt._chunks(chunk * 2 + zlib.compress(b"x")))
    with pytest.raises(ValueError, match="over the limit"):
        list(sldprt._chunks(zlib.compress(bytes(2501))))
    # one limit for the file, not one for each of its streams
    assert sldprt.parasolid_blocks({"Partition-1": chunk, "Partition-2": chunk}) == []
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.parasolid_blocks({"Partition-1": chunk, "Partition-2": chunk, "Partition-3": chunk})


def test_an_archive_that_unpacks_to_more_than_the_limit_is_refused(tmp_path, small):
    from openswx.exchange.fcstd import FcstdError, shape_files
    doc = tmp_path / "a.FCStd"
    with zipfile.ZipFile(doc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Document.xml", b"<Document>" + b" " * 1000 + b"</Document>")
    with pytest.raises(FcstdError, match="over the limit"):
        shape_files(str(doc))
    mesh = tmp_path / "a.3mf"
    with zipfile.ZipFile(mesh, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", bytes(1001))
    with pytest.raises(S.CommandError, match="over the limit"):
        S.call("open_part", {"path": str(mesh)}, "ui")


def test_an_archive_member_is_held_to_what_it_unpacks_to(tmp_path, small):
    """The size an archive states is not trusted when openswx unpacks it itself, and only the usual compression is
    read."""
    f = tmp_path / "a.zip"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("ok", bytes(1000), zipfile.ZIP_DEFLATED)
        z.writestr("over", bytes(1001), zipfile.ZIP_DEFLATED)
        z.writestr("other", b"abc", zipfile.ZIP_BZIP2)
    with zipfile.ZipFile(f) as z:
        assert limits.read_member(z, "ok", limits.Budget()) == bytes(1000)
        with pytest.raises(ValueError, match="over the limit"):
            limits.read_member(z, "over", limits.Budget())
        with pytest.raises(ValueError, match="compressed in a way"):
            limits.read_member(z, "other", limits.Budget())
        budget = limits.Budget()
        limits.read_member(z, "ok", budget)
        limits.read_member(z, "ok", budget)
        with pytest.raises(ValueError, match="over the limit"):  # (2500 for the whole file)
            limits.read_member(z, "ok", budget)


def _mesh(tmp_path, model=None, stated=None, name="box.3mf", how=zipfile.ZIP_DEFLATED, side=5) -> str:
    """A 5 mm cube (or `side`) as a .3mf; `model` changes its model's XML, `stated` is the size the archive gives for it."""
    from build123d import Box, Mesher
    plain = tmp_path / "plain.3mf"
    m = Mesher()
    m.add_shape(Box(side, side, side))
    m.write(str(plain))
    with zipfile.ZipFile(plain) as z:
        members = {i.filename: z.read(i) for i in z.infolist()}
    key = next(n for n in members if n.endswith(".model"))
    members[key] = model(members[key]) if model else members[key]
    f = tmp_path / name
    with zipfile.ZipFile(f, "w", how) as z:
        for n, data in members.items():
            z.writestr(n, data)
    if stated is not None:
        size = struct.pack("<I", len(members[key]))
        assert f.read_bytes().count(size) >= 2  # (before the member and in the directory)
        f.write_bytes(f.read_bytes().replace(size, struct.pack("<I", stated)))
    return str(f)


def test_a_mesh_is_read_when_its_members_are_as_long_as_the_archive_states(tmp_path):
    for how in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
        S.call("open_part", {"path": _mesh(tmp_path, how=how)}, "ui")
        assert S.APP.doc.body.volume == pytest.approx(5 ** 3)


@pytest.mark.parametrize("stated", [100, 11_000_000])
def test_a_mesh_with_a_wrong_size_in_its_archive_is_refused(tmp_path, monkeypatch, stated):
    import build123d

    def longer(xml):
        return xml.replace(b"<resources>", b" " * 10_000 + b"<resources>", 1)
    path = _mesh(tmp_path, longer, stated)
    monkeypatch.setattr(build123d.Mesher, "read", lambda *a: pytest.fail("the mesh reader was called"))
    with pytest.raises(S.CommandError, match="states"):
        S.call("open_part", {"path": path}, "ui")


def test_the_xml_of_a_mesh_has_its_own_limit(tmp_path, monkeypatch):
    path = _mesh(tmp_path)
    with zipfile.ZipFile(path) as z:
        size = max(i.file_size for i in z.infolist())
    monkeypatch.setattr(limits, "MAX_XML", size)
    S.call("open_part", {"path": path}, "ui")
    monkeypatch.setattr(limits, "MAX_XML", size - 1)
    with pytest.raises(S.CommandError, match="over the limit"):
        S.call("open_part", {"path": path}, "ui")
    renamed = tmp_path / "other.3mf"  # (known by what it holds, whatever it is called)
    with zipfile.ZipFile(renamed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/model.png", b"\xef\xbb\xbf <model>" + b" " * size + b"</model>")
    with pytest.raises(ValueError, match="over the limit"):
        limits.checked_zip(str(renamed), str(tmp_path / "copy.3mf"))
    with zipfile.ZipFile(renamed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/plate.png", b"\x89PNG" + bytes(size))
    limits.checked_zip(str(renamed), str(tmp_path / "copy.3mf"))


def _cube(tmp_path, side, pad=0) -> bytes:
    """The bytes of a .3mf of a cube, with `pad` spaces in its model's XML."""
    path = _mesh(tmp_path, lambda xml: xml.replace(b"</model>", b" " * pad + b"</model>"), side=side)
    with open(path, "rb") as fh:
        return fh.read()


@pytest.mark.parametrize("large_first", [True, False])
def test_the_mesh_that_is_read_is_the_one_that_was_checked(tmp_path, monkeypatch, large_first):
    """Two archives in one file: only the one whose members were checked is ever given to the mesh library."""
    monkeypatch.setattr(limits, "MAX_XML", 1_000_000)
    large, little = _cube(tmp_path, 5, pad=2_000_000), _cube(tmp_path, 7)
    f = tmp_path / "two.3mf"
    f.write_bytes(large + little if large_first else little + large)
    if large_first:  # (the directory at the end of the file is the 7 mm cube's)
        S.call("open_part", {"path": str(f)}, "ui")
        assert S.APP.doc.body.volume == pytest.approx(7 ** 3)
    else:
        with pytest.raises(S.CommandError, match="over the limit"):
            S.call("open_part", {"path": str(f)}, "ui")


@pytest.mark.parametrize("again", ["3D/3dmodel.model", "3d/3DMODEL.model", "/3D/3dmodel.model"])
def test_a_mesh_with_two_members_of_one_name_is_refused(tmp_path, monkeypatch, again):
    import build123d
    import warnings
    path = _mesh(tmp_path)
    with zipfile.ZipFile(path, "a") as z, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # (zipfile's own warning about the name)
        z.writestr(again, z.read("3D/3dmodel.model"))
    monkeypatch.setattr(build123d.Mesher, "read", lambda *a: pytest.fail("the mesh reader was called"))
    with pytest.raises(S.CommandError, match="more than once"):
        S.call("open_part", {"path": path}, "ui")


def test_a_mesh_whose_member_is_damaged_is_refused(tmp_path):
    path = _mesh(tmp_path, how=zipfile.ZIP_STORED)
    with open(path, "rb") as fh:
        raw = fh.read()
    assert raw.count(b"<vertex ") >= 8
    with open(path, "wb") as fh:
        fh.write(raw.replace(b"<vertex ", b"<vertix ", 1))  # (as long as before, not what was written)
    with pytest.raises(S.CommandError, match="damaged"):
        S.call("open_part", {"path": path}, "ui")


# ------------------------------------------------------------------------------------------- SOLIDWORKS assemblies


def _tree(folder, models: dict[str, list[str]], name="asm", files=(), transform=IDENTITY) -> str:
    """An .sldasm: `models` gives the names of the models each model holds (the first is the assembly itself; one
    that holds none is a part). `files`: assemblies with a file of their own beside this one."""
    ids = {n: i for i, n in enumerate(dict.fromkeys([*models, *(x for v in models.values() for x in v)]), 1)}
    kind = {n: "ASSEMBLY" if models.get(n) or n in files else "PART" for n in ids}
    ext = {"ASSEMBLY": "SLDASM", "PART": "SLDPRT"}
    xml = f'<?xml version="1.0" encoding="UTF-8"?><swSolidWorks xmlns="{NS}"><swHeader>'
    xml += "".join(f'<swFile id="{i}" swDocType="{kind[n]}" swPath="D:\\elsewhere\\{n}.{ext[kind[n]]}"/>' for n, i in ids.items())
    xml += "</swHeader><swModelList>"
    for n, i in ids.items():
        xml += f'<swModel id="{100 + i}" swName="{n}" swFileRef="{i}">' + "".join(
            f'<swReference swComponentName="{x}" swReferenceNumber="{k}" swModelRef="{100 + ids[x]}" '
            f'swTransform="{transform}"/>' for k, x in enumerate(models.get(n, []), 1)) + "</swModel>"
    return _file(folder, {"swXmlContents/COMPINSTANCETREE": (xml + "</swModelList></swSolidWorks>").encode()}, f"{name}.SLDASM")


def test_an_assembly_with_too_many_components_is_refused(tmp_path, monkeypatch):
    """Two subassemblies of two parts each: 2 + 2 x 2 = 6 components, the subassemblies counted."""
    path = _tree(tmp_path, {"asm": ["sub", "sub"], "sub": ["cyl", "cyl"]})
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 6)
    assert len(sldprt.assembly_tree(path)["components"]) == 4
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 5)
    with pytest.raises(ValueError, match="too many components"):
        sldprt.assembly_tree(path)
    with pytest.raises(S.CommandError, match="too many components"):
        S.call("open_part", {"path": path}, "ui")


def test_components_in_files_of_their_own_are_counted_together(tmp_path, monkeypatch):
    path = _tree(tmp_path, {"asm": ["sub", "sub"]}, files=("sub",))
    _tree(tmp_path, {"sub": ["cyl", "cyl"]}, "sub")
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 6)
    assert [c["name"] for c in sldprt.assembly_tree(path)["components"]] == ["sub-1/cyl-1", "sub-1/cyl-2", "sub-2/cyl-1", "sub-2/cyl-2"]
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 5)
    with pytest.raises(ValueError, match="too many components"):
        sldprt.assembly_tree(path)


def test_an_assembly_that_contains_itself_is_refused(tmp_path):
    with pytest.raises(ValueError, match="contains itself"):  # in one file
        sldprt.assembly_tree(_tree(tmp_path, {"asm": ["a"], "a": ["b"], "b": ["a"]}))
    with pytest.raises(ValueError, match="contains itself"):
        sldprt.assembly_tree(_tree(tmp_path, {"asm": ["asm"]}))
    path = _tree(tmp_path, {"asm": ["sub"]}, files=("sub",))  # through another file
    _tree(tmp_path, {"sub": ["asm"]}, "sub", files=("asm",))
    with pytest.raises(ValueError, match="contains itself"):
        sldprt.assembly_tree(path)


@pytest.mark.parametrize("at", [0, 13, 15])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e999"])
def test_a_component_position_that_is_not_finite_is_refused(tmp_path, at, value):
    numbers = IDENTITY.split()
    numbers[at] = value
    with pytest.raises(ValueError, match="position"):
        sldprt.assembly_tree(_tree(tmp_path, {"asm": ["cyl"]}, transform=" ".join(numbers)))


def _counted(monkeypatch, owner, name):
    calls, real = [], getattr(owner, name)

    def call(*a, **kw):
        calls.append(a)
        return real(*a, **kw)
    monkeypatch.setattr(owner, name, call)
    return calls


def test_a_component_file_is_looked_for_once(tmp_path, monkeypatch):
    path = _tree(tmp_path, {"asm": ["cyl"] * 5 + ["other"]})
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "cyl.SLDPRT").write_bytes(b"x")
    searched = _counted(monkeypatch, type(tmp_path), "rglob")
    got = sldprt.assembly_tree(path)["components"]
    assert [c["path"] for c in got] == [str(tmp_path / "lib" / "cyl.SLDPRT")] * 5 + [None] and len(searched) == 2


def test_a_subassembly_file_is_read_once_and_counted_each_time(tmp_path, monkeypatch):
    path = _tree(tmp_path, {"asm": ["sub"] * 4}, files=("sub",))
    _tree(tmp_path, {"sub": ["cyl", "cyl"]}, "sub")
    read = _counted(monkeypatch, sldprt, "read_streams")
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 12)  # 4 + 4 x 2
    names = [c["name"] for c in sldprt.assembly_tree(path)["components"]]
    assert names == [f"sub-{i}/cyl-{k}" for i in range(1, 5) for k in (1, 2)] and len(read) == 2
    monkeypatch.setattr(limits, "MAX_COMPONENTS", 11)
    with pytest.raises(ValueError, match="too many components"):
        sldprt.assembly_tree(path)


@pytest.mark.parametrize("stored", ["", ".", "..", "D:\\x\\..", "D:\\x\\*", "*.SLDPRT", "cy?.SLDPRT", "[c]yl.SLDPRT", "lib"])
def test_a_stored_name_that_names_no_file_finds_none(tmp_path, stored):
    (tmp_path / "cyl.SLDPRT").write_bytes(b"x")
    (tmp_path / "lib").mkdir()
    assert sldprt._find_component(stored, tmp_path / "a.SLDASM") == (None, None)


def test_a_file_with_brackets_in_its_name_is_found(tmp_path):
    f = tmp_path / "lib" / "cyl [2].SLDPRT"
    f.parent.mkdir()
    f.write_bytes(b"x")
    assert sldprt._find_component("D:\\x\\cyl [2].SLDPRT", tmp_path / "a.SLDASM") == (str(f), None)


@pytest.mark.parametrize("numbers", ["1e308 0 0 0 0 1 0 0 0 0 1 0 1e10 0 0 1", "1 0 0 0 0 1 0 0 0 0 1 0 1e308 0 0 1"])
@pytest.mark.parametrize("own_file", [False, True])
def test_a_combined_position_that_is_not_finite_is_refused(tmp_path, numbers, own_file):
    """Each number is finite: the product of two, or the change from metres to millimetres, is not."""
    models = {"asm": ["sub"], "sub": ["cyl"]}
    if own_file:
        _tree(tmp_path, {"sub": ["cyl"]}, "sub", transform=numbers)
        path = _tree(tmp_path, {"asm": ["sub"]}, files=("sub",), transform=numbers)
    else:
        path = _tree(tmp_path, models, transform=numbers)
    with pytest.raises(ValueError, match="position"):
        sldprt.assembly_tree(path)


def test_what_is_read_to_unpack_counts_too(monkeypatch):
    """1000 places that look like a chunk, each reading on through the same 200 KB of empty blocks: next to nothing
    unpacks, but reading it 1000 times is 200 MB."""
    monkeypatch.setattr(limits, "MAX_FAILED", 2000)
    starts = b"\x78\x9c\x00\x02\x00\xfd\xff" * 999 + b"\x78\x9c"
    raw = starts + b"\x00\x00\x00\xff\xff" * 40_000  # (stored blocks of no bytes, and no last one)
    budget = limits.Budget()
    budget.to_read = 20_000_000
    with pytest.raises(ValueError, match="over the limit"):
        list(sldprt._chunks(raw, budget))
    assert 80 < budget.failed < 120  # (20 MB / 200 KB each)


def test_a_stream_counts_what_it_unpacks_to_and_what_it_was():
    data = zlib.compress(bytes(3_000_000))
    budget = limits.Budget()
    left, to_read = budget.left, budget.to_read
    out, size, end = limits.inflate(b"ab" + data + b"cd", budget, 2)
    assert (len(out), size, end) == (3_000_000, 3_000_000, 2 + len(data))
    assert (left - budget.left, to_read - budget.to_read) == (3_000_000, len(data))
