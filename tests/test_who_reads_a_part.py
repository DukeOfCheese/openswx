"""Whatever is done next in an open assembly, by the user or an agent, a part whose file was not read when the assembly was
opened stays as the assembly has it, and its file is not looked at. The table has every step that can lead to a part's file."""
import io
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from core_helpers import S
from openswx.core import sources
from openswx.core.assembly import AssemblyDocument, Component
from openswx.system import jobs, recovery, shares
from test_keep_open_work import _deeper, _file, _files, _missing, _rig, _stored, rig, ui  # noqa: F401
from test_network_shares import PARTS
from test_stored_paths import HOST, share  # noqa: F401
from test_who_follows_what import _recoverable, _total

MARK = "only in the file that is not read"
COPY, HELD = 10 ** 3, 20 ** 3  # (mm3: the part as the assembly has it, and as its file does)

LIBRARY = {Path.resolve.__code__.co_filename, os.path.realpath.__code__.co_filename}


def _follows_links() -> bool:
    """Whether the call being noted is made by Path.resolve or realpath itself: Python 3.12 ends each resolve with a stat."""
    f = sys._getframe(2)
    while f is not None:
        name, file = f.f_code.co_name, f.f_code.co_filename
        if file in LIBRARY and name in ("resolve", "realpath"):
            return True
        if file not in LIBRARY and not (name == "call" and Path(file).parent == Path(__file__).parent):  # (`call`: what notes the calls)
            return False
        f = f.f_back
    return False


class Kit:
    """An assembly with Block (10 mm) and the part Far (10 mm in the copy, 20 mm in its file), opened by an agent, or for the
    case "left out" by the user; `act` is what does the next step."""

    def __init__(self, tmp: Path, monkeypatch, share, case: str, depth: int, act: str, there: bool = True):  # noqa: F811
        self.tmp, self.act, self.depth, self.share, self.monkeypatch = tmp, act, depth, share, monkeypatch
        self.ws, self.looked = tmp / "ws", []
        monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp))
        block, other = _file(self.ws / "Block.oswprt", 10), _file(self.ws / "Other.oswprt", 6)
        self.other = other
        far = (tmp / "far" if case == "outside" else share.folder) / "Far.oswprt"
        self.far = _file(far, 20)
        far.write_text(json.dumps({**json.loads(far.read_text(encoding="utf-8")), "properties": {"Note": MARK}}), encoding="utf-8")
        if not there:
            (tmp / "else").mkdir()
            far.rename(tmp / "else" / "Far.oswprt")
        copy = json.loads(block.read_text(encoding="utf-8"))
        c = {"name": "Far-1", "part": {**copy, "name": "Far"}, "x": [0.0] * 6, "fixed": True,
             "file": str(far) if case == "outside" else f"{HOST}/Far.oswprt"}
        for k in range(depth):
            c = {"name": f"Sub{k}-1", "part": {"format": "openswx-assembly", "version": 1, "name": f"Sub{k}", "mates": [], "components": [c]},
                 "x": [0.0] * 6, "fixed": True}
        self.path = self.ws / "Kit.oswasm"
        self.path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "Kit", "mates": [], "components": [
            c, {"name": "Block-1", "part": copy, "x": [0.0, 0.0, 0.0, 40.0, 0.0, 0.0], "fixed": True, "file": "Block.oswprt"}]}), encoding="utf-8")
        S.APP.documents.clear()
        if case != "left out":
            monkeypatch.setenv("OPENSWX_WORKSPACE", str(self.ws))
        S.call("files_roots", {}, "ui")
        shares._parts.clear()
        self._watch()
        if case == "left out":
            S.call("open_part", {"path": str(self.path), "network_shares": {PARTS: "skip"}}, "ui")
        else:
            S.call("open_part", {"path": str(self.path)}, "agent")
        share.touched.clear()
        self.asm = S.APP.asm

    def _watch(self) -> None:
        """Note every time the disk is asked about Far's own file (finding where its links lead is not one)."""
        key = os.path.normcase(self.far)
        for owner, name in ((Path, "exists"), (Path, "is_file"), (Path, "stat"), (Path, "open"), (Path, "read_text"), (Path, "read_bytes"),
                            (os.path, "exists"), (os.path, "isfile"), (os.path, "samefile"), (os, "stat"), (os, "access"), (io, "open"),
                            (shutil, "copyfile")):
            real = getattr(owner, name)

            def call(*a, _real=real, _name=name, **kw):
                if any(isinstance(p, (str, Path)) and os.path.normcase(p) == key for p in a[:2]) and not _follows_links():
                    self.looked.append(_name)
                return _real(*a, **kw)
            self.monkeypatch.setattr(owner, name, call)

    def do(self, name, /, **args):
        got = S.call(name, args, self.act)
        if isinstance(got, dict) and got.get("needs") == "network_shares" and self.act == "ui":  # (an agent waits for the user)
            got = S.call(name, {**args, "network_shares": {PARTS: "skip"}}, self.act)
        return got

    def go(self) -> None:
        self.do("activate_document", name=S.APP.name_of(self.asm))

    @property
    def top(self) -> str:
        return self.asm.components[0].name

    def noted(self) -> bool:
        return bool({os.path.normcase(self.far), os.path.normcase(self.far.resolve())} & shares._parts)

    def shown(self) -> float:
        c, docs = self.asm.components[0], S.APP.documents
        return c.doc(docs).body.volume


def _recover(k: Kit) -> None:
    copy = k.tmp / "copy.json"
    copy.write_text(json.dumps(k.asm.to_dict()), encoding="utf-8")
    S.APP.documents.clear()
    _recoverable(k.monkeypatch, {"name": "Kit", "kind": "assembly", "path": str(k.path), "file": str(copy)})
    k.do("recover_document", id="0")
    k.asm = S.APP.asm


def _step(k: Kit) -> None:
    k.do("move_component", name="Block-1", position=[80, 0, 0])


def _edit(k: Kit) -> None:
    k.do("edit_in_context", component=k.top if not k.depth else "Block-1")


def _job(k: Kit) -> None:
    got = jobs.wait(k.do("start_job", name="edit_in_context", args={"component": k.top if not k.depth else "Block-1"})["id"], 60)
    assert got["state"] == "done", got


def _into_another(k: Kit) -> None:
    k.do("new_assembly", name="Outer")
    k.do("insert_component", source="Kit")
    k.do("save_part", path=str(k.ws / "Outer.oswasm"))


ROUTES = {
    "open": lambda k: None,
    "close a tab": lambda k: (_edit(k), k.do("close_document")),
    "close the tab of another part": lambda k: (k.do("open_part", path=str(k.ws / "Block.oswprt")), k.do("close_document")),
    "save": lambda k: (_step(k), k.do("save_part")),
    "save with the copy open": lambda k: (_edit(k), k.go(), k.do("save_part")),
    "save as": lambda k: k.do("save_part", path=str(k.ws / "Out.oswasm")),
    "save as elsewhere": lambda k: k.do("save_part", path=str(k.ws / "sub" / "Out.oswasm")),
    "save the copy as": lambda k: (_edit(k), k.do("save_part", path=str(k.ws / "Mine.oswprt")), k.do("close_document")),
    "rename": lambda k: k.do("files_rename", root="local", key="ws/Block.oswprt", name="Brick.oswprt"),
    "rename with the copy open": lambda k: (_edit(k), k.do("files_rename", root="local", key="ws/Other.oswprt", name="Brick.oswprt")),
    "move": lambda k: (k.do("files_mkdir", root="local", parent="ws", name="sub"),
                       k.do("files_move", root="local", key="ws/Block.oswprt", to_root="local", to_key="ws/sub")),
    "undo": lambda k: (_step(k), k.do("undo")),
    "redo": lambda k: (_step(k), k.do("undo"), k.do("redo")),
    "recover": _recover,
    "recover and close a tab": lambda k: (_recover(k), _edit(k), k.do("close_document")),
    "recover and save": lambda k: (_recover(k), k.do("save_part")),
    "replace another": lambda k: k.do("replace_component", name="Block-1", source=str(k.other)),
    "insert another": lambda k: k.do("insert_component", source=str(k.other)),
    "insert into another": _into_another,
    "delete another": lambda k: (k.do("delete_component", name="Block-1"), k.do("undo")),
    "pattern": lambda k: k.do("component_pattern", components=[k.top], kind="linear", count=3, spacing=60),
    "mirror": lambda k: k.do("mirror_components", components=[k.top], plane="Right"),
    "suppress": lambda k: (k.do("suppress_component", name=k.top), k.do("suppress_component", name=k.top, suppressed=False)),
    "pack and go": lambda k: k.do("pack_and_go", folder=str(k.ws / "packed")),
    "recover and pack": lambda k: (_recover(k), k.do("pack_and_go", folder=str(k.ws / "packed"))),
    "hole series": lambda k: k.do("hole_series", position=[0, 5, -5], direction=[1, 0, 0], diameters=[2]),
    "edit part": lambda k: (_edit(k), k.do("return_to_assembly")),
    "open part": lambda k: k.do("open_component", component=k.top),
    "recover and open part": lambda k: (_recover(k), k.do("open_component", component=k.top)),
    "batch": lambda k: k.do("batch", commands=[{"name": "edit_in_context", "args": {"component": k.top if not k.depth else "Block-1"}},
                                               {"name": "return_to_assembly", "args": {}},
                                               {"name": "move_component", "args": {"name": "Block-1", "position": [80, 0, 0]}}]),
    "a batch that fails": lambda k: k.do("batch", commands=[
        {"name": "edit_in_context", "args": {"component": k.top if not k.depth else "Block-1"}}, {"name": "delete_feature", "args": {"name": "nothing"}}]),
    "job": _job,
    "autosave": lambda k: recovery.save_now(S.APP),
    "list": lambda k: (k.do("list_documents"), k.do("get_model"), k.do("assembly_bom")),
}
REFUSED = ("outside the agent workspace", "is a subassembly", "select a part component", "'nothing'", "no feature", "not been allowed")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("act", ["agent", "ui"])
@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("case", ["outside", "share", "left out"])
def test_a_part_that_was_not_read_stays_as_the_assembly_has_it(tmp_path, monkeypatch, share, case, depth, act, route):  # noqa: F811
    recovery.clean_exit()
    recovery._state["stop"].clear()
    k = Kit(tmp_path, monkeypatch, share, case, depth, act)
    done = False
    for step in (ROUTES[route], *[ROUTES[r] for r in ("undo", "redo", "save")], _close_the_parts):  # (what a step left behind shows later)
        try:
            step(k)
            done = True
        except S.CommandError as exc:
            assert any(x in str(exc) for x in REFUSED), str(exc)
        k.go()
        assert not k.looked and not share.touched, f"{step}: {k.looked} {share.touched}"
        assert not k.noted()
        assert k.shown() == pytest.approx(COPY) if route != "hole series" else k.shown() <= COPY + 1e-6
    recovery.clean_exit()
    k.looked.clear()
    held = [*(p.read_text(encoding="utf-8") for p in k.ws.rglob("*.osw*")), *(json.dumps(d.to_dict()) for d in S.APP.documents.values())]
    assert done and not any(MARK in text for text in held)


def _close_the_parts(k: Kit) -> None:
    for n in [n for n, d in S.APP.documents.items() if getattr(d, "kind", "part") == "part"]:
        k.do("close_document", name=n)


def test_the_table_sees_a_look_at_the_file(tmp_path, monkeypatch, share):  # noqa: F811
    """What it leaves out is only following links, however the disk is asked."""
    k = Kit(tmp_path, monkeypatch, share, "outside", 0, "ui")

    def resolve(self, strict=False, _real=Path.resolve):  # (as in Python 3.12, whichever this is)
        got = _real(self, strict)
        got.stat()
        return got
    resolve.__code__ = resolve.__code__.replace(co_filename=min(LIBRARY))
    monkeypatch.setattr(Path, "resolve", resolve)
    k.far.resolve()
    os.path.realpath(k.far)
    assert k.looked == []
    for look in (k.far.exists, k.far.is_file, k.far.stat, lambda: os.stat(k.far), lambda: os.path.exists(k.far),
                 lambda: os.access(k.far, os.R_OK), lambda: sources.same_place(k.far, k.path)):
        k.looked.clear()
        look()
        assert k.looked


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("after", [None, "undo", "redo", "save as", "recover"])
def test_a_file_that_comes_to_where_a_part_was_not_read(tmp_path, monkeypatch, share, depth, after):  # noqa: F811
    k = Kit(tmp_path, monkeypatch, share, "outside", depth, "ui", there=False)
    if after:
        ROUTES[after](k)
    k.do("files_rename", root="local", key="else/Far.oswprt", name="Near.oswprt")
    k.do("files_move", root="local", key="else/Near.oswprt", to_root="local", to_key="far")
    k.do("files_rename", root="local", key="far/Near.oswprt", name="Far.oswprt")
    k.go()
    assert k.far.is_file() and k.shown() == pytest.approx(COPY) and not k.noted()


# ---------------------------------------------------------------------------------- a source has no grant of its own


@pytest.mark.parametrize("made", ["source", "component", "loaded", "nested", "copied", "changed file", "changed folder"])
def test_a_source_made_any_way_is_not_read(tmp_path, made):
    far = _file(tmp_path / "Far.oswprt", 20)
    copy = {**json.loads(far.read_text(encoding="utf-8")), "name": "the copy"}
    asm = AssemblyDocument("A")
    asm.path = str(tmp_path / "A.oswasm")
    d = {"format": "openswx-assembly", "version": 1, "name": "A", "mates": [],
         "components": [{"name": "Far-1", "part": copy, "x": [0.0] * 6, "file": str(far), "granted": sources.path_key(far)}]}
    if made in ("loaded", "nested"):
        asm.load_dict(d if made == "loaded" else {**d, "components": [{"name": "S-1", "part": d, "x": [0.0] * 6}]})
        s = (asm if made == "loaded" else asm.components[0].doc({})).components[0].source
    elif made == "component":
        c = Component("Far-1", copy, None, [0.0] * 6, True)
        c.file, s = str(far), c.source
        asm.components.append(c)
    else:
        s = sources.Source(copy, None, str(far) if made in ("source", "copied") else "Far.oswprt", str(tmp_path / "x"))
        if made == "copied":
            s = sources.copied(s)
        if made.startswith("changed"):
            s.grant()
            assert s.may_be_read()
            s.file, s.base = (str(far), s.base) if made == "changed file" else (s.file, str(tmp_path))
    if s.holder is None:
        s.holder = sources.weakref.ref(asm)
    assert not s.may_be_read()
    sources._reread(s)
    assert s.part["name"] == "the copy"
    s.grant()  # (the control: with one it is read)
    sources._reread(s)
    assert s.part["name"] == "Far"


def test_the_grant_goes_with_the_steps_of_the_assembly(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    ui("component_pattern", components=["Peg-1"], kind="linear", count=2, spacing=60)
    ui("undo")
    ui("redo")
    ui("save_part", path=str(rig.parent / "Copy.oswasm"))
    ui("insert_component", source=str(rig.parent / "parts" / "Peg.oswprt"))
    assert len(S.APP.asm.components) == 5 and all(c.source.may_be_read() for c in S.APP.asm.components)


# ------------------------------------------------------------------------------------- what may be a part's file


def _naming(folder: Path, file: Path) -> Path:
    """The rig's kind of assembly with one component, a 10 mm cube, that names `file`."""
    path = _rig(folder, _file(folder / "P.oswprt", 10))
    d = json.loads(path.read_text(encoding="utf-8"))
    d["components"][0]["file"] = str(file)
    path.write_text(json.dumps(d), encoding="utf-8")
    return path


@pytest.mark.parametrize("name,held", [("notes.txt", "private"), ("notes.oswprt", "private"), ("notes.oswasm", '{"format": "other"}'),
                                       ("part.txt", None)])
def test_only_an_openswx_file_is_packed(tmp_path, name, held):
    path = _naming(tmp_path / "a", tmp_path / name)
    held = held or (tmp_path / "a" / "P.oswprt").read_text(encoding="utf-8")
    (tmp_path / name).write_text(held, encoding="utf-8")
    ui("open_part", path=str(path))
    ui("pack_and_go", folder=str(tmp_path / "out"))
    out = list((tmp_path / "out").iterdir())
    assert held not in [p.read_text(encoding="utf-8") for p in out] and {p.suffix for p in out} <= {".oswasm", ".oswprt"}
    S.APP.documents.clear()
    ui("open_part", path=str(tmp_path / "out" / "Rig.oswasm"))
    assert _total() == pytest.approx(10 ** 3)


def test_edit_part_uses_the_copy_when_the_file_is_of_another_kind(tmp_path):
    far = _file(tmp_path / "Far.oswprt", 20)
    step = far.with_suffix(".step")
    ui("open_part", path=str(far))
    ui("export_file", path=str(step))
    ui("close_document")
    ui("open_part", path=str(_naming(tmp_path / "a", step)))
    got = ui("edit_in_context", component="P-1")
    assert "Far.step was not opened" in got["warning"] and S.APP.doc.body.volume == pytest.approx(10 ** 3)


@pytest.mark.parametrize("step", ["open", "close", "pack", "inserted"])
def test_a_file_that_is_too_large_is_not_read(rig, monkeypatch, step):  # noqa: F811
    from openswx.files import transfer
    block = rig.parent / "parts" / "Block.oswprt"
    if step == "inserted":
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(rig.parent / "ws"))
    else:
        ui("open_part", path=str(rig))
    if step == "close":
        ui("open_part", path=str(block))
    block.write_text(json.dumps({**json.loads(block.read_text(encoding="utf-8")), "properties": {"Note": MARK * 9000}}), encoding="utf-8")
    monkeypatch.setattr(transfer, "MAX_ASSEMBLY_BYTES", 200_000)
    read, real = [], Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: (read.append(self.name), real(self, *a, **kw))[1])
    if step == "open":
        S.APP.documents.clear()
        assert "too large" in ui("open_part", path=str(rig))["warning"]
    elif step == "close":
        ui("close_document", name="Block")
    elif step == "pack":
        ui("pack_and_go", folder=str(rig.parent / "out"))
    else:
        shares.note_file(block)
    assert "Block.oswprt" not in read
    if step == "pack":
        assert MARK not in real(rig.parent / "out" / "Block.oswprt", encoding="utf-8")


@pytest.mark.parametrize("p", [os.devnull, "."])
def test_a_device_or_a_folder_is_not_readable(p):
    assert not shares.readable(p)


def test_an_agent_gets_one_answer_whether_a_file_outside_is_there_or_not(tmp_path, monkeypatch):
    path = _naming(tmp_path / "ws", tmp_path / "Far.oswprt")
    said = []
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
    for there in (False, True):
        S.APP.documents.clear()
        if there:
            _file(tmp_path / "Far.oswprt", 20)
        S.call("open_part", {"path": str(path)}, "agent")
        with pytest.raises(S.CommandError) as err:
            S.call("open_component", {"component": "P-1"}, "agent")
        said.append(str(err.value))
    assert said[0] == said[1] and "outside the agent workspace" in said[0]


# ------------------------------------------------------------------------------- Pack and Go writes over nothing


@pytest.mark.parametrize("newer", [False, True])
def test_packing_into_the_folder_of_the_parts_is_refused(rig, newer):  # noqa: F811
    parts = rig.parent / "parts"
    ui("open_part", path=str(rig))
    if newer:
        d = json.loads((parts / "Block.oswprt").read_text(encoding="utf-8"))
        d["features"][1]["params"]["depth"] = 30
        (parts / "Block.oswprt").write_text(json.dumps(d), encoding="utf-8")
    held = {p.name: p.read_bytes() for p in parts.iterdir()}
    with pytest.raises(S.CommandError, match=r"nothing was packed: Block\.oswprt, Peg\.oswprt.*Choose another folder, or give a prefix or suffix"):
        ui("pack_and_go", folder=str(parts))
    assert {p.name: p.read_bytes() for p in parts.iterdir()} == held
    ui("pack_and_go", folder=str(parts), prefix="X-")
    assert _files(parts) == ["Block.oswprt", "Peg.oswprt", "X-Block.oswprt", "X-Peg.oswprt", "X-Rig.oswasm"]
    assert {n: (parts / n).read_bytes() for n in held} == held


def test_packing_twice_and_over_something_else(rig, tmp_path):  # noqa: F811
    ui("open_part", path=str(rig))
    out = tmp_path / "out"
    first = ui("pack_and_go", folder=str(out))
    assert ui("pack_and_go", folder=str(out)) == first
    (out / "Peg.oswprt").write_text("mine", encoding="utf-8")
    (out / "Block.oswprt").unlink()
    with pytest.raises(S.CommandError, match=r"nothing was packed: Peg\.oswprt in"):
        ui("pack_and_go", folder=str(out))
    assert _files(out) == ["Peg.oswprt", "Rig.oswasm"] and (out / "Peg.oswprt").read_text(encoding="utf-8") == "mine"


# ----------------------------------------------------------------------------------------- one id used twice


def test_components_that_share_an_id_in_the_file_are_told_apart(rig):  # noqa: F811
    d = json.loads(rig.read_text(encoding="utf-8"))
    for c in d["components"]:
        c["id"] = "one"
    d["configurations"] = {"Default": {"suppressed": [], "mate_values": {}}, "Small": {"suppressed": ["Block-2"], "mate_values": {}}}
    rig.write_text(json.dumps(d), encoding="utf-8")
    ui("open_part", path=str(rig))
    asm = S.APP.asm
    assert len({c.id for c in asm.components}) == 3 and asm.components[0].id == "one"
    want = {"Block-1": 10 ** 3, "Block-2": 10 ** 3, "Peg-1": 5 ** 3}

    def volumes():
        return {c.name: round(c.doc(S.APP.documents).body.volume, 6) for c in asm.components}
    ui("add_mate", type="distance", entity1="Block-1/Face1", entity2="Peg-1/Face1", value=3)
    ui("component_pattern", components=["Peg-1"], kind="linear", count=2, spacing=60)
    before = [m["name"] for m in asm.mates], asm.status.get("failing", [])
    ui("undo")
    assert volumes() == want
    ui("redo")
    assert volumes() == {**want, "Peg-2": 5 ** 3} and ([m["name"] for m in asm.mates], asm.status.get("failing", [])) == before
    ui("activate_configuration", name="Small")
    assert volumes() == {k: v for k, v in {**want, "Peg-2": 5 ** 3}.items() if k != "Block-2"}
    ui("undo")
    assert volumes() == {**want, "Peg-2": 5 ** 3}


def test_a_folder_is_followed_once_until_a_document_gets_another_file(tmp_path, monkeypatch):
    """Showing an assembly does not ask the disk again where the parts inside its subassemblies are."""
    far = _file(tmp_path / "Far.oswprt", 20)
    sub = _rig(tmp_path / "s", far, far)
    ui("new_assembly", name="Top")
    ui("insert_component", source=str(sub))
    ui("open_part", path=str(_file(tmp_path / "Other.oswprt", 5)))
    top = next(d for d in S.APP.documents.values() if getattr(d, "kind", "part") == "assembly")
    top._followed()
    asked, real = [], Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (asked.append(self), real(self, *a, **kw))[1])
    for _ in range(3):
        top._followed()
    assert not asked


# ------------------------------------------------------------------- the grant follows the file, not what is put in its place


def _named(folder: Path, monkeypatch) -> Path:
    """An assembly the user has open, outside the agent workspace; its part is in the folder `sub`."""
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(folder))
    ui("files_roots")
    path = _rig(folder / "A", _file(folder / "A" / "sub" / "P.oswprt", 10))
    (folder / "ws").mkdir()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(folder / "ws"))
    ui("open_part", path=str(path))
    return path


@pytest.mark.parametrize("key,name,then", [("A/sub/P.oswprt", "Q.oswprt", "A/sub/Q.oswprt"), ("A/sub", "parts", "A/parts/P.oswprt")])
def test_edit_part_opens_the_file_of_a_renamed_part(tmp_path, monkeypatch, key, name, then):
    _named(tmp_path, monkeypatch)
    ui("files_rename", root="local", key=key, name=name)
    got = ui("edit_in_context", component="P-1")
    assert "warning" not in got and Path(S.APP.doc.path).samefile(tmp_path / then)
    ui("close_document")  # (and it is read again)
    assert S.APP.active_doc.components[0].source.may_be_read()


def test_a_rename_gives_no_grant(tmp_path, monkeypatch):
    _named(tmp_path, monkeypatch)
    s = S.APP.asm.components[0].source
    s.granted = None
    ui("files_rename", root="local", key="A/sub/P.oswprt", name="Q.oswprt")
    assert Path(s.file).name == "Q.oswprt" and not s.may_be_read()


def _link(link: Path, folder: Path) -> None:
    """A link to `folder`, as a junction on Windows (those need no setting)."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(folder), str(link))
    else:
        link.symlink_to(folder, target_is_directory=True)


@pytest.mark.parametrize("then", ["close", "rename", "save as"])
@pytest.mark.parametrize("depth", [0, 1])
def test_a_folder_that_became_a_link_is_not_read(tmp_path, monkeypatch, depth, then):
    ws, far = tmp_path / "ws", _file(tmp_path / "far" / "P.oswprt", 20)
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path))
    ui("files_roots")
    path = _rig(ws, _file(ws / "in" / "sub" / "P.oswprt", 10))
    if depth:
        d = json.loads(path.read_text(encoding="utf-8"))
        d["components"][0]["file"] = str(ws / "in" / "sub" / "P.oswprt")
        path.write_text(json.dumps({**d, "components": [{"name": "S-1", "part": d, "x": [0.0] * 6}]}), encoding="utf-8")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    S.call("open_part", {"path": str(path)}, "agent")
    asm = S.APP.asm
    S.call("open_part", {"path": str(ws / "in" / "sub" / "P.oswprt")}, "agent")
    shares._parts.clear()
    shutil.rmtree(ws / "in" / "sub")
    _link(ws / "in" / "sub", far.parent)
    if then == "rename":
        ui("files_rename", root="local", key="ws/in", name="on")
    elif then == "save as":
        ui("save_part", path=str(ws / "Other.oswprt"))
    ui("close_document")
    assert asm.components[0].doc(S.APP.documents).body.volume == pytest.approx(10 ** 3)
    assert os.path.normcase(far.resolve()) not in shares._parts


@pytest.mark.parametrize("depth", [0, 1])
def test_a_part_reached_through_a_link_is_read_again(tmp_path, depth):
    block = _file(tmp_path / "real" / "P.oswprt", 10)
    _link(tmp_path / "link", block.parent)
    path = _naming(tmp_path / "a", tmp_path / "link" / "P.oswprt")
    if depth:
        d = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**d, "components": [{"name": "S-1", "part": d, "x": [0.0] * 6}]}), encoding="utf-8")
    ui("open_part", path=str(path))
    asm = S.APP.asm
    ui("open_part", path=str(tmp_path / "link" / "P.oswprt"))
    _deeper(30)
    ui("save_part")
    ui("close_document")
    assert asm.components[0].doc(S.APP.documents).body.volume == pytest.approx(10 * 10 * 30)


@pytest.mark.parametrize("late", ["Rig.oswasm", "Block.oswprt", "Peg.oswprt"])
def test_a_file_that_appears_while_packing_is_not_replaced(rig, tmp_path, monkeypatch, late):  # noqa: F811
    ui("open_part", path=str(rig))
    out, real = tmp_path / "out", Path.mkdir

    def mkdir(self, *a, **kw):  # (the folder is made after the check, before the first file)
        real(self, *a, **kw)
        if self == out:
            (out / late).write_text("mine", encoding="utf-8")
    monkeypatch.setattr(Path, "mkdir", mkdir)
    with pytest.raises(S.CommandError, match=rf"nothing was packed: {late} in .*Choose another folder, or give a prefix or suffix"):
        ui("pack_and_go", folder=str(out))
    assert _files(out) == [late] and (out / late).read_text(encoding="utf-8") == "mine"


def test_a_part_shows_its_file_again_once_its_document_is_saved_elsewhere(rig):  # noqa: F811
    parts = rig.parent / "parts"
    ui("open_part", path=str(rig))
    ui("open_part", path=str(parts / "Block.oswprt"))
    _deeper(30)
    ui("save_part")
    _deeper(50)
    ui("save_part", path=str(parts / "Other.oswprt"))
    ui("activate_document", name="Rig")
    assert _total() == pytest.approx(2 * 10 * 10 * 30 + 5 ** 3)
