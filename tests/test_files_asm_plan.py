"""Gathering a local assembly for a move into the Cloud, and its layout (openswx/files/asmplan.py): every distinct file
and embedded copy once, however it is named; bottom-up order; cloud folders that keep the local layout; an agent's
move never reading outside its workspace; and the refusals (cycles, nesting, size, duplicate names, newer files)."""
# ruff: noqa: F811 (the `server` fixture is imported, then asked for by name)


from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx.core.assembly import FORMAT as ASSEMBLY  # noqa: E402
from openswx.core.document import DocumentError, PartDocument  # noqa: E402
from openswx.exchange import migrate  # noqa: E402
from openswx.files import asmplan as P  # noqa: E402
from openswx.files import transfer  # noqa: E402
from openswx.files.asmplan import Top  # noqa: E402
from openswx.system import shares  # noqa: E402
from test_collab_doc import SERVER  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home for every test)
from test_files_transfer import events, server  # noqa: E402, F401 (the fake collaboration server)


# ------------------------------------------------------------------------------------------------- helpers


def part_dict(name: str, depth: float = 10.0) -> dict:
    d = PartDocument(name).to_dict()
    d["features"] = [{"id": f"f-{name}", "name": "Boss", "type": "extrude", "params": {"depth": depth},
                      "suppressed": False}]
    return d


def part_file(path: Path, depth: float = 10.0) -> Path:
    """A real .oswprt at `path` (its content differs with `depth`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(part_dict(path.stem, depth)), encoding="utf-8")
    return path


def asm_dict(name: str, components: list[dict]) -> dict:
    return {"format": ASSEMBLY, "version": 1, "name": name, "mate_counter": 0, "components": components,
            "mates": [], "features": []}


def comp(name: str, file=None, copy: dict | None = None, **kw) -> dict:
    """A component as a saved assembly holds it: its `file` (when given) and its embedded copy."""
    c = {"name": name, "part": copy if copy is not None else part_dict(name), "link": None, "x": [0.0] * 6,
         "fixed": False, **kw}
    if file is not None:
        c["file"] = file
    return c


def asm_file(path: Path, components: list[dict]) -> Path:
    """A real .oswasm at `path` with `components`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asm_dict(path.stem, components)), encoding="utf-8")
    return path


def put_in(asm: Path, *files) -> Path:
    """The user put `files` (none given: all that it and its subassemblies name) into the assembly file `asm` on this computer."""
    for f in files or [asm.parent / c["file"] for c in load(asm)["components"] if c.get("file")]:
        shares.keep_inserted([shares.component_key(shares.of_file(asm), (), Path(f).resolve())])
        if not files and Path(f).suffix == ".oswasm":
            put_in(Path(f))
    return asm


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def folder_link(link: Path, target: Path) -> None:
    """A link to a folder (a symlink, else a junction on Windows), or skip."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        import _winapi
        try:
            _winapi.CreateJunction(str(target), str(link))
            return
        except OSError:
            pass
    pytest.skip("folder links cannot be made here")


def key(p: Path) -> str:
    return "file:" + os.path.normcase(str(p.resolve()))


def gather(tops, root: Path, within=None, roots=None) -> P.Plan:
    tops = [Top(t, t) if isinstance(t, Path) else t for t in tops]
    return P.gather(tops, roots=roots or [root], within=within)


def by_name(plan: P.Plan) -> dict[str, P.Source]:
    return {s.name: s for s in plan.sources.values()}


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "Docs"
    r.mkdir()
    return r.resolve()


# ------------------------------------------------------------------------------------------------- gathering


def test_each_file_and_copy_is_one_source(root):
    base = part_file(root / "Base.oswprt")
    bolt = part_dict("Bolt", 3.0)  # (imported: no file)
    wrist = asm_file(root / "Wrist.oswasm", [comp("base", "Base.oswprt", load(base))])
    robot = asm_file(root / "Robot.oswasm", [
        comp("wrist", "Wrist.oswasm", load(wrist)),
        comp("base", "Base.oswprt", load(base)),
        comp("bolt-1", copy=bolt),
        comp("bolt-2", copy=bolt),
        comp("base-2", copy=part_dict("whatever"), derived={"seed": "base", "pattern": "p1"}),
    ])
    plan = gather([robot], root)
    assert plan.tops == [key(robot)]
    assert len(plan.sources) == 4
    assert len([k for k in plan.sources if k not in plan.tops]) == 3  # (Wrist, Base, the imported Bolt)
    s = by_name(plan)
    bolt_key = s["Bolt"].key
    assert bolt_key.startswith("copy:")
    assert s["Robot"].uses == [key(wrist), key(base), bolt_key, bolt_key, key(base)]  # (the instance: its seed's)
    assert s["Wrist"].uses == [key(base)]
    assert s["Robot"].holder is None and s["Wrist"].holder == key(robot) and s["Bolt"].holder == key(robot)
    assert s["Base"].holder == key(wrist)  # (where it was first found)
    assert s["Base"].kind == "part" and s["Wrist"].kind == "assembly"


def test_one_file_named_two_ways_is_one_source(root):
    part = part_file(root / "parts" / "P.oswprt")
    folder_link(root / "alias", root / "parts")
    copy = load(part)
    comps = [comp("relative", "parts/P.oswprt", copy), comp("absolute", str(part), copy),
             comp("through-a-link", "alias/P.oswprt", copy), comp("dotted", "./parts/../parts/P.oswprt", copy)]
    if os.name == "nt":
        comps.append(comp("upper-case", "PARTS/P.OSWPRT", copy))
    top = asm_file(root / "A.oswasm", comps)
    plan = gather([top], root)
    assert len(plan.sources) == 2
    a = plan.sources[key(top)]
    assert set(a.uses) == {key(part)} and len(a.uses) == len(comps)
    assert plan.sources[key(part)].origin == "file"
    assert [s.path for s in plan.leaving()] == [part.resolve(), top.resolve()]  # (once: it is trashed once)


def test_origins(root, tmp_path):
    inside = part_file(root / "In.oswprt")
    outside = part_file(tmp_path / "elsewhere" / "Out.oswprt")
    (root / "x.step").write_text("ISO-10303-21;", encoding="utf-8")
    (root / "Bad.oswprt").write_text("{not json", encoding="utf-8")
    top = asm_file(root / "A.oswasm", [
        comp("in", "In.oswprt", load(inside)),
        comp("out", str(outside), load(outside)),
        comp("gone", "Gone.oswprt", part_dict("Gone")),
        comp("imported", copy=part_dict("Imported")),
        comp("step", "x.step", part_dict("x")),
        comp("bad", "Bad.oswprt", part_dict("Bad")),
    ])
    s = by_name(gather([top], root))
    assert (s["In"].origin, s["In"].why, s["In"].sha) == ("file", None, transfer._sha_file(inside))
    assert (s["Out"].origin, s["Out"].why, s["Out"].sha) == ("outside", None, transfer._sha_file(outside))
    assert (s["Gone"].origin, s["Gone"].why, s["Gone"].sha) == ("copy", P.WHY_GONE, None)
    assert s["Gone"].key == key(root / "Gone.oswprt") and s["Gone"].path == (root / "Gone.oswprt").resolve()
    assert s["Imported"].key.startswith("copy:") and s["Imported"].path is None
    assert (s["Imported"].origin, s["Imported"].why) == ("copy", P.WHY_IMPORTED)
    assert (s["x"].origin, s["x"].why, s["x"].key) == ("copy", P.WHY_NOT_OPENSWX, key(root / "x.step"))
    assert (s["Bad"].origin, s["Bad"].why, s["Bad"].key) == ("copy", P.WHY_UNREADABLE, key(root / "Bad.oswprt"))
    assert s["Bad"].data["features"][0]["params"] == {"depth": 10.0}  # (its copy)
    assert s["A"].origin == "file" and s["A"].sha == transfer._sha_file(top)
    plan = gather([top], root)
    assert [x.name for x in plan.leaving()] == ["In", "A"]  # (only files in a Local root leave)


def test_an_embedded_subassembly_resolves_its_parts_from_its_own_folder(root):
    part_file(root / "Arm.oswprt", 1.0)  # (the holder's folder: not the one the gone subassembly was in)
    arm = part_file(root / "sub" / "Arm.oswprt", 2.0)
    wrist = asm_dict("Wrist", [comp("arm", "Arm.oswprt", load(arm))])
    grip = asm_dict("Grip", [comp("arm", "Arm.oswprt", part_dict("Arm", 1.0))])
    top = asm_file(root / "Robot.oswasm", [comp("wrist", "sub/Wrist.oswasm", wrist), comp("grip", copy=grip)])
    plan = gather([top], root)
    s = by_name(plan)
    assert (s["Wrist"].origin, s["Wrist"].why, s["Wrist"].key) == ("copy", P.WHY_GONE,
                                                                  key(root / "sub" / "Wrist.oswasm"))
    assert s["Wrist"].uses == [key(arm)]  # (from the folder its file was in)
    assert (s["Grip"].origin, s["Grip"].why) == ("copy", P.WHY_IMPORTED)
    assert s["Grip"].uses == [key(root / "Arm.oswprt")]  # (no file: from its holder's folder)


def test_order_is_bottom_up(root):
    p = part_file(root / "P.oswprt")
    q = part_file(root / "Q.oswprt")
    low = asm_file(root / "Low.oswasm", [comp("p", "P.oswprt", load(p))])
    mid = asm_file(root / "Mid.oswasm", [comp("low", "Low.oswasm", load(low))])
    top = asm_file(root / "Top.oswasm", [comp("mid", "Mid.oswasm", load(mid)), comp("q", "Q.oswprt", load(q)),
                                          comp("low", "Low.oswasm", load(low))])
    plan = gather([top], root)
    assert [s.name for s in plan.order()] == ["P", "Q", "Low", "Mid", "Top"]
    assert [s.depth for s in plan.order()] == [0, 0, 1, 2, 3]
    assert plan.assembly_paths() == [low.resolve(), mid.resolve(), top.resolve()]


def test_an_unsaved_top_is_sent_from_what_is_on_screen(root):
    part = part_file(root / "P.oswprt")
    data = asm_dict("Assem1", [comp("p", str(part), load(part)), comp("q", "Q.oswprt", part_dict("Q"))])
    plan = P.gather([Top(None, None, data=data)], roots=[root], within=None)
    top = plan.sources[plan.tops[0]]
    assert top.key.startswith("copy:") and (top.origin, top.why, top.name) == ("copy", P.WHY_UNSAVED, "Assem1")
    q = by_name(plan)["Q"]  # (a relative file of an assembly never saved names no file)
    assert (q.origin, q.why) == ("copy", P.WHY_IMPORTED)
    assert top.uses == [key(part), q.key]


def test_an_open_top_is_read_from_its_data_and_named_as_asked(root):
    part = part_file(root / "P.oswprt")
    path = asm_file(root / "Robot.oswasm", [comp("p", "P.oswprt", load(part))])
    data = asm_dict("Robot", [comp("p", "P.oswprt", load(part)), comp("extra", copy=part_dict("Extra"))])
    plan = P.gather([Top(path, path, data=data, name="Robot v2")], roots=[root], within=None)
    top = plan.sources[plan.tops[0]]
    assert top.key == key(path) and top.name == "Robot v2" and len(top.uses) == 2
    assert top.sha is None  # (what goes is not the file: a later move never takes the cloud assembly for it)
    plan = P.gather([Top(path, path, data=load(path))], roots=[root], within=None)
    assert plan.sources[plan.tops[0]].sha == transfer._sha_file(path)  # (on screen as in the file)


def test_a_top_given_as_on_screen_wins_over_its_file_used_by_another_top(root):
    base = part_file(root / "Base.oswprt")
    sub = asm_file(root / "Sub.oswasm", [comp("base", "Base.oswprt", load(base))])
    big = asm_file(root / "Big.oswasm", [comp("sub", "Sub.oswasm", load(sub))])
    shown = load(sub)
    shown["components"].append(comp("bolt", copy=part_dict("Bolt", 3.0)))  # (added on screen, not saved)
    plan = gather([big, Top(sub, sub, data=shown)], root)
    s = by_name(plan)
    assert plan.tops == [key(big), key(sub)]  # (in the order asked)
    assert [c["name"] for c in s["Sub"].data["components"]] == ["base", "bolt"] and "Bolt" in s
    assert s["Sub"].holder is None and s["Big"].uses == [key(sub)] and s["Sub"].sha is None
    assert [x.name for x in plan.order()] == ["Base", "Bolt", "Sub", "Big"]


def test_components_following_open_documents_go_as_they_are_shown(root):
    base = part_file(root / "Base.oswprt")
    arm = part_file(root / "Arm.oswprt")
    saved = part_file(root / "elsewhere" / "Base.oswprt", 4.0)  # (the file of the open document Base)
    data = asm_dict("Assem1", [comp("base", "Base.oswprt", load(base), link="Base"),
                               comp("arm", str(arm), load(arm), link="Arm"),
                               comp("gear", copy=part_dict("Gear"), link="Gear"),
                               comp("nut", copy=part_dict("Nut"), link="Nut")])
    live = {("Base", "Base.oswprt"): {"kind": "part", "path": str(saved)},  # (saved and unchanged: its file)
            ("Arm", str(arm)): {"kind": "part", "data": part_dict("Arm", 33.0), "folder": str(root)},  # (changed)
            ("Gear", None): {"kind": "part", "data": part_dict("Gear", 9.0), "folder": None}}  # (never saved)
    plan = P.gather([Top(None, None, data=data, live=live)], roots=[root], within=None)
    s = by_name(plan)
    assert s["Base"].key == key(saved) and s["Base"].origin == "file"
    for n, d in (("Arm", 33.0), ("Gear", 9.0)):
        assert (s[n].origin, s[n].why, s[n].path) == ("copy", P.WHY_UNSAVED, None)
        assert s[n].data["features"][0]["params"]["depth"] == d
    assert (s["Nut"].origin, s["Nut"].why) == ("copy", P.WHY_IMPORTED)  # (no open document of that name)
    assert s["Arm"].key.startswith("copy:") and s["Gear"].key.startswith("copy:")


# ------------------------------------------------------------------------------------------------- layout


def test_layout_keeps_folders_under_the_deepest_shared_folder(root):
    arm = part_file(root / "Robot" / "parts" / "Arm.oswprt")
    m3 = part_file(root / "Robot" / "parts" / "bolts" / "M3.oswprt")
    top = asm_file(root / "Robot" / "Robot.oswasm", [comp("arm", "parts/Arm.oswprt", load(arm)),
                                                     comp("m3", "parts/bolts/M3.oswprt", load(m3))])
    plan = gather([top], root)
    anchor = P.anchor_of(plan, [root])
    assert anchor == (root / "Robot").resolve()
    P.lay_out(plan, anchor=anchor, roots=[root])
    s = by_name(plan)
    assert (s["Robot"].folder, s["Arm"].folder, s["M3"].folder) == ((), ("parts",), ("parts", "bolts"))
    assert plan.folders == {("parts",): anchor / "parts", ("parts", "bolts"): anchor / "parts" / "bolts"}
    assert [x.doc_name for x in plan.order()] == ["Arm", "M3", "Robot"]


def test_files_of_another_root_go_into_a_folder_named_after_it(root, tmp_path):
    lib = tmp_path / "Lib"
    p = part_file(lib / "std" / "x" / "P.oswprt")
    q = part_file(lib / "std" / "Q.oswprt")
    own = part_file(root / "Robot" / "Own.oswprt")
    top = asm_file(root / "Robot" / "Robot.oswasm", [comp("p", str(p), load(p)), comp("q", str(q), load(q)),
                                                     comp("own", "Own.oswprt", load(own))])
    roots = [root, lib]
    plan = gather([top], root, roots=roots)
    assert by_name(plan)["P"].origin == "file"
    anchor = P.anchor_of(plan, roots)
    assert anchor == (root / "Robot").resolve()  # (only the first top's root counts)
    P.lay_out(plan, anchor=anchor, roots=roots)
    s = by_name(plan)
    assert (s["P"].folder, s["Q"].folder, s["Own"].folder, s["Robot"].folder) == (("Lib", "x"), ("Lib",), (), ())
    assert plan.folders == {("Lib",): None, ("Lib", "x"): (lib / "std" / "x").resolve()}


def test_copies_and_outside_files_go_beside_their_assembly(root, tmp_path):
    out = part_file(tmp_path / "elsewhere" / "Out.oswprt")
    gone_sub = asm_dict("Gone", [comp("deep", copy=part_dict("Deep"))])
    wrist = asm_file(root / "Robot" / "sub" / "Wrist.oswasm", [
        comp("imported", copy=part_dict("Imported")), comp("out", str(out), load(out)),
        comp("gone", "Gone.oswasm", gone_sub)])
    top = asm_file(root / "Robot" / "Robot.oswasm", [comp("wrist", "sub/Wrist.oswasm", load(wrist)),
                                                     comp("top-copy", copy=part_dict("TopCopy"))])
    plan = gather([top], root)
    P.lay_out(plan, anchor=P.anchor_of(plan, [root]), roots=[root])
    s = by_name(plan)
    assert s["Wrist"].folder == ("sub",)
    assert s["Imported"].folder == s["Out"].folder == s["Gone"].folder == ("sub",)
    assert s["Deep"].folder == ("sub",)  # (its holder is a copy: that one's holder's folder)
    assert s["TopCopy"].folder == ()


def test_names_repeated_in_a_folder_get_a_number(root):
    arm = part_file(root / "Arm.oswprt")
    other = part_file(root / "other" / "Arm.oswprt", 5.0)
    top = asm_file(root / "Robot.oswasm", [
        comp("arm", "Arm.oswprt", load(arm)),
        comp("arm-2", copy=part_dict("Arm", 2.0)), comp("arm-3", copy=part_dict("arm", 3.0)),
        comp("other", "other/Arm.oswprt", load(other))])
    plan = gather([top], root)
    P.lay_out(plan, anchor=P.anchor_of(plan, [root]), roots=[root])
    assert [(s.folder, s.doc_name) for s in plan.order()] == [
        ((), "Arm"), ((), "Arm (2)"), ((), "arm (3)"), (("other",), "Arm"), ((), "Robot")]


def test_a_folder_move_anchor_keeps_the_folder(root):
    bolt = part_file(root / "Shared" / "Bolt.oswprt")
    top = asm_file(root / "Robot" / "Robot.oswasm", [comp("bolt", "../Shared/Bolt.oswprt", load(bolt))])
    plan = gather([top], root)
    P.lay_out(plan, anchor=root, roots=[root])  # (the moved folder Robot's parent)
    s = by_name(plan)
    assert (s["Robot"].folder, s["Bolt"].folder) == (("Robot",), ("Shared",))
    assert plan.folders == {("Robot",): root / "Robot", ("Shared",): root / "Shared"}


def test_an_assembly_with_no_file_has_no_anchor(root):
    plan = P.gather([Top(None, None, data=asm_dict("A", [comp("p", copy=part_dict("P"))]))], roots=[root],
                    within=None)
    assert P.anchor_of(plan, [root]) is None
    P.lay_out(plan, anchor=None, roots=[root])
    assert [(s.folder, s.doc_name) for s in plan.order()] == [((), "P"), ((), "A")]


# ------------------------------------------------------------------------------------------------- agent workspace


def test_an_agent_never_reads_a_file_outside_the_workspace(root, monkeypatch):
    ws = root / "ws"
    out = root / "out"  # (in the Local root, but outside the workspace)
    for name in ("P1", "P2", "P3"):
        part_file(out / f"{name}.oswprt")
    sub = asm_file(out / "Sub.oswasm", [comp("p1", "P1.oswprt", part_dict("P1"))])
    inside = part_file(ws / "In.oswprt")
    folder_link(ws / "lnk", out)
    top = asm_file(ws / "A.oswasm", [
        comp("abs", str(out / "P1.oswprt"), part_dict("P1")),
        comp("up", "../out/P2.oswprt", part_dict("P2")),
        comp("link", "lnk/P3.oswprt", part_dict("P3")),
        comp("sub", "../out/Sub.oswasm", load(sub)),
        comp("in", "In.oswprt", load(inside))])
    read: list[str] = []
    real_open, real_read_text, real_read_bytes = builtins.open, Path.read_text, Path.read_bytes

    def spy_open(file, *a, **kw):
        if isinstance(file, (str, os.PathLike)):
            read.append(os.fspath(file))
        return real_open(file, *a, **kw)

    def spy_text(self, *a, **kw):
        read.append(str(self))
        return real_read_text(self, *a, **kw)

    def spy_bytes(self, *a, **kw):
        read.append(str(self))
        return real_read_bytes(self, *a, **kw)

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(io, "open", spy_open)
    monkeypatch.setattr(Path, "read_text", spy_text)
    monkeypatch.setattr(Path, "read_bytes", spy_bytes)
    plan = gather([top], root, within=ws)
    monkeypatch.undo()
    assert read, "the spy saw nothing"
    wsr = ws.resolve()
    assert all(Path(p).resolve().is_relative_to(wsr) for p in read), read
    s = by_name(plan)
    for name in ("P1", "P2", "P3", "Sub"):
        assert (s[name].origin, s[name].why) == ("copy", P.WHY_WORKSPACE), name
    assert s["P1"].key == key(out / "P1.oswprt") and s["P3"].key == key(out / "P3.oswprt")
    assert s["Sub"].uses == [key(out / "P1.oswprt")]  # (its own components resolve outside too: copies)
    assert s["In"].origin == "file"
    assert {x.name for x in plan.leaving()} == {"In", "A"}


def test_a_top_outside_the_workspace_is_refused(root):
    top = asm_file(root / "A.oswasm", [comp("p", copy=part_dict("P"))])
    (root / "ws").mkdir()
    with pytest.raises(DocumentError, match=r"^A\.oswasm cannot be read as an openswx assembly: its file is "
                                            r"outside the agent workspace$"):
        gather([top], root, within=root / "ws")


# ------------------------------------------------------------------------------------------------- hostile


def test_a_cycle_of_files_is_refused(root):
    a, b = root / "A.oswasm", root / "B.oswasm"
    asm_file(b, [comp("a", "A.oswasm", asm_dict("A", []))])
    asm_file(a, [comp("b", "B.oswasm", load(b))])
    with pytest.raises(DocumentError) as e:
        gather([a], root)
    assert str(e.value) == "A.oswasm: A uses itself through A → B → A; openswx cannot put it in the Cloud"
    asm_file(a, [comp("me", "A.oswasm", asm_dict("A", []))])
    with pytest.raises(DocumentError) as e:
        gather([a], root)
    assert str(e.value) == "A.oswasm: A uses itself through A → A; openswx cannot put it in the Cloud"


def test_a_cycle_through_a_copy_is_refused(root):
    x = asm_dict("X", [comp("again", "X.oswasm", asm_dict("X", []))])  # (X is gone; its copy names X)
    top = asm_file(root / "Top.oswasm", [comp("x", "X.oswasm", x)])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == "Top.oswasm: X uses itself through X → X; openswx cannot put it in the Cloud"


def _chain(root: Path, levels: int) -> Path:
    """L1.oswasm uses L2.oswasm ... uses L<levels>.oswasm, which uses a part."""
    part_file(root / "P.oswprt")
    nxt = asm_file(root / f"L{levels}.oswasm", [comp("p", "P.oswprt", part_dict("P"))])
    for i in range(levels - 1, 0, -1):
        nxt = asm_file(root / f"L{i}.oswasm", [comp(f"l{i + 1}", nxt.name, load(nxt))])
    return nxt


def test_seventeen_levels_are_refused(root):
    top = _chain(root, 16)
    assert gather([top], root).sources[key(top)].depth == 16
    for f in root.glob("*"):
        f.unlink()
    top = _chain(root, 17)
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == "L1.oswasm: subassemblies are nested more than 16 deep; openswx cannot put it in the Cloud"


def test_nesting_met_again_deeper_is_refused(root):
    """A subassembly read first near the top (16 levels from there) and met again deeper is past the limit."""
    deep = _chain(root, 15)  # (L1: 15 levels)
    mid = asm_file(root / "Mid.oswasm", [comp("l1", deep.name, load(deep))])
    top = asm_file(root / "Top.oswasm", [comp("l1", deep.name, load(deep)), comp("mid", "Mid.oswasm", load(mid))])
    with pytest.raises(DocumentError, match="nested more than 16 deep"):
        gather([top], root)


def test_more_than_4096_sources_are_refused(root):
    def top_with(n: int) -> Path:
        return asm_file(root / "Big.oswasm", [comp(f"c{i}", copy=part_dict(f"C{i}")) for i in range(n)])

    plan = gather([top_with(P.MAX_SOURCES - 1)], root)
    assert len(plan.sources) == P.MAX_SOURCES == 4096
    with pytest.raises(DocumentError) as e:
        gather([top_with(P.MAX_SOURCES)], root)
    assert str(e.value) == "Big.oswasm: it uses more than 4096 parts and subassemblies; move it in smaller pieces"


def test_duplicate_component_names_are_refused(root):
    top = asm_file(root / "A.oswasm", [comp("Arm", copy=part_dict("X")), comp("Arm", copy=part_dict("Y"))])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == "A.oswasm: two components are named 'Arm'; openswx cannot put it in the Cloud"
    sub = asm_file(root / "Sub.oswasm", [comp("Arm", copy=part_dict("X")), comp("Arm", copy=part_dict("Y"))])
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", load(sub))])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == "Sub.oswasm: two components are named 'Arm'; openswx cannot put it in the Cloud"


def test_a_newer_part_is_refused(root):
    newer = {**part_dict("New"), "version": migrate.CURRENT["openswx-part"] + 1}
    (root / "New.oswprt").write_text(json.dumps(newer), encoding="utf-8")
    msg = "{} was made with a newer openswx: update to put it in the Cloud (this version would change it on the way)"
    top = asm_file(root / "A.oswasm", [comp("new", "New.oswprt", part_dict("New"))])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == msg.format("New")
    top = asm_file(root / "A.oswasm", [comp("imported", copy={**newer, "name": "Copy"})])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == msg.format("Copy")
    sub = {**asm_dict("Sub", []), "version": migrate.CURRENT["openswx-assembly"] + 1}
    (root / "Sub.oswasm").write_text(json.dumps(sub), encoding="utf-8")
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", asm_dict("Sub", []))])
    with pytest.raises(DocumentError) as e:
        gather([top], root)
    assert str(e.value) == msg.format("Sub")


def test_component_files_that_are_not_paths(root):
    bad = [5, "", "a\0b", "x" * 5000, ["P.oswprt"], {"path": "P.oswprt"}]
    part_file(root / "P.oswprt")
    top = asm_file(root / "A.oswasm", [comp(f"c{i}", copy=part_dict(f"C{i}"), file=f) for i, f in enumerate(bad)])
    s = by_name(gather([top], root))
    for i in range(len(bad)):
        assert s[f"C{i}"].key.startswith("copy:") and (s[f"C{i}"].origin, s[f"C{i}"].why) == ("copy", P.WHY_IMPORTED)
    assert "P" not in s


def test_hostile_assemblies_and_copies(root):
    (root / "Bad.oswasm").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(DocumentError, match=r"^Bad\.oswasm cannot be read as an openswx assembly: not an openswx "
                                            r"assembly$"):
        gather([root / "Bad.oswasm"], root)
    (root / "Bad.oswasm").write_text("{nope", encoding="utf-8")
    with pytest.raises(DocumentError, match=r"^Bad\.oswasm cannot be read as an openswx assembly: it is not an "
                                            r"openswx file"):
        gather([root / "Bad.oswasm"], root)
    for comps, why in (({"no": "list"}, "its components are not a list"),
                       ([5], "a component of this assembly is not a map"),
                       ([{"name": ""}], "a component of this assembly has no name"),
                       ([{"name": "a", "derived": 5}], "component 'a': `derived` is not a map")):
        (root / "Bad.oswasm").write_text(json.dumps({**asm_dict("Bad", []), "components": comps}), encoding="utf-8")
        with pytest.raises(DocumentError) as e:
            gather([root / "Bad.oswasm"], root)
        assert str(e.value) == f"Bad.oswasm cannot be read as an openswx assembly: {why}"
    # a subassembly file that cannot be read is made from its copy; a copy that cannot be read is refused
    (root / "Sub.oswasm").write_text(json.dumps({**asm_dict("Sub", []), "components": 5}), encoding="utf-8")
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", asm_dict("Sub", []))])
    s = by_name(gather([top], root))
    assert (s["Sub"].origin, s["Sub"].why) == ("copy", P.WHY_UNREADABLE)
    top = asm_file(root / "A.oswasm", [comp("p", copy={**part_dict("P"), "features": "lots"})])
    with pytest.raises(DocumentError, match=r"^A\.oswasm cannot be read as an openswx assembly: component 'p': "):
        gather([top], root)
    # a component with no copy at all: an empty part
    top = asm_file(root / "A.oswasm", [{"name": "empty", "x": [0.0] * 6}, {"name": "junk", "part": 5}])
    s = by_name(gather([top], root))
    assert s["empty"].data["features"] == [] and s["empty"].why == P.WHY_IMPORTED
    assert set(s) == {"A", "empty", "junk"}


def test_an_oversized_file_is_not_read(root, monkeypatch):
    sub = asm_file(root / "Sub.oswasm", [comp(f"p{i}", copy=part_dict(f"P{i}")) for i in range(5)])
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", asm_dict("Sub", []))])
    assert sub.stat().st_size > top.stat().st_size
    monkeypatch.setattr(transfer, "MAX_ASSEMBLY_BYTES", top.stat().st_size)
    s = by_name(gather([top], root))
    assert (s["Sub"].origin, s["Sub"].why, s["Sub"].uses) == ("copy", P.WHY_UNREADABLE, [])
    monkeypatch.setattr(transfer, "MAX_ASSEMBLY_BYTES", 100)
    with pytest.raises(DocumentError, match=r"^A\.oswasm cannot be read as an openswx assembly: it is larger than "
                                            r"100 bytes$"):
        gather([top], root)


# ------------------------------------------------------------------------------------------------- review fixes


def test_a_top_used_through_another_tops_subassembly_comes_before_its_user(root):
    p = part_file(root / "P.oswprt")
    grip = asm_file(root / "Grip.oswasm", [comp("p", "P.oswprt", load(p))])
    wrist = asm_file(root / "Wrist.oswasm", [comp("grip", "Grip.oswasm", load(grip))])
    robot = asm_file(root / "Robot.oswasm", [comp("wrist", "Wrist.oswasm", load(wrist))])
    plan = gather([robot, grip], root)
    assert plan.tops == [key(robot), key(grip)]
    assert [s.name for s in plan.order()] == ["P", "Grip", "Wrist", "Robot"]
    made: set[str] = set()
    for s in plan.order():  # (each one after everything it uses)
        assert set(s.uses) <= made, s.name
        made.add(s.key)


def test_one_copy_in_two_folders_uses_each_folders_files(root):
    pa = part_file(root / "a" / "P.oswprt", 1.0)
    pb = part_file(root / "b" / "P.oswprt", 2.0)
    grip = asm_dict("Grip", [comp("p", "P.oswprt", part_dict("P"))])  # (imported: no file; a relative part)
    ha = asm_file(root / "a" / "HA.oswasm", [comp("grip", copy=grip)])
    hb = asm_file(root / "b" / "HB.oswasm", [comp("grip", copy=grip)])
    top = asm_file(root / "Top.oswasm", [comp("ha", "a/HA.oswasm", load(ha)), comp("hb", "b/HB.oswasm", load(hb))])
    plan = gather([top], root)
    grips = [s for s in plan.sources.values() if s.name == "Grip"]
    assert len(grips) == 2
    assert sorted(g.uses[0] for g in grips) == sorted([key(pa), key(pb)])
    assert {g.holder: g.uses[0] for g in grips} == {key(ha): key(pa), key(hb): key(pb)}
    # a copy naming no relative file stays one source wherever it is held
    plain = asm_dict("Plain", [comp("q", copy=part_dict("Q"))])
    ha = asm_file(root / "a" / "HA.oswasm", [comp("plain", copy=plain)])
    hb = asm_file(root / "b" / "HB.oswasm", [comp("plain", copy=plain)])
    top = asm_file(root / "Top.oswasm", [comp("ha", "a/HA.oswasm", load(ha)), comp("hb", "b/HB.oswasm", load(hb))])
    assert len([s for s in gather([top], root).sources.values() if s.name == "Plain"]) == 1


def test_a_path_outside_the_workspace_is_never_resolved(root, monkeypatch):
    ws = root / "ws"
    out = part_file(root / "out" / "P.oswprt")
    inside = part_file(ws / "In.oswprt")
    comps = [comp("abs", str(out), part_dict("P")), comp("in", "In.oswprt", load(inside))]
    unc = r"\nowhere.invalid\share\x.oswprt"
    if os.name == "nt":
        comps.append(comp("unc", unc, part_dict("x")))
    top = asm_file(ws / "A.oswasm", comps)
    resolved: list[str] = []
    real_resolve, real_realpath = Path.resolve, os.path.realpath

    def spy_resolve(self, *a, **kw):
        resolved.append(str(self))
        if str(self).startswith("\\\\"):
            raise OSError("not touched in this test")
        return real_resolve(self, *a, **kw)

    def spy_realpath(p, *a, **kw):
        resolved.append(os.fspath(p))
        if os.fspath(p).startswith("\\\\"):
            raise OSError("not touched in this test")
        return real_realpath(p, *a, **kw)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(os.path, "realpath", spy_realpath)
    plan = gather([top], root, within=ws)
    monkeypatch.undo()
    norm = {os.path.normcase(p) for p in resolved}
    assert os.path.normcase(str(out)) not in norm and os.path.normcase(unc) not in norm, resolved
    s = by_name(plan)
    assert (s["P"].origin, s["P"].why) == ("copy", P.WHY_WORKSPACE)
    assert s["P"].key == "file:" + os.path.normcase(str(out))
    if os.name == "nt":
        assert (s["x"].origin, s["x"].why) == ("copy", P.WHY_WORKSPACE)
    assert s["In"].origin == "file"


# ------------------------------------------------------------------------------------------------- reuse

ORG = "o1"
LATEST = "comes in at its latest cloud state (seq {}), which may differ from this assembly's copy"


def _id(n: int) -> str:
    return f"{n:032x}"


def cloud_root():
    from openswx.files import cloud
    return cloud.root()


def put_part(n: int, source: str, kind="move", sha=None, user="u1") -> None:
    """A finished 2b part move or copy of the file `source`; its document is number n."""
    transfer._put(SERVER, {"id": _id(n), "kind": kind, "source": source, "user": user, "state": "done",
                           "doc_id": _id(n + 100), "sha": sha})


def put_map(n: int, entries: dict, kept=False) -> None:
    """A finished assembly move whose `map` is `entries` ({source key: (document number, kind, origin, sha)})."""
    amap = {k: {"doc_id": _id(d + 100), "kind": kind, "seq": 3, "origin": origin, "sha": sha, "kept": kept,
                "via": "new"} for k, (d, kind, origin, sha) in entries.items()}
    transfer._put(SERVER, {"id": _id(n), "kind": "asm-move", "tops": [], "source": "", "name": "A",
                           "target": "project:p1", "project_id": "p1", "user": "u1", "state": "done",
                           "keep_local": False, "started": 1.0, "plan": [], "map": amap})


def cloud_doc(server, n: int, name: str, kind="part", project="p1", seq=3) -> str:
    did = server.doc(project, name, None, kind, doc_id=_id(n + 100))
    server.docs[did]["seq"] = seq
    return did


def plan_for(top: Path, root: Path, answers=None, org=ORG, within=None) -> P.Plan:
    return P.plan_for([Top(top, top)], cloud_root(), org, roots=[root], within=within, anchor=root,
                      answers=answers or {})


def one(plan: P.Plan, name: str) -> P.Source:
    return by_name(plan)[name]


def moving(plan: P.Plan, name: str) -> dict:
    return next(m for m in P.listing(plan)["moving"] if m["name"] == name)


def asm_with_base(root: Path, gone: bool):
    base = part_file(root / "Base.oswprt")
    top = asm_file(root / "A.oswasm", [comp("base", "Base.oswprt", load(base))])
    sha = transfer._sha_file(base)
    if gone:
        base.unlink()
    return top, base, sha


def test_a_part_moved_earlier_is_reused_at_its_latest_state(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base", seq=7)
    plan = plan_for(top, root)
    s = one(plan, "Base")
    assert s.reuse == P.Reuse(_id(101), 7, "move") and s.origin == "copy"
    m = moving(plan, "Base")
    assert (m["how"], m["detail"], m["leaves"]) == ("reused", LATEST.format(7), False)
    assert moving(plan, "A")["how"] == "new"


def test_a_part_move_or_copy_found_by_the_path_it_recorded(root, server):
    """A part move or copy records the file's resolved path (as transfer._move_part writes it), not its key."""
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, str(base.resolve()), "move", sha)
    cloud_doc(server, 1, "Base", seq=7)
    assert one(plan_for(top, root), "Base").reuse == P.Reuse(_id(101), 7, "move")
    part_file(base, 9.0)  # (back, with other bytes than its copy recorded: asked about)
    put_part(2, str(base.resolve()), "copy", sha)
    cloud_doc(server, 2, "Base copy", seq=4)
    assert one(plan_for(top, root), "Base").reuse == P.Reuse(_id(102), 4, "copy", changed=True)


def test_a_moved_path_holding_other_bytes_is_uploaded_new(root, server):
    top, base, sha = asm_with_base(root, gone=False)
    put_part(1, key(base), "move", "cd" * 32)  # (the record is of other bytes than the file holds now)
    cloud_doc(server, 1, "Base")
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse is None
    m = moving(plan, "Base")
    assert (m["how"], m["detail"], m["leaves"]) == ("new", "", True)
    put_part(2, key(base), "move", sha)  # (the newest record is of these bytes: reused)
    cloud_doc(server, 2, "Base again")
    assert one(plan_for(top, root), "Base").reuse is not None


def test_an_unchanged_copy_is_reused_and_leaves(root, server):
    top, base, sha = asm_with_base(root, gone=False)
    put_part(1, key(base), "copy", sha)
    cloud_doc(server, 1, "Base", seq=5)
    plan = plan_for(top, root)
    s = one(plan, "Base")
    assert s.reuse == P.Reuse(_id(101), 5, "copy", changed=False)
    assert s in plan.leaving()
    assert moving(plan, "Base")["leaves"] is True
    assert P.listing(plan)["changed"] == [] and str(base.resolve()) in P.listing(plan)["leaving"]


def test_a_changed_copy_is_asked_and_the_answers_apply(root, server):
    top, base, sha = asm_with_base(root, gone=False)
    put_part(1, key(base), "copy", "cd" * 32)
    cloud_doc(server, 1, "Base", seq=5)
    path = str(base.resolve())
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse.changed and one(plan, "Base") not in plan.leaving()
    assert P.listing(plan)["changed"] == [{"path": path, "name": "Base", "kind": "part", "doc_id": _id(101)}]
    assert path not in P.listing(plan)["leaving"]
    cloud = plan_for(top, root, {path: "cloud"})
    s = one(cloud, "Base")
    assert s.reuse.answer == "cloud" and s not in cloud.leaving() and P.listing(cloud)["changed"] == []
    assert moving(cloud, "Base")["how"] == "reused"
    up = plan_for(top, root, {path: "upload"})
    s = one(up, "Base")
    assert s.reuse is None and s in up.leaving() and moving(up, "Base")["how"] == "new"
    assert P.listing(up)["changed"] == []


def test_a_copy_of_a_file_since_gone_is_reused(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "copy", sha)
    cloud_doc(server, 1, "Base")
    s = one(plan_for(top, root), "Base")
    assert s.reuse == P.Reuse(_id(101), 3, "copy") and s.origin == "copy"


def test_a_reused_document_deleted_since_is_made_again(root, server):
    top, base, sha = asm_with_base(root, gone=False)
    put_part(1, key(base), "move", sha)  # (its document is not on the server)
    plan = plan_for(top, root)
    s = one(plan, "Base")
    assert s.reuse is None and s.origin == "file"
    assert moving(plan, "Base")["how"] == "new"
    base.unlink()
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse is None
    m = moving(plan, "Base")
    assert (m["how"], m["detail"]) == ("from_copy", "made from the copy in A.oswasm: its file is gone")


def test_a_document_of_another_organisation_or_kind_is_not_reused(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base", project="p3")  # (project p3 is in organisation o2)
    assert one(plan_for(top, root), "Base").reuse is None
    assert one(plan_for(top, root, org="o2"), "Base").reuse is not None
    server.docs[_id(101)]["project_id"] = "p1"
    assert one(plan_for(top, root), "Base").reuse is not None
    server.docs[_id(101)]["kind"] = "assembly"  # (the document is an assembly now)
    assert one(plan_for(top, root), "Base").reuse is None
    server.docs[_id(101)]["kind"] = "part"
    server.projects["p9"] = {"id": "p9", "name": "Hidden", "org_id": "o9", "role": "owner"}
    server.docs[_id(101)]["project_id"] = "p9"  # (a project no organisation of this account lists)
    assert one(plan_for(top, root), "Base").reuse is None
    server.docs[_id(101)]["project_id"] = "p1"
    assert one(plan_for(top, root), "Base").reuse is not None
    put_map(2, {key(base): (1, "assembly", "file", None)})  # (the newest record says it was an assembly)
    assert one(plan_for(top, root), "Base").reuse is None


def test_an_embedded_copy_made_earlier_is_reused(root, server):
    top = asm_file(root / "A.oswasm", [comp("bolt", copy=part_dict("Bolt", 3.0))])
    ck = one(gather([top], root), "Bolt").key
    put_map(1, {ck: (1, "part", "copy", None)})
    cloud_doc(server, 1, "Bolt", seq=4)
    plan = plan_for(top, root)
    s = one(plan, "Bolt")
    assert s.reuse == P.Reuse(_id(101), 4, "copy") and s not in plan.leaving()
    assert moving(plan, "Bolt")["how"] == "reused"


def test_a_reused_subassembly_leaves_its_own_parts_alone(root, server):
    base = part_file(root / "Base.oswprt")
    sub = asm_file(root / "Sub.oswasm", [comp("base", "Base.oswprt", load(base))])
    other = part_file(root / "Other.oswprt", 4.0)
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", load(sub)),
                                       comp("other", "Other.oswprt", load(other))])
    both = asm_file(root / "B.oswasm", [comp("sub", "Sub.oswasm", load(sub)),
                                        comp("base", "Base.oswprt", load(base))])
    sub_key = key(sub)
    sub.unlink()  # (moved earlier: its file went to the trash)
    put_map(1, {sub_key: (1, "assembly", "file", None)})
    cloud_doc(server, 1, "Sub", "assembly", seq=9)
    plan = plan_for(top, root)
    assert set(by_name(plan)) == {"A", "Sub", "Other"} and one(plan, "Sub").reuse.seq == 9
    assert [m["name"] for m in P.listing(plan)["moving"]] == ["Other", "Sub", "A"]
    assert str(base.resolve()) not in P.listing(plan)["leaving"]
    # a part another assembly of the move also uses stays
    plan = P.plan_for([Top(top, top), Top(both, both)], cloud_root(), ORG, roots=[root], within=None, anchor=root,
                      answers={})
    assert "Base" in by_name(plan) and one(plan, "Sub").reuse is not None


def test_a_changed_subassembly_taken_from_the_cloud_drops_its_parts(root, server):
    base = part_file(root / "Base.oswprt")
    sub = asm_file(root / "Sub.oswasm", [comp("base", "Base.oswprt", load(base))])
    top = asm_file(root / "A.oswasm", [comp("sub", "Sub.oswasm", load(sub))])
    put_map(1, {key(sub): (1, "assembly", "file", "cd" * 32)}, kept=True)  # (a copy: the file stayed)
    cloud_doc(server, 1, "Sub", "assembly")
    path = str(sub.resolve())
    asked = plan_for(top, root)
    assert "Base" in by_name(asked) and [c["name"] for c in P.listing(asked)["changed"]] == ["Sub"]
    cloud = plan_for(top, root, {path: "cloud"})
    assert "Base" not in by_name(cloud) and str(base.resolve()) not in P.listing(cloud)["leaving"]
    upload = plan_for(top, root, {path: "upload"})
    assert "Base" in by_name(upload) and one(upload, "Sub").reuse is None


def test_reuse_is_looked_up_without_the_command_lock(root, server, monkeypatch):
    from openswx import session as S
    from openswx.files import cloud as cloud_mod
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    seen = []
    real = cloud_mod.Cloud._request

    def watched(self, *a, **kw):
        seen.append(S.lock_held())
        return real(self, *a, **kw)
    monkeypatch.setattr(cloud_mod.Cloud, "_request", watched)
    assert one(plan_for(top, root), "Base").reuse is not None
    assert seen and not any(seen)


def test_offline_nothing_is_planned(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    server.down = True
    with pytest.raises(DocumentError):
        plan_for(top, root)


def test_a_file_outside_the_workspace_is_never_read_for_reuse(root, server, monkeypatch, tmp_path):
    ws = root / "ws"
    out = part_file(tmp_path / "elsewhere" / "Out.oswprt")
    top = asm_file(ws / "A.oswasm", [comp("out", str(out), load(out))])
    okey = "file:" + os.path.normcase(str(Path(os.path.abspath(out))))
    cloud_doc(server, 1, "Out", seq=6)
    cloud_doc(server, 2, "Out2", seq=6)
    sha = transfer._sha_file(out)
    reads = []
    real = transfer._sha_file
    monkeypatch.setattr(transfer, "_sha_file", lambda p: (reads.append(p), real(p))[1])
    put_part(1, okey, "copy", sha)
    plan = plan_for(top, root, within=ws.resolve())
    assert one(plan, "Out").why == P.WHY_WORKSPACE and one(plan, "Out").reuse is None  # (never through a copy)
    put_part(2, okey, "move", "cd" * 32)
    plan = plan_for(top, root, within=ws.resolve())
    assert one(plan, "Out").reuse == P.Reuse(_id(102), 6, "move")  # (through a move: the file is not looked at)
    assert all(Path(r).name != "Out.oswprt" for r in reads)


def test_hostile_answers(root, server):
    top, base, sha = asm_with_base(root, gone=False)
    put_part(1, key(base), "copy", "cd" * 32)
    cloud_doc(server, 1, "Base")
    path = str(base.resolve())
    plan = plan_for(top, root, {"/nowhere/else.oswprt": "cloud", str(top.resolve()): "upload", "a\0b": "cloud"})
    assert one(plan, "Base").reuse.answer is None and len(P.listing(plan)["changed"]) == 1  # (unknown: ignored)
    message = "changed_files: each value is 'cloud' or 'upload'"
    for bad in ({path: "maybe"}, {path: "cloud", "/x": "Cloud"}, {path: None}, {path: ["cloud"]}, {5: "cloud"},
                [path], "cloud", None):
        with pytest.raises(DocumentError) as e:
            P.answer(plan, bad)
        assert str(e.value) == message
    assert one(plan, "Base").reuse.answer is None  # (nothing was applied)
    with pytest.raises(DocumentError):
        plan_for(top, root, {path: "maybe"})


# ------------------------------------------------------------------------------------- damaged rows, refused ids


def write_rows(rows: list[dict]) -> None:
    """Records written straight into transfers.json, as a damaged file would hold them."""
    p = transfer._records_file(SERVER)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"transfers": rows}), encoding="utf-8")


def part_row(source, **kw) -> dict:
    return {"id": _id(1), "kind": "move", "source": source, "user": "u1", "state": "done", "doc_id": _id(101),
            "sha": "ab" * 32, "time": 1.0, **kw}


def map_row(source: str, **entry) -> dict:
    return {"id": _id(2), "kind": "asm-move", "tops": [], "user": "u1", "state": "done", "plan": [], "time": 2.0,
            "map": {source: {"doc_id": _id(101), "kind": "part", "origin": "file", "sha": None, "kept": False,
                             **entry}}}


@pytest.mark.parametrize("status", [400, 403, 404, 422])
def test_an_id_the_server_refuses_means_no_reuse(root, server, status):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    server.fail[f"/api/documents/{_id(101)}"] = status
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse is None and moving(plan, "Base")["how"] == "from_copy"


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_server_error_stops_the_plan(root, server, status):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    server.fail[f"/api/documents/{_id(101)}"] = status
    with pytest.raises(DocumentError):
        plan_for(top, root)


def test_a_value_error_from_the_lookup_means_no_reuse(root, server, monkeypatch):
    from openswx.files import cloud as cloud_mod
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")

    def refuse(self, r, what, doc_id=None):
        raise ValueError("refused")
    monkeypatch.setattr(cloud_mod.Cloud, "_answer", refuse)
    assert one(plan_for(top, root), "Base").reuse is None


def test_a_document_that_is_not_a_document_means_no_reuse(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    server.docs[_id(101)]["id"] = _id(999)  # (the answer is of another document)
    assert one(plan_for(top, root), "Base").reuse is None


@pytest.mark.parametrize("damage", [
    {"doc_id": "not-an-id"}, {"doc_id": "A" * 32}, {"doc_id": "../../x"}, {"doc_id": 5}, {"doc_id": None},
    {"doc_id": [_id(101)]}, {"sha": 5}, {"sha": "xyz"}, {"sha": ["ab" * 32]}, {"kind": "elsewhere"},
    {"kind": 7}, {"source": 7}, {"state": ["done"]}, {"user": None}])
def test_damaged_part_rows_mean_no_reuse(root, server, damage):
    top, base, sha = asm_with_base(root, gone=True)
    cloud_doc(server, 1, "Base")
    write_rows([{**part_row(key(base)), **damage}])
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse is None and moving(plan, "Base")["how"] == "from_copy"


@pytest.mark.parametrize("damage", [
    {"doc_id": "nope"}, {"doc_id": 5}, {"doc_id": None}, {"sha": 5}, {"sha": "zz"}, {"kind": 5}, {"kind": None},
    {"kind": "assembly"}])
def test_damaged_map_entries_never_abort_the_plan(root, server, damage):
    top, base, sha = asm_with_base(root, gone=True)
    cloud_doc(server, 1, "Base")
    write_rows([map_row(key(base), **damage)])
    plan = plan_for(top, root)
    assert one(plan, "Base").reuse is None


@pytest.mark.parametrize("damage", [{"origin": 5}, {"origin": ["file"]}, {"kept": "yes"}])
def test_a_damaged_origin_or_kept_is_only_ever_trusted_as_a_copy(root, server, damage):
    top, base, sha = asm_with_base(root, gone=True)
    cloud_doc(server, 1, "Base")
    write_rows([map_row(key(base), **damage)])
    reuse = one(plan_for(top, root), "Base").reuse
    assert reuse is None or (reuse.via, reuse.changed) == ("copy", False)


def test_map_rows_of_the_wrong_shape_are_passed_over(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    cloud_doc(server, 1, "Base")
    for bad in ({"map": []}, {"map": "x"}, {"map": {key(base): "x"}}, {"map": {key(base): None}}):
        write_rows([{**map_row(key(base)), **bad}])
        assert one(plan_for(top, root), "Base").reuse is None


def test_a_damaged_row_beside_a_good_one_does_not_hide_it(root, server):
    top, base, sha = asm_with_base(root, gone=True)
    cloud_doc(server, 1, "Base")
    write_rows([part_row(key(base)), part_row(key(base), id=_id(3), doc_id="bad", time=3.0)])
    assert one(plan_for(top, root), "Base").reuse is not None  # (the damaged newer row is passed over)


def test_a_hostile_seq_or_project_means_no_reuse(root, server, monkeypatch):
    from openswx.files import cloud as cloud_mod
    top, base, sha = asm_with_base(root, gone=True)
    put_part(1, key(base), "move", sha)
    cloud_doc(server, 1, "Base")
    good = {"id": _id(101), "kind": "part", "project_id": "p1", "seq": 3}
    answer = {}
    monkeypatch.setattr(cloud_mod.Cloud, "_answer", lambda self, r, what, doc_id=None: {**good, **answer})
    assert one(plan_for(top, root), "Base").reuse is not None
    for damage in ({"seq": True}, {"seq": -1}, {"seq": "7"}, {"seq": None}, {"seq": 1.5}, {"project_id": None},
                   {"project_id": 5}, {"project_id": ["p1"]}):
        answer.clear()
        answer.update(damage)
        assert one(plan_for(top, root), "Base").reuse is None, damage
