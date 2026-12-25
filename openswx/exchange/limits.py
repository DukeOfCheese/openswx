"""How much data the readers unpack from one compressed file: far more than any real model holds, and little enough
that a small file cannot fill the memory."""

from __future__ import annotations

import struct
import zipfile
import zlib

MAX_XML = 32 << 20  # bytes: XML to parse, whose tree takes many times its size (the largest in the SOLIDWORKS 2025 samples is 0.2 MB)
MAX_STREAM = 256 << 20  # bytes: one stream or archive member (8 MB there)
MAX_TOTAL = 1 << 30  # bytes: everything unpacked from one file (14 MB there)
MAX_FAILED = 1000  # places in one file that look like a geometry chunk and do not unpack (none there)
PIECE = 1 << 20  # bytes unpacked at a time
_FEED = 1 << 16  # compressed bytes read at a time
MAX_CUT_LIST = 16 << 20  # bytes: an assembly's list of the bodies its own cuts leave (7.5 KB there)
MAX_COMPONENTS = 100_000  # in one assembly, with the subassemblies and what they hold (94 there)
MAX_EMBEDDED = 4 << 30  # bytes: everything unpacked from the documents stored inside one assembly (virtual components)
MAX_EMBEDDED_DEPTH = 8  # documents one inside the other (2 there)
MAX_EMBEDDED_COUNT = 10_000  # documents stored inside one assembly and inside each other
MAX_OPENED = 32 << 30  # bytes: what is unpacked again of files of one assembly that were read before
MAX_TREE_XML = 256 << 20  # bytes: XML of the assembly files of one assembly, parsed (under 1 MB there)
MAX_COMPONENT_NAME = 4096  # characters of a component's name with those of the subassemblies it is in (under 100 there)
MAX_ALL_NAMES = 64_000_000  # characters: the names of all components of an assembly
MAX_STORED_NAME = 1000  # characters of the file name of a virtual component
MAX_CUT_BODIES = 256 << 20  # bytes: the stored bodies that the cuts of one assembly leave, kept while it opens
MAX_MATE_LIST = 8 << 20  # bytes: an assembly's list of mates (366 KB there)
MAX_MATE_STRINGS = 1_000_000  # strings and class names in that list (752 there)
MAX_MATES = 100_000  # in one assembly (86 there)


class Budget:
    """What may still be unpacked from one file: `take` each piece's size; ValueError past `total` (MAX_TOTAL). `read` what
    was gone through for it (a stream can be long and unpack to nothing); ValueError past `total` as well. `fail` for each
    chunk that does not unpack; ValueError past MAX_FAILED. `parent`: another budget that all of it counts in as well."""

    def __init__(self, total: int | None = None, parent: Budget | None = None):
        self.parent = parent
        self.total = MAX_TOTAL if total is None else total
        self.left, self.to_read, self.failed = self.total, self.total, 0

    def take(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise ValueError(f"the file unpacks to more than {self.total} bytes, which is over the limit")
        if self.parent is not None:
            self.parent.take(size)

    def read(self, size: int) -> None:
        self.to_read -= size
        if self.to_read < 0:
            raise ValueError(f"unpacking the file means reading more than {self.total} bytes, which is over the limit")
        if self.parent is not None:
            self.parent.read(size)

    def fail(self) -> None:
        self.failed += 1
        if self.failed > MAX_FAILED:
            raise ValueError(f"the file is damaged: more than {MAX_FAILED} of its chunks do not unpack")


def inflate(data: bytes, budget: Budget, start: int = 0, end: int | None = None, wbits: int = zlib.MAX_WBITS,
            limit: int | None = None, to=None) -> tuple[bytes | None, int, int | None]:
    """Unpack the compressed stream at `start` of `data`, a piece at a time, each counted in `budget` as it comes, so
    a stream that fails later is counted too. Returns (its bytes, how many, where in `data` it ends). The bytes are
    None when it fails, and empty when each piece is given to the function `to` instead; the end is None when it was
    not reached: the stream fails, is cut short by `end`, or has more than `limit` bytes (no more than that are
    unpacked)."""
    d, view = zlib.decompressobj(wbits), memoryview(data)
    at, end = start, len(data) if end is None else end
    out, size = [], 0
    while not d.eof:
        room = PIECE if limit is None else min(PIECE, limit - size)
        if room <= 0:
            return b"".join(out), size, None
        feed = d.unconsumed_tail
        if not feed:
            feed = view[at:min(at + _FEED, end)]
            at += len(feed)
        try:
            piece = d.decompress(feed, room)
        except zlib.error:
            budget.read(len(feed))
            budget.take(room)  # (what it unpacked before it failed is not known: at most this)
            return None, size, None
        if not piece and not len(feed):
            return b"".join(out), size, None
        size += len(piece)
        budget.take(len(piece))
        budget.read(len(feed) - len(d.unused_data if d.eof else d.unconsumed_tail))
        (to or out.append)(piece)
    return b"".join(out), size, at - len(d.unused_data)


def check_xml(raw: bytes) -> bytes:
    """`raw`, to be parsed as XML; ValueError when it is larger than MAX_XML."""
    if len(raw) > MAX_XML:
        raise ValueError(f"the file holds {len(raw)} bytes of XML in one piece, which is over the limit of {MAX_XML}")
    return raw


def checked_zip(path: str, copy: str) -> None:
    """For an archive another library is to read: write its members into the new archive `copy`, which is the one to
    give it, so that it reads what was checked here and nothing else. They are unpacked a piece at a time. ValueError
    when they are together, or one alone, larger than the limits (MAX_XML for one that holds XML), when a member is
    not exactly what the archive states, or when two have one name."""
    budget, names = Budget(), set()
    with zipfile.ZipFile(path) as z, open(path, "rb") as fh, zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as new:
        for info in z.infolist():
            name = info.filename.replace("\\", "/").lstrip("/").casefold()
            if name in names:
                raise ValueError(f"{info.filename} is in the archive more than once")
            names.add(name)
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError(f"{info.filename} in the archive is compressed in a way openswx does not read")
            fh.seek(info.header_offset)
            head = fh.read(30)  # (the member's own header, with the lengths of its name and of an extra field at the end)
            if len(head) < 30 or head[:4] != b"PK\x03\x04":
                raise ValueError(f"{info.filename} is not where the archive states")
            fh.seek(sum(struct.unpack("<HH", head[26:])), 1)
            data = fh.read(info.compress_size)
            crc = 0
            with new.open(info.filename, "w") as out:
                def put(piece):
                    nonlocal crc
                    crc = zlib.crc32(piece, crc)
                    out.write(piece)
                if info.compress_type == zipfile.ZIP_STORED:
                    start, size, end = data[:64], len(data), info.compress_size
                    budget.take(size)
                    put(data)
                else:
                    start = inflate(data, budget, wbits=-15, limit=64)[0] or b""
                    _, size, end = inflate(data, budget, wbits=-15, limit=min(info.file_size, MAX_STREAM) + 1, to=put)
            xml = info.filename.lower().endswith(".model") or start.lstrip(b"\xef\xbb\xbf\xff\xfe\0 \t\r\n").startswith(b"<")
            most = min(MAX_XML, MAX_STREAM) if xml else MAX_STREAM
            if size > most:
                raise ValueError(f"{info.filename} in the archive unpacks to more than {most} bytes, which is over the limit")
            if size != info.file_size or end != len(data):
                raise ValueError(f"{info.filename} in the archive is not as long as the archive states")
            if crc != info.CRC:
                raise ValueError(f"{info.filename} in the archive is damaged: it is not what was written")


def read_member(z: zipfile.ZipFile, name: str, budget: Budget) -> bytes:
    """A member's bytes, unpacked a piece at a time, so that no more than the limits is ever held."""
    info = z.getinfo(name)
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError(f"{name} in the archive is compressed in a way openswx does not read")
    out, size = [], 0
    with z.open(info) as fh:
        while piece := fh.read(1 << 20):
            size += len(piece)
            budget.take(len(piece))
            if size > MAX_STREAM:
                raise ValueError(f"{name} in the archive unpacks to more than {MAX_STREAM} bytes, which is over the limit")
            out.append(piece)
    return b"".join(out)
