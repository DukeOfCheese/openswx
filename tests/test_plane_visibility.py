"""Hide/Show of planes is a stored toggle (issue #53): the standard planes and plane features keep their hidden
state through rebuilds, undo/redo, switching documents, and save and reopen. The UI side (selection must not
change it) is in tests/ui/test_ui_planes.py."""

from openswx import session as S


def _hidden(names=None):
    flags = {p["name"]: p["hidden"] for p in S.APP.doc.plane_overlays()}
    return {n: flags[n] for n in (names or flags)}


def _call(cmd, **args):
    return S.call(cmd, args)


def test_hide_all_three_standard_planes_and_a_plane_feature(tmp_path):
    _call("new_part", name="PlaneVis")
    plane = _call("reference_plane", reference="Top", offset=25)["feature"]
    assert _hidden() == {"Front": False, "Top": False, "Right": False, plane: False}
    for n in ("Front", "Top Plane", "Right", plane):  # (the tree's names, with or without " Plane")
        _call("set_feature_visibility", name=n, hidden=True)
    assert set(_hidden().values()) == {True}

    _call("rebuild")
    assert set(_hidden().values()) == {True}

    # switching to another document and back keeps it
    _call("new_part", name="Other")
    _call("activate_document", name="PlaneVis")
    assert set(_hidden().values()) == {True}

    # showing one again shows only that one; toggling twice is back where it started
    _call("set_feature_visibility", name="Top", hidden=False)
    assert _hidden() == {"Front": True, "Top": False, "Right": True, plane: True}
    _call("set_feature_visibility", name="Top", hidden=True)
    _call("set_feature_visibility", name="Top", hidden=False)
    assert _hidden(["Top"]) == {"Top": False}

    # undo and redo step through the toggles
    _call("undo")
    assert _hidden(["Top"]) == {"Top": True}
    _call("redo")
    assert _hidden(["Top"]) == {"Top": False}

    # save and reopen
    path = tmp_path / "PlaneVis.oswprt"
    _call("save_part", path=str(path))
    _call("close_document", name="PlaneVis")
    _call("open_part", path=str(path))
    assert _hidden() == {"Front": True, "Top": False, "Right": True, plane: True}
    _call("close_document", name=S.APP.doc.name)
    _call("close_document", name="Other")

