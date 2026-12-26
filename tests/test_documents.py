"""Tests: documents (split out of the former test_core.py; shared helpers in core_helpers.py)."""
from core_helpers import *  # noqa: F401,F403


# ---------------------------------------------------------------- document behaviour
def test_undo_redo_rollback_suppress():
    block()
    sk = S.create_sketch(top_face())["sketch"]
    S.sketch_circle(sk, [0, 0], 10)
    S.cut_extrude(sk, end_condition="ThroughAll")
    v_cut = vol()
    S.suppress_feature("Cut-Extrude1", True)
    assert vol() == pytest.approx(120000)
    S.suppress_feature("Cut-Extrude1", False)
    S.rollback("Boss-Extrude1")
    assert vol() == pytest.approx(120000)
    assert any(f["rolled_back"] for f in S.get_model()["features"])
    S.rollback()
    assert vol() == pytest.approx(v_cut)
    S.undo()
    S.undo()
    S.redo()
    S.redo()
    assert vol() == pytest.approx(v_cut)


def test_equations_and_configurations(tmp_path):
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    rect = S.sketch_rectangle(sk, [0, 0], [50, 30])["result"]
    lines = rect["entities"]
    S.sketch_relation(sk, "coincident", ["ORIGIN", rect["points"][0]])  # anchor the corner like a real part
    S.sketch_dimension(sk, "length", [lines[0]], 50)
    S.sketch_dimension(sk, "length", [lines[1]], 30)
    S.extrude(sk, depth=10)
    S.set_global_variable("width", 120)
    S.set_equation("D1@Sketch1", '"width"')
    S.set_equation("D2@Sketch1", '"width"/4')
    S.set_equation("D1@Boss-Extrude1", '"D2@Sketch1" / 3')
    assert vol() == pytest.approx(120 * 30 * 10)
    S.set_global_variable("width", 60)
    assert vol() == pytest.approx(60 * 15 * 5)
    assert {e["target"] for e in S.get_equations()["equations"]} == {"D1@Sketch1", "D2@Sketch1", "D1@Boss-Extrude1"}
    S.add_configuration("Long")
    S.set_configuration_value("Long", "D1@Boss-Extrude1", 40)
    assert vol() == pytest.approx(60 * 15 * 40)
    S.activate_configuration("Default")
    assert vol() == pytest.approx(60 * 15 * 5)
    top = [f["id"] for f in S.get_topology()["faces"] if f["normal"][1] > 0.99][0]
    s2 = S.create_sketch(top)["sketch"]
    S.sketch_circle(s2, [30, 7.5], 3)
    S.cut_extrude(s2, end_condition="ThroughAll")
    assert vol() == pytest.approx(60 * 15 * 5 - PI * 9 * 5)
    S.activate_configuration("Long")
    S.suppress_feature("Cut-Extrude1", True)
    assert vol() == pytest.approx(60 * 15 * 40)
    S.activate_configuration("Default")
    assert vol() == pytest.approx(60 * 15 * 5 - PI * 9 * 5)
    path = S.save_part(str(tmp_path / "eq.oswprt"))["saved"]
    S.open_part(path)
    S.activate_configuration("Long")
    assert vol() == pytest.approx(60 * 15 * 40)


def test_file_associations():
    """register-file-types: .oswprt / .oswasm open in openswx with its icon, openswx is offered in Open with
    for SOLIDWORKS / STEP / Parasolid files without taking them over; unregister removes exactly that."""
    from openswx.system import fileassoc
    reg = _FakeReg()
    reg.CreateKey(reg.HKEY_CURRENT_USER, r"Software\Classes\.sldprt")  # SOLIDWORKS owns .sldprt
    with reg.OpenKey(reg.HKEY_CURRENT_USER, r"Software\Classes\.sldprt") as k:
        reg.SetValueEx(k, "", 0, reg.REG_SZ, "SldWorks.Document.1")
    exe = r"C:\Program Files\openswx\openswx.exe"
    fileassoc.register(exe, reg=reg)
    K = reg.keys
    assert K[r"Software\Classes\.oswprt"][""] == "openswx.Part" and K[r"Software\Classes\.oswasm"][""] == "openswx.Assembly"
    assert K[r"Software\Classes\openswx.Part\shell\open\command"][""] == f'"{exe}" "%1"'
    assert K[r"Software\Classes\.sldprt"][""] == "SldWorks.Document.1"  # not taken over
    assert ".step" in K[rf"{fileassoc.APP_KEY}\SupportedTypes"] and r"Software\Classes\.step" not in K
    # SOLIDWORKS files are left completely alone unless asked for (issue #49)
    assert r"Software\Classes\.sldasm" not in K and r"Software\Classes\.slddrw" not in K
    assert r"Software\Classes\.sldprt\OpenWithProgids" not in K
    assert not any(n.startswith(".sld") for n in K[rf"{fileassoc.APP_KEY}\SupportedTypes"])
    fileassoc.unregister(reg=reg)
    assert not any("openswx" in p for p in K) and K[r"Software\Classes\.sldprt"] == {"": "SldWorks.Document.1"}
    assert r"Software\Classes\.oswprt" not in K and r"Software\Classes\.step" not in K  # (keys it created, now empty)


def test_file_associations_solidworks_opt_in():
    """register-file-types --solidworks: openswx is offered in Open with for .sldprt / .sldasm / .slddrw, but
    the default program stays SOLIDWORKS; unregister removes it again and resets an Explorer default that the
    user had set to openswx, leaving another program's choice alone (issue #49)."""
    from openswx.system import fileassoc
    reg = _FakeReg()
    with reg.CreateKey(reg.HKEY_CURRENT_USER, r"Software\Classes\.sldasm") as k:
        reg.SetValueEx(k, "", 0, reg.REG_SZ, "SldWorks.Document.2")
    with reg.CreateKey(reg.HKEY_CURRENT_USER, r"Software\Classes\.sldasm\OpenWithProgids") as k:
        reg.SetValueEx(k, "eDrawings.Document", 0, reg.REG_SZ, "")
    fileassoc.register(r"C:\openswx\openswx.exe", reg=reg, solidworks=True)
    K = reg.keys
    for ext in (".sldprt", ".sldasm", ".slddrw"):
        assert ext in K[rf"{fileassoc.APP_KEY}\SupportedTypes"]
    assert K[r"Software\Classes\.sldasm"] == {"": "SldWorks.Document.2"}  # nothing written under the type
    assert K[r"Software\Classes\.sldasm\OpenWithProgids"] == {"eDrawings.Document": ""}
    assert r"Software\Classes\.sldprt" not in K
    # what openswx 0.5.0 wrote (cleaned up by the next unregister / uninstall)
    for ext in (".sldprt", ".sldasm"):
        with reg.CreateKey(reg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}\OpenWithProgids") as k:
            reg.SetValueEx(k, "openswx.File", 0, reg.REG_SZ, "")
    # the user then picked openswx as the default in Windows' own dialog for .sldasm, SOLIDWORKS for .sldprt
    ue = fileassoc.FILE_EXTS
    for ext, progid in ((".sldasm", "Applications\\openswx.exe"), (".sldprt", "SldWorks.Document.1")):
        with reg.CreateKey(reg.HKEY_CURRENT_USER, rf"{ue}\{ext}\UserChoice") as k:
            reg.SetValueEx(k, "ProgId", 0, reg.REG_SZ, progid)
    with reg.CreateKey(reg.HKEY_CURRENT_USER, rf"{ue}\.sldasm\OpenWithProgids") as k:
        reg.SetValueEx(k, "openswx.File", 0, reg.REG_SZ, "")
    fileassoc.unregister(reg=reg)
    assert not any("openswx" in p for p in K)
    assert rf"{ue}\.sldasm\UserChoice" not in K  # back to SOLIDWORKS
    assert K[rf"{ue}\.sldprt\UserChoice"] == {"ProgId": "SldWorks.Document.1"}  # someone else's choice: kept
    assert K[r"Software\Classes\.sldasm\OpenWithProgids"] == {"eDrawings.Document": ""}  # other handlers kept
    assert r"Software\Classes\.sldprt" not in K and r"Software\Classes\.slddrw" not in K  # only openswx's: gone
    assert not any("openswx" in str(v) for v in K.values())


def test_register_cleans_up_after_0_5_0():
    """Registering again (without --solidworks) removes openswx 0.5.0's Open with entries under .sldasm /
    .sldprt and gives .sldasm back to SOLIDWORKS when the user's default had become openswx (#49)."""
    from openswx.system import fileassoc
    reg = _FakeReg()
    with reg.CreateKey(reg.HKEY_CURRENT_USER, r"Software\Classes\openswx.File\shell\open\command") as k:
        reg.SetValueEx(k, "", 0, reg.REG_SZ, '"openswx.exe" "%1"')
    for ext in (".sldprt", ".sldasm", ".step"):
        with reg.CreateKey(reg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}\OpenWithProgids") as k:
            reg.SetValueEx(k, "openswx.File", 0, reg.REG_SZ, "")
    choice = rf"{fileassoc.FILE_EXTS}\.sldasm\UserChoice"
    with reg.CreateKey(reg.HKEY_CURRENT_USER, choice) as k:
        reg.SetValueEx(k, "ProgId", 0, reg.REG_SZ, "openswx.File")
    fileassoc.register(r"C:\openswx\openswx.exe", reg=reg)
    K = reg.keys
    assert choice not in K and r"Software\Classes\openswx.File" not in K
    assert not any(p.startswith((r"Software\Classes\.sld", r"Software\Classes\.step")) for p in K)


def test_register_file_types_cli_solidworks_flag(monkeypatch, capsys):
    """`openswx-cli register-file-types` leaves SOLIDWORKS files alone unless --solidworks is given (#49)."""
    from openswx import __main__ as cli_main
    from openswx.system import fileassoc
    calls = []
    monkeypatch.setattr(fileassoc, "register", lambda exe, solidworks=False: calls.append(solidworks) or [])
    assert cli_main.main(["register-file-types", "--exe", "openswx.exe"]) == 0
    assert cli_main.main(["register-file-types", "--exe", "openswx.exe", "--solidworks"]) == 0
    assert calls == [False, True]


def test_installer_solidworks_types_opt_in():
    """The Windows installer offers SOLIDWORKS files only behind an unticked task, never takes their default,
    removes them on an upgrade without the task, and cleans up on uninstall (issue #49)."""
    import re
    from pathlib import Path
    iss = (Path(__file__).resolve().parents[1] / "packaging" / "openswx.iss").read_text(encoding="utf-8")
    task = re.search(r'^Name: "assocsw";.*$', iss, re.M)
    assert task and "Flags: unchecked" in task.group(0)
    for line in iss.splitlines():
        low = line.lower()
        if low.startswith("root:") and ".sld" in low:
            # every SOLIDWORKS entry is behind the opt-in task and only names the type in openswx's own key
            assert "tasks: assocsw" in low and r"applications\openswx.exe\supportedtypes" in low, line
        if low.startswith("root:") and any(f"classes\\{e}" in low for e in (".sld", ".step", ".stp", ".ig", ".x_")):
            raise AssertionError(f"writes under another program's type: {line}")
    assert "WizardIsTaskSelected('assocsw')" in iss and "UserChoice" in iss and "usPostUninstall" in iss


def test_design_table():
    """Design Table: rows make configurations, columns drive dimensions and feature suppression."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    lines = S.sketch_rectangle(sk, [0, 0], [40, 20])["result"]["entities"]
    S.sketch_dimension(sk, "length", [lines[0]], 40)
    S.extrude(sk, depth=10)
    S.hole(top_face(), [[10, 10]], diameter=6, end_condition="ThroughAll")
    hole = S.get_model()["features"][-1]["name"]
    out = S.apply_design_table(["D1@" + sk, "Boss-Extrude1.depth", "$STATE@" + hole],
                               [{"name": "Small", "values": [30, 5, "S"]}, {"name": "Big", "values": [60, "", "U"]}])
    assert out["created"] == ["Small", "Big"]
    S.activate_configuration("Small")
    assert vol() == pytest.approx(30 * 20 * 5)
    S.activate_configuration("Big")
    assert vol() == pytest.approx(60 * 20 * 10 - PI * 9 * 10)
    table = S.get_design_table()
    assert table["columns"][0] == "D1@" + sk and table["rows"][1]["name"] == "Big"
    S.delete_design_table()
    assert "Small" in S.get_model()["configurations"]


def test_dimension_configuration_scope():
    """The Modify box's scope: this configuration, all configurations, or chosen ones."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    lines = S.sketch_rectangle(sk, [0, 0], [40, 20])["result"]["entities"]
    S.sketch_dimension(sk, "length", [lines[0]], 40)
    S.extrude(sk, depth=10)
    S.add_configuration("Long")  # (active now)
    S.set_dimension(f"D1@{sk}", 80, configurations="this")
    assert vol() == pytest.approx(80 * 20 * 10)
    S.activate_configuration("Default")
    assert vol() == pytest.approx(40 * 20 * 10)
    S.set_dimension(f"D1@{sk}", 50, configurations="all")
    S.activate_configuration("Long")
    assert vol() == pytest.approx(50 * 20 * 10)  # the override went
    S.set_dimension(f"D1@{sk}", 30, configurations=["Default"])
    assert vol() == pytest.approx(50 * 20 * 10)
    S.activate_configuration("Default")
    assert vol() == pytest.approx(30 * 20 * 10)


def test_named_views(tmp_path):
    """Orientation dialog New View: saved with the document; standard names are reserved."""
    block()
    S.save_named_view("Corner", [0.1, 0.2, 0.3, 0.927], [1, 2, 3], 150, perspective=True)
    with pytest.raises(Exception):
        S.save_named_view("Front", [0, 0, 0, 1], [0, 0, 0], 100)
    path = S.save_part(str(tmp_path / "v.oswprt"))["saved"]
    S.open_part(path)
    v = S.get_model()["named_views"]["Corner"]
    assert v["t"] == [1, 2, 3] and v["h"] == 150 and v["perspective"] is True
    S.delete_named_view("Corner")
    assert S.get_model()["named_views"] == {}


def test_persistent_names_follow_moved_edges():
    from build123d import Vector
    from openswx.core.geom import edge_ref
    from openswx.core.naming import labels_of
    S.new_part("Step")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 10])
    e1 = S.extrude(sk, depth=20)["feature"]
    sk2 = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk2, [40, 0], [50, 10])
    e2 = S.extrude(sk2, depth=40)["feature"]
    doc = S.APP.active_doc

    def top(name):  # (faces are named by the sketch entity's id: the rectangle's third line, Line7, is its top)
        ents = doc.find(name)["params"]["sketch"]["entities"]
        return next(eid for eid, e in ents.items() if e.get("label") == "Line7")
    names = set(labels_of(doc.body).values())
    assert {"Boss-Extrude1:cap0", "Boss-Extrude2:cap+"} <= names
    assert f"Boss-Extrude2:Sketch2.{top(sk2)}" not in names  # the high step's top lies on the low step's top plane: it keeps that name
    edges = doc.body.edges()
    i = min(range(len(edges)), key=lambda k: (edges[k].center() - Vector(45, 10, 40)).length)
    assert edge_ref(edges[i], doc.body)["faces"] == [f"Boss-Extrude1:Sketch1.{top(sk)}", "Boss-Extrude2:cap+"]
    fil = S.fillet(3, edges=[f"Edge{i}"])["feature"]
    # the steps swap heights: the stored edge position (z 40) is now nearest the low step's edge (z 38)
    S.edit_feature(e1, {"depth": 38})
    S.edit_feature(e2, {"depth": 22})
    assert doc.state[fil]["status"] == "ok"
    (blend,) = [f for f in doc.body.faces() if f.geom_type.name == "CYLINDER"]
    assert blend.center().X == pytest.approx(45, abs=0.1) and blend.center().Z == pytest.approx(21.1, abs=0.1)


def test_disk_cache_for_files(tmp_path, monkeypatch):
    from build123d import Box
    from openswx.system import cache
    src = tmp_path / "part.bin"
    src.write_bytes(b"one")
    monkeypatch.setenv("OPENSWX_CACHE", "off")
    assert cache.key(str(src), "x") is None  # (off: nothing is kept)
    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path / "cache"))
    k = cache.key(str(src), "x")
    assert k and k != cache.key(str(src), "y") and cache.get_json("history", k) is None
    import hashlib
    import json
    assert len(k) == 64
    h = hashlib.sha256(hashlib.sha256(src.read_bytes()).hexdigest().encode())
    h.update(json.dumps([cache.code_tag(), "x"], default=str).encode())
    assert k == h.hexdigest()
    assert len(cache.code_tag()) == 16
    cache.put_json("history", k, {"ok": True, "n": 3})
    assert cache.get_json("history", k) == {"ok": True, "n": 3}
    cache.put_shape("body", k, Box(10, 20, 30), {"notes": ["a"]})
    shape, meta = cache.get_shape("body", k)
    assert shape.volume == pytest.approx(6000) and meta == {"notes": ["a"]}
    src.write_bytes(b"two")  # the file changed: a new key, nothing cached for it
    assert cache.key(str(src), "x") != k and cache.get_json("history", cache.key(str(src), "x")) is None
    assert cache.clear() == 3


def test_old_and_foreign_cache_files_are_harmless(tmp_path, monkeypatch):
    import json
    from openswx.system import cache
    old = "ab12cd34" * 5  # a 40-character key of the SHA-1 days
    folder = tmp_path / "cache"
    folder.mkdir()
    monkeypatch.setenv("OPENSWX_CACHE", str(folder))
    (folder / f"history-{old}.json").write_text(json.dumps({"ok": 1}))
    (folder / f"body-{old}.brep").write_bytes(b"\x00junk\xff" * 50)
    (folder / "not-a-cache-entry").write_text("hello")
    src = tmp_path / "part.bin"
    src.write_bytes(b"one")
    k = cache.key(str(src), "x")
    assert k and len(k) == 64
    cache.put_json("history", k, {"n": 1})
    assert cache.get_json("history", k) == {"n": 1}
    assert cache.get_json("history", old) in ({"ok": 1}, None)
    monkeypatch.setattr(cache, "LIMIT", 1)
    cache._prune(folder)
    assert not (folder / f"body-{old}.brep").exists()
    assert not (folder / f"history-{old}.json").exists()


def test_disk_cache_rehashes_recent_files(tmp_path, monkeypatch):
    import os
    import time
    from openswx.system import cache
    src = tmp_path / "part.bin"
    src.write_bytes(b"x" * 1000)
    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path / "cache"))
    calls = []
    digest = cache.hashlib.file_digest

    def counted(*args, **kwargs):
        calls.append(1)
        return digest(*args, **kwargs)

    monkeypatch.setattr(cache.hashlib, "file_digest", counted)
    before = cache.key(str(src), "body")
    src.write_bytes(b"y" * 1000)
    assert cache.key(str(src), "body") != before
    old = time.time() - 10
    os.utime(src, (old, old))
    calls.clear()
    first = cache.key(str(src), "body")
    assert cache.key(str(src), "history") and len(calls) == 1
    assert first


def test_disk_cache_never_serves_a_stale_hash(tmp_path, monkeypatch):
    """A file hashed while its timestamp was recent, then rewritten at the same size with the same timestamps
    (inside the file system's timestamp resolution), must get a new key later on: the digest of a recently
    modified file is not remembered (as git does for racily clean files)."""
    import os
    import time
    from openswx.system import cache
    src = tmp_path / "part.bin"
    src.write_bytes(b"a" * 1000)
    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path / "cache"))
    cache._DIGESTS.clear()
    before = cache.key(str(src), "body")
    assert cache._DIGESTS == {}, "a recently modified file must not populate the digest memo"
    st = src.stat()
    src.write_bytes(b"b" * 1000)
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))  # (the same size and timestamps as the first version)
    real = time.time_ns
    monkeypatch.setattr(cache.time, "time_ns", lambda: real() + 5_000_000_000)  # (looked up 5 s later)
    assert cache.key(str(src), "body") != before


def test_disk_cache_prunes_at_most_once_a_minute(tmp_path, monkeypatch):
    from openswx.system import cache
    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path / "cache"))
    pruned = []
    monkeypatch.setattr(cache, "_prune", pruned.append)
    monkeypatch.setattr(cache, "_PRUNE_AT", __import__("time").monotonic())
    cache.put_json("history", "a", {})
    cache.put_json("history", "b", {})
    assert pruned == []
    monkeypatch.setattr(cache, "_PRUNE_AT", 0.0)
    cache.put_json("history", "c", {})
    assert len(pruned) == 1


def test_save_without_a_path_on_a_never_saved_document(tmp_path):
    """save_part with no path on a document never saved to a file is an error that names the path argument
    (nothing is written); once saved with a path, later saves without one go to that file."""
    for kind in ("new_part", "new_assembly"):
        S.call(kind, {})
        name, files = S.APP.active, sorted(tmp_path.iterdir())
        with pytest.raises(S.CommandError, match=r"never been saved.*path argument"):
            S.call("save_part", {})
        assert S.APP.active_doc.path is None and sorted(tmp_path.iterdir()) == files
        saved = S.call("save_part", {"path": str(tmp_path / f"{kind}-doc")})["saved"]
        ext = ".oswasm" if kind == "new_assembly" else ".oswprt"
        assert saved == str(tmp_path / f"{kind}-doc{ext}") and Path(saved).is_file()
        assert S.APP.active == f"{kind}-doc" and S.APP.active_doc.path == saved and name not in S.APP.documents
        before = Path(saved).stat().st_mtime_ns
        os.utime(saved, ns=(before - 10**9, before - 10**9))
        assert S.call("save_part", {})["saved"] == saved  # (the same file, no path needed now)
        assert Path(saved).stat().st_mtime_ns > before - 10**9


def test_desktop_save_as_uses_the_native_dialog(tmp_path, monkeypatch):
    """The desktop app's Save As (what Save does for a document with no file yet): the native dialog's path is
    saved to; cancelling it saves nothing and is not an error; a folder that cannot be written is reported."""
    pytest.importorskip("webview", reason="pywebview (the desktop extra) is not installed")
    from openswx.shell.desktop import DesktopApi
    api = DesktopApi()
    S.call("new_part", {"name": "Unsaved"})
    asked = []
    monkeypatch.setattr(api, "_dialog", lambda kind, name="", types=(): asked.append((kind, name)) or None)
    assert api.save_as() == {"cancelled": True}
    assert asked == [("save", "Unsaved.oswprt")] and S.APP.active_doc.path is None
    target = tmp_path / "Chosen.oswprt"
    monkeypatch.setattr(api, "_dialog", lambda kind, name="", types=(): str(target))
    r = api.save_as()
    assert r["ok"] and r["result"]["saved"] == str(target) and target.is_file()
    assert S.APP.active_doc.path == str(target)
    monkeypatch.setattr(api, "_dialog", lambda kind, name="", types=(): str(tmp_path / "missing" / "x.oswprt"))
    r = api.save_as()
    assert r["ok"] is False and r["error"]


def test_desktop_saves_the_rendered_png(tmp_path, monkeypatch):
    import base64
    from openswx.shell.desktop import DesktopApi

    api = DesktopApi()
    target = tmp_path / "render.png"
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    monkeypatch.setattr(api, "_dialog", lambda *args: None)
    assert api.save_render(url) == {"cancelled": True}
    monkeypatch.setattr(api, "_dialog", lambda *args: str(target))
    assert api.save_render(url) == {"ok": True, "result": {"saved": str(target)}}
    assert target.read_bytes() == png
    for bad in ("data:,", "data:image/png;base64,!", "data:image/png;base64,YWJj"):
        assert not api.save_render(bad)["ok"]
        assert target.read_bytes() == png
    monkeypatch.setattr(api, "_dialog", lambda *args: str(tmp_path / "missing" / "render.png"))
    assert not api.save_render(url)["ok"]


def test_suppress_with_int_survives_undo_and_reopen(tmp_path):
    import json
    S.new_part("Suppressed")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=10)
    S.suppress_feature("Boss-Extrude1", 1)
    S.undo()
    S.suppress_feature("Boss-Extrude1", 1)
    feature = next(f for f in S.get_model()["features"] if f["name"] == "Boss-Extrude1")
    assert feature["suppressed"] is True
    path = tmp_path / "suppressed.oswprt"
    S.save_part(str(path))
    S.open_part(str(path))
    feature = next(f for f in S.get_model()["features"] if f["name"] == "Boss-Extrude1")
    assert feature["suppressed"] is True
    data = json.loads(path.read_text())
    next(f for f in data["features"] if f["name"] == "Boss-Extrude1")["suppressed"] = 1
    path.write_text(json.dumps(data))
    S.open_part(str(path))
    feature = next(f for f in S.get_model()["features"] if f["name"] == "Boss-Extrude1")
    assert feature["suppressed"] is True


def test_list_documents_gives_each_documents_kind(tmp_path):
    # (the UI's document tabs show each one's kind and unsaved marker from this)
    S.new_part("Plate")
    S.new_assembly("Frame")
    docs = {d["name"]: d for d in S.list_documents()["documents"]}
    assert (docs["Plate"]["kind"], docs["Frame"]["kind"]) == ("part", "assembly")
    assert docs["Plate"]["drawing"] is False and docs["Plate"]["path"] is None
    S.activate_document("Plate")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, depth=2)
    S.save_part(str(tmp_path / "Plate.oswprt"))
    docs = {d["name"]: d for d in S.list_documents()["documents"]}
    assert docs["Plate"]["dirty"] is False and docs["Plate"]["path"].endswith("Plate.oswprt")


def test_a_file_saved_under_a_new_name_opens_under_that_name(tmp_path):
    S.new_part("Typed")
    block()
    S.save_part(str(tmp_path / "plate.oswprt"))
    S.new_assembly("Typed assembly")
    S.save_part(str(tmp_path / "rig.oswasm"))
    for name in ("plate", "rig"):
        S.close_document(name)
    S.open_part(str(tmp_path / "rig.oswasm"))
    assert S.get_model()["name"] == "rig"
    S.open_part(str(tmp_path / "plate.oswprt"))
    assert S.get_model()["name"] == "plate"
    assert ">plate</text>" in S.call("create_drawing", {})["svg"]
