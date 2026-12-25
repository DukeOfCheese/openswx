"""Paths stored inside a document: a network share is only looked at when the document is on it or the user has used it
here before, and a path the user gives always works. No test reaches a network: `share` stands in for one."""

import builtins
import io
import json
import os
from pathlib import Path

import pytest

from core_helpers import *  # noqa: F401,F403
from core_helpers import _sw_package
from test_open_feedback import IDENTITY, NS, _good_part

from openswx.system import shareask, shares

HOST = "//nowhere.invalid/parts"
OTHER = "//other.invalid/lib"


class Share:
    """Folders on this computer that answer for HOST and OTHER; `touched` lists every path on a share that the disk was asked about."""

    def __init__(self, folder: Path, other: Path):
        self.folder, self.other, self.touched = folder, other, []

    def real(self, p):
        s = os.fspath(p).replace("\\", "/")
        if not s.startswith(("//", "/??/")):
            return None
        self.touched.append(s)
        for host, folder in ((HOST, self.folder), (OTHER, self.other)):
            if s.lower().startswith(host + "/"):
                return os.path.join(folder, s[len(host) + 1:])
        return os.path.join(self.folder, "no such file")


@pytest.fixture
def share(tmp_path, monkeypatch):
    folder = tmp_path / "server"
    folder.mkdir()
    (tmp_path / "other").mkdir()
    s = Share(folder, tmp_path / "other")

    def through(owner, name, own_path=False, paths=1):
        real = getattr(owner, name)

        def call(*a, **kw):
            there = [s.real(p) if isinstance(p, (str, Path)) else None for p in a[:paths]]
            if not any(there):
                return real(*a, **kw)
            if name in ("resolve", "realpath"):  # (it has no links)
                return a[0] if name == "resolve" else os.path.normpath(a[0])
            return real(*[p if t is None else Path(t) if own_path else t for p, t in zip(a, there)], *a[paths:], **kw)
        monkeypatch.setattr(owner, name, call)
    for name in ("exists", "is_file", "is_dir", "is_symlink", "resolve", "read_text", "read_bytes", "stat", "lstat", "open", "iterdir", "glob",
                 "rglob", "mkdir", "samefile"):
        through(Path, name, own_path=True, paths=2 if name == "samefile" else 1)
    for name in ("exists", "lexists", "isfile", "isdir", "islink", "getmtime", "getsize", "realpath", "samefile"):
        through(os.path, name, paths=2 if name == "samefile" else 1)
    for name in ("stat", "lstat", "access", "listdir", "scandir", "readlink", "mkdir", "remove", "unlink", "replace", "rename"):
        through(os, name, paths=2 if name in ("replace", "rename") else 1)
    through(io, "open")
    through(builtins, "open")
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    new_session(monkeypatch)
    return s


def new_session(monkeypatch) -> None:
    """What openswx knows about shares after a start: only what is on disk."""
    for owner, name, empty in ((shares, "_seen", set), (shares, "_always", set), (shares, "_forgotten", set),
                               (shares, "_dropped", set), (shareask, "_open", dict), (shareask, "_approved", dict),
                               (shareask, "_refused", dict), (shareask, "_once", dict),
                               (shareask, "_paths_ok", set), (shareask, "_paths_no", dict)):
        monkeypatch.setattr(owner, name, empty())
    S.APP.documents.clear()
    S.APP.active = None


def _tree(folder: Path, stored: str, name: str = "asm") -> str:
    """An .sldasm with one component whose stored path is `stored`."""
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><swSolidWorks xmlns="{NS}"><swHeader>'
           f'<swFile id="3" swDocType="ASSEMBLY" swPath="D:\\elsewhere\\{name}.SLDASM"/>'
           f'<swFile id="6" swDocType="PART" swPath="{stored}"/></swHeader><swModelList>'
           '<swModel id="5" swName="cyl" swConfigurationId="0" swFileRef="6"/>'
           f'<swModel id="2" swName="{name}" swFileRef="3"><swReference id="4" swName="cyl" swReferenceNumber="1" '
           f'swComponentName="cyl" swModelRef="5" swConfigurationId="0" swTransform="{IDENTITY}"/></swModel>'
           '</swModelList></swSolidWorks>')
    f = folder / f"{name}.SLDASM"
    f.write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": xml.encode()}))
    return str(f)


def _block(side: float) -> None:
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, side)


def _saved_block(path: Path, side: float) -> dict:
    """A cube with edges of `side` mm saved to `path`; its content."""
    S.new_part(path.stem)
    _block(side)
    S.save_part(str(path))
    S.close_document(S.APP.active)
    return json.loads(path.read_text(encoding="utf-8"))


def _oswasm(folder: Path, file: str, part: dict) -> str:
    f = folder / "kit.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "kit", "mates": [], "components": [
        {"name": "Block-1", "part": part, "x": [0.0] * 6, "fixed": True, "file": file}]}), encoding="utf-8")
    return str(f)


def _open_without(path) -> dict:
    """The user opens `path`, is asked about the shares it names, and has them left out."""
    asked = S.call("open_part", {"path": str(path)}, "ui")
    assert asked["needs"] == "network_shares"
    return S.call("open_part", {"path": str(path), "network_shares": {s["share"]: "skip" for s in asked["shares"]}}, "ui")


def _component_volume() -> float:
    return S.APP.asm.components[0].doc(S.APP.documents).body.volume


@pytest.mark.parametrize("path,expected", [
    ("//Host/Share/a.sldprt", r"\\host\share"), (r"\\Host\Share\a.sldprt", r"\\host\share"),
    (r"\/host\share/a", r"\\host\share"), (r"/\host/share", r"\\host\share"),
    (r"\\?\UNC\host\share\a", shares.DEVICE), (r"\\.\C:\a", shares.DEVICE), ("//?/C:/a", shares.DEVICE),
    (r"\\?\C:\a\b.sldprt", None), (r"\\?\z:\a", None), (r"\\?\C:a", shares.DEVICE), (r"\\?\CC:\a", shares.DEVICE),
    (r"\\?\C:", shares.DEVICE), (r"\\?\Volume{0}\a", shares.DEVICE), (r"\\?\GLOBALROOT\C:\a", shares.DEVICE),
    (r"\??\UNC\host\share\a", shares.DEVICE), (r"\\host", shares.DEVICE), (r"\\\host\share\a", shares.DEVICE),
    (r"\\host\..\a", shares.DEVICE),
    (r"C:\a\b.sldprt", None), ("C:/a//b", None), ("Z:/on/a/mapped/drive", None), ("/home/a", None), ("a/b", None),
    ("../b", None), ("", None)])
def test_the_share_a_path_is_on(path, expected):
    assert shares.share_of(path) == expected


@pytest.mark.parametrize("stored", [
    r"\\nowhere.invalid\parts\cyl.SLDPRT", "//nowhere.invalid/parts/cyl.SLDPRT", r"\/nowhere.invalid\parts/cyl.SLDPRT",
    r"\\?\UNC\nowhere.invalid\parts\cyl.SLDPRT", r"\\.\UNC\nowhere.invalid\parts\cyl.SLDPRT",
    r"\??\UNC\nowhere.invalid\parts\cyl.SLDPRT"])
def test_a_solidworks_assembly_on_a_local_disk_does_not_look_on_a_share(tmp_path, share, stored):
    _good_part(share.folder)
    local = tmp_path / "local"
    local.mkdir()
    path = _tree(local, stored)
    with pytest.raises(S.CommandError) as err:
        S.call("open_part", {"path": path}, "ui") if "UNC" in stored else _open_without(path)
    assert share.touched == []
    assert "cyl-1: file not found" in str(err.value)
    assert ("network share" if "UNC" not in stored else "device path") in str(err.value)
    _good_part(local)  # the part beside the assembly is found by its name, as before
    r = S.call("open_part", {"path": path}, "ui")
    assert [c["name"] for c in r["model"]["components"]] == ["cyl-1"] and share.touched == []


def test_a_solidworks_assembly_on_a_share_finds_parts_on_the_same_share_only(tmp_path):
    from openswx.exchange import sldprt
    seen = []

    class Looked(Exception):
        pass

    def is_file(self):
        seen.append(str(self).replace("\\", "/"))
        raise Looked
    with pytest.MonkeyPatch.context() as m:
        m.setattr(Path, "is_file", is_file)
        m.setattr(Path, "resolve", lambda self: self)
        with pytest.raises(Looked):
            sldprt._find_component("//Nowhere.invalid/Parts/lib/cyl.SLDPRT", Path(HOST + "/kits/asm.SLDASM"))
        with pytest.raises(Looked):  # another share of that server: only the name beside the assembly
            sldprt._find_component("//nowhere.invalid/other/cyl.SLDPRT", Path(HOST + "/kits/asm.SLDASM"))
    assert seen == ["//Nowhere.invalid/Parts/lib/cyl.SLDPRT", HOST + "/kits/cyl.SLDPRT"]


def test_an_assembly_does_not_look_on_a_share_the_user_never_used(tmp_path, share):
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(share.folder / "Block.oswprt", 20)
    path = _oswasm(tmp_path, HOST + "/Block.oswprt", part)
    r = _open_without(path)
    assert r["missing_files"] == ["Block-1"] and "network share" in r["warning"]
    assert _component_volume() == pytest.approx(10 ** 3)  # the copy kept in the assembly
    assert S.call("open_component", {"component": "Block-1"}, "ui")["needs"] == "network_shares"
    r = S.call("open_component", {"component": "Block-1", "network_shares": {r"\\nowhere.invalid\parts": "skip"}}, "ui")
    assert "network share" in r["warning"]
    from openswx.core.assembly import referenced_files
    assert referenced_files(path) == []
    S.APP.active = "kit"
    S.call("pack_and_go", {"folder": str(tmp_path / "packed")}, "ui")
    saved = S.call("save_part", {"path": str(tmp_path / "again.oswasm")}, "ui")["saved"]
    assert share.touched == []
    kept = json.loads(Path(saved).read_text(encoding="utf-8"))["components"][0]["file"]
    assert os.name != "nt" or kept.replace("\\", "/") == HOST + "/Block.oswprt"  # the reference itself is not lost


@pytest.mark.skipif(os.name != "nt", reason="only Windows has paths on a share: elsewhere //host/x is saved as /host/x")
def test_an_assembly_the_user_made_with_parts_on_a_share_opens_again(tmp_path, share):
    """The user inserts a part from a share into an assembly on this computer: the share is remembered, so the
    assembly finds the part there in a later session too."""
    _saved_block(share.folder / "Block.oswprt", 10)
    S.new_assembly("Kit")
    S.call("insert_component", {"source": HOST + "/Block.oswprt"}, "ui")
    path = S.call("save_part", {"path": str(tmp_path / "Kit.oswasm")}, "ui")["saved"]
    S.APP.documents.clear()
    shares._seen.clear()  # (a new session: only what is on disk)
    _saved_block(share.folder / "Block.oswprt", 20)
    r = S.call("open_part", {"path": path}, "ui")
    assert "missing_files" not in r
    assert _component_volume() == pytest.approx(20 ** 3)  # the part as it is on the share now


@pytest.mark.parametrize("how", ["opened", "recent", "saved"])
def test_a_share_the_user_used_is_known(tmp_path, share, how, monkeypatch):
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(share.folder / "Block.oswprt", 20)
    if how == "opened":
        S.call("open_part", {"path": HOST + "/Block.oswprt"}, "ui")
        S.APP.documents.clear()
    elif how == "saved":
        monkeypatch.setattr(S._TL, "origin", "ui", raising=False)
        shares.remember(HOST + "/Other.oswprt")  # (what save_part does with the path it wrote)
    else:  # from before shares were remembered: the list of recent files
        (tmp_path / "home").mkdir(exist_ok=True)
        (tmp_path / "home" / "recent.json").write_text(json.dumps([{"path": HOST + "/a.oswprt", "opened_at": 1}]))
    r = S.call("open_part", {"path": _oswasm(tmp_path, HOST + "/Block.oswprt", part)}, "ui")
    assert "missing_files" not in r and _component_volume() == pytest.approx(20 ** 3)


def test_a_drawing_does_not_open_a_model_on_a_share_the_user_never_used(tmp_path, share):
    _saved_block(share.folder / "Block.oswprt", 20)
    d = tmp_path / "d.oswdrw"
    d.write_text(json.dumps({"format": "openswx-drawing", "version": 1, "model": HOST + "/Block.oswprt", "drawing": {}}))
    with pytest.raises(S.CommandError, match="network share"):
        _open_without(d)
    from openswx.exchange.sw_drawing import find_model
    assert find_model(str(tmp_path / "d.SLDDRW"), [HOST + "/Block.SLDPRT"]) is None
    assert share.touched == []


def test_an_inserted_part_on_a_share(tmp_path, share):
    """Insert Part keeps the path of the file in the document: one the user gave works, one that came in a
    document from elsewhere is not looked at."""
    _saved_block(share.folder / "Block.oswprt", 10)
    S.new_part("Theirs")
    theirs = S.APP.doc.to_dict()
    S.new_part("Mine")
    S.call("insert_part", {"path": HOST + "/Block.oswprt"}, "ui")
    assert S.APP.doc.body.volume == pytest.approx(10 ** 3)
    theirs["features"] = json.loads(json.dumps(S.APP.doc.to_dict()["features"]))
    for f in theirs["features"]:
        if f["type"] == "insert_part":
            f["params"]["path"] = "//elsewhere.invalid/parts/Block.oswprt"
    (tmp_path / "Theirs.oswprt").write_text(json.dumps(theirs), encoding="utf-8")
    share.touched.clear()
    _open_without(tmp_path / "Theirs.oswprt")
    state = [v for v in S.APP.doc.state.values() if v.get("status") == "error"]
    assert "network share" in json.dumps(state) and share.touched == []


@pytest.mark.parametrize("command", ["insert_part", "mirror_part", "edit_feature", "redefine_feature"])
def test_a_share_is_remembered_once_the_command_went_through(tmp_path, share, command):
    _saved_block(share.folder / "Block.oswprt", 10)
    _saved_block(tmp_path / "near.oswprt", 2)
    S.new_part("Mine")
    near = S.call("insert_part", {"path": str(tmp_path / "near.oswprt")}, "ui")["feature"]

    def run(path):
        args = {"path": path}
        if command == "edit_feature":
            args = {"name": near, "params": args}
        elif command == "redefine_feature":
            args = {"name": near, "command_name": "insert_part", "args": args}
        return S.call(command, args, "ui")
    with pytest.raises(S.CommandError, match="not found"):  # (it was looked at: the user gave it)
        run(HOST + "/missing.oswprt")
    assert share.touched and not shares.path().exists() and not shares.may_read(HOST + "/Block.oswprt")
    run(HOST + "/Block.oswprt")
    assert shares.may_read(HOST + "/Block.oswprt") and shares.path().exists()


@pytest.mark.parametrize("params", [{"position": [1, 0, 0]}, {"path": HOST + "/Block.oswprt", "position": [1, 0, 0]}])
def test_editing_an_inserted_part_from_elsewhere_does_not_allow_its_share(tmp_path, share, params):
    """The path was in the document already: the user did not give it."""
    _saved_block(share.folder / "Block.oswprt", 10)
    _saved_block(tmp_path / "near.oswprt", 2)
    S.new_part("Theirs")
    name = S.call("insert_part", {"path": str(tmp_path / "near.oswprt")}, "ui")["feature"]
    d = json.loads(json.dumps(S.APP.doc.to_dict()))
    d["features"][-1]["params"]["path"] = HOST + "/Block.oswprt"
    (tmp_path / "Theirs.oswprt").write_text(json.dumps(d), encoding="utf-8")
    share.touched.clear()
    _open_without(tmp_path / "Theirs.oswprt")
    with pytest.raises(S.CommandError, match="network share"):
        S.call("edit_feature", {"name": name, "params": params}, "ui")
    assert share.touched == [] and not shares.path().exists()


def test_finding_the_top_assemblies_does_not_look_on_a_share(tmp_path, share, monkeypatch):
    """What a move or copy to the Cloud asks first: which of the assemblies are used by another."""
    from openswx.files import transfer
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    asm = Path(_oswasm(tmp_path, HOST + "/sub.oswasm", part)).resolve()
    top = tmp_path.resolve() / "top.oswasm"
    top.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "top", "mates": [], "components": [
        {"name": "kit-1", "part": {}, "x": [0.0] * 6, "fixed": True, "file": "kit.oswasm"}]}), encoding="utf-8")
    share.touched.clear()
    for within in (None, tmp_path.resolve()):
        assert transfer.assembly_tops([asm, top], within) == [top]  # (kit.oswasm goes with it)
    assert share.touched == []
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)
    shares.remember(HOST + "/any.oswprt")
    share.touched.clear()
    assert transfer.assembly_tops([asm, top]) == [top] and share.touched  # (a share the user used is looked at)


@pytest.mark.skipif(os.name != "nt", reason="only Windows has the long form of a path")
@pytest.mark.parametrize("who", ["ui", "agent"])
def test_the_long_form_of_a_local_path_is_the_ordinary_path(tmp_path, monkeypatch, who):
    """What some programs write for a file on a local disk; also with an agent's workspace set."""
    from openswx.exchange import sldprt
    from openswx.exchange.sw_drawing import find_model
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path))
    lib = tmp_path / "lib"
    lib.mkdir()
    old = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(lib / "Block.oswprt", 20)
    (tmp_path / "Block.oswprt").unlink()
    long = "\\\\?\\" + str(lib / "Block.oswprt")
    assert sldprt._find_component(long, tmp_path / "a.SLDASM", tmp_path.resolve()) == (str(lib / "Block.oswprt"), None)
    assert find_model(str(tmp_path / "d.SLDDRW"), [long], tmp_path.resolve()) == lib / "Block.oswprt"
    r = S.call("open_part", {"path": _oswasm(tmp_path, long, old)}, who)
    assert "missing_files" not in r and _component_volume() == pytest.approx(20 ** 3)
    (tmp_path / "d.oswdrw").write_text(json.dumps({"format": "openswx-drawing", "version": 1, "model": long, "drawing": {}}))
    assert S.call("open_part", {"path": str(tmp_path / "d.oswdrw")}, who)["open_drawing"]
    S.new_part("Host")
    d = S.APP.doc.to_dict()
    d["features"].append({"id": "x1", "name": "Insert Part1", "type": "insert_part", "suppressed": False,
                          "params": {"path": long, "op": "add", "merge": False}})
    (tmp_path / "Host.oswprt").write_text(json.dumps(d), encoding="utf-8")
    S.APP.documents.clear()
    S.call("open_part", {"path": str(tmp_path / "Host.oswprt")}, who)
    assert S.APP.doc.body.volume == pytest.approx(20 ** 3)


# ------------------------------------------------------------- a path an agent with a workspace names


def _agent_calls(path):
    """The commands that take a file from an agent, given `path`."""
    return [("open_part", {"path": path}), ("export_file", {"path": path, "format": "step"}),
            ("edit_feature", {"name": "Insert Part1", "params": {"path": path}}),
            ("insert_library_feature", {"name": path + ".oswlib"}), ("insert_part", {"path": path}),
            ("compare_documents", {"a": path, "b": path}),
            ("batch", {"commands": [{"name": "open_part", "args": {"path": path}}]})]


@pytest.mark.parametrize("path", [HOST + "/x.oswprt", "//nowhere.invalid",
                                  pytest.param(HOST.replace("/", "\\") + "\\x.oswprt", marks=pytest.mark.skipif(
                                      os.name != "nt", reason="elsewhere this is a file's name in the workspace")),
                                  "//?/UNC/nowhere.invalid/parts/x.oswprt", "\\\\.\\pipe\\x", "\\??\\UNC\\nowhere.invalid\\parts\\x"])
def test_an_agent_in_a_workspace_does_not_look_on_a_share(tmp_path, share, monkeypatch, path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _saved_block(ws / "in.oswprt", 3)
    S.new_part("Host")
    _block(1)
    assert S.call("insert_part", {"path": str(ws / "in.oswprt"), "merge": False}, "ui")["feature"] == "Insert Part1"
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    for name, args in _agent_calls(path):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            S.call(name, args, "agent")
        assert share.touched == [], name
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S._TL.origin = "agent"
        S.confine("open_part", path)
    assert share.touched == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows has paths on a share: elsewhere //host/x is /host/x")
def test_a_workspace_that_is_on_a_share_works(tmp_path, share, monkeypatch):
    _saved_block(share.folder / "a.oswprt", 3)
    monkeypatch.setenv("OPENSWX_WORKSPACE", HOST)
    for path in (HOST + "/a.oswprt", HOST.upper().replace("/", "\\") + "\\a.oswprt", "a.oswprt"):
        S._check_workspace("open_part", {"path": path})
    S.confine("open_part", HOST + "/a.oswprt")
    share.touched.clear()
    for path in ("//elsewhere.invalid/parts/a.oswprt", "//nowhere.invalid/other/a.oswprt"):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            S._check_workspace("open_part", {"path": path})
    assert all(t.lower().startswith(HOST) for t in share.touched)
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S._check_workspace("open_part", {"path": str(tmp_path / "a.oswprt")})
