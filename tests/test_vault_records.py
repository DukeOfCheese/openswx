"""The records of a PDM vault can come from a shared folder: what they say of files is a plain name in the vault, or refused."""

import json
import os
import subprocess
import unicodedata
from pathlib import Path

import pytest

from openswx.manufacturing.ecosystem import Vault, VaultError

WINDOWS = ["..\\..\\out\\secret.txt", "C:secret.txt", "v1.oswprt:stream"] if os.name == "nt" else []
BAD = ["../../out/secret.txt", *WINDOWS, "..", ".", "", None, 7, "a/b", "a\0b"]


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "secret.txt").write_text(json.dumps({"properties": {"code": "hidden"}, "link": "Part.oswprt"}), encoding="utf-8")
    v = Vault(tmp_path / "vault")
    for name in ("Part.oswprt", "Rig.oswasm"):
        (tmp_path / name).write_text(json.dumps({"properties": {"code": "plain"}}), encoding="utf-8")
        v.check_in(tmp_path / name)
    return v


def record(v, name, change) -> None:
    file = v.root / name / "meta.json"
    m = json.loads(file.read_text(encoding="utf-8"))
    change(m)
    file.write_text(json.dumps(m), encoding="utf-8")


@pytest.mark.parametrize("bad", [*BAD, "ABSOLUTE"])
def test_the_file_of_a_version(vault, tmp_path, bad):
    bad = str(tmp_path / "out" / "secret.txt") if bad == "ABSOLUTE" else bad
    for name in ("Part.oswprt", "Rig.oswasm"):
        record(vault, name, lambda m: m["versions"][-1].update(file=bad))
        for go in (lambda name=name: vault.get(name, None, tmp_path / "to"), lambda name=name: vault.get(name, 1, tmp_path / "to"),
                   lambda name=name: vault.check_out(name, tmp_path / "to")):
            with pytest.raises(VaultError, match="damaged"):
                go()
    assert not (tmp_path / "to" / "Part.oswprt").exists()
    assert vault.where_used("Part.oswprt") == [] and vault.damaged == ["Rig.oswasm"]
    assert vault.search("hidden") == [] and vault.damaged == ["Part.oswprt", "Rig.oswasm"]


@pytest.mark.parametrize("bad", [*BAD, "Rig.oswasm"])
def test_the_name_in_a_record(vault, tmp_path, bad):
    other = (vault.root / "Rig.oswasm" / "meta.json").read_bytes()
    record(vault, "Part.oswprt", lambda m: m.update(name=bad))
    for go in (lambda: vault.check_out("Part.oswprt", tmp_path / "to"), lambda: vault.change_state("Part.oswprt", "Pending Approval"),
               lambda: vault.history("Part.oswprt")):
        with pytest.raises(VaultError, match="damaged"):
            go()
    assert (vault.root / "Rig.oswasm" / "meta.json").read_bytes() == other
    assert [f["name"] for f in vault.files()] == ["Rig.oswasm"] and vault.damaged == ["Part.oswprt"]
    assert [f["name"] for f in vault.search("plain")] == ["Rig.oswasm"] and vault.damaged == ["Part.oswprt"]
    vault.where_used("Rig.oswasm")
    assert vault.damaged == ["Part.oswprt"]


@pytest.mark.parametrize("text", ["", "no json", "[]", "{}", '{"name": "Part.oswprt", "versions": 5, "state": "Released", "history": []}',
                                  '{"name": "Part.oswprt", "versions": [5], "state": "Released", "history": []}'])
def test_a_record_that_cannot_be_read(vault, tmp_path, text):
    (vault.root / "Part.oswprt" / "meta.json").write_text(text, encoding="utf-8")
    with pytest.raises(VaultError, match="damaged"):
        vault.get("Part.oswprt", None, tmp_path / "to")
    assert [f["name"] for f in vault.search("plain")] == ["Rig.oswasm"] and vault.damaged == ["Part.oswprt"]


def test_a_name_with_an_accent_in_either_form(tmp_path):
    one, two = (unicodedata.normalize(form, "Caf\u00e9.oswprt") for form in ("NFC", "NFD"))
    assert one != two
    v = Vault(tmp_path / "vault")
    (tmp_path / one).write_text("{}", encoding="utf-8")
    v.check_in(tmp_path / one)
    record(v, one, lambda m: m.update(name=two))  # (as a Mac writes it)
    assert v.history(one)["versions"] and v.damaged == []


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file names")
@pytest.mark.parametrize("name", ["a:b.oswprt", "a\\b.oswprt"])
def test_names_that_only_windows_does_not_have(tmp_path, name):
    v = Vault(tmp_path / "vault")
    (tmp_path / name).write_text("{}", encoding="utf-8")
    v.check_in(tmp_path / name)
    assert v.get(name, None, tmp_path / "to").name == name


def lead(link: Path, target: Path) -> None:
    """`link` leads to the folder `target`."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("inside", [True, False])
def test_a_folder_of_the_vault_that_is_a_link(tmp_path, monkeypatch, inside):
    from openswx import session as S
    ws, out = tmp_path / "ws", tmp_path / "out"
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    root = (ws if inside else tmp_path) / "vault"  # (the user may have a vault elsewhere)
    ws.mkdir()
    theirs = Vault(tmp_path / "elsewhere")
    (ws / "Part.oswprt").write_text('{"properties": {"code": "hidden"}}', encoding="utf-8")
    theirs.check_in(ws / "Part.oswprt")
    theirs.check_out("Part.oswprt", tmp_path / "x")
    (theirs.root / "Part.oswprt").rename(out)
    Vault(root)
    lead(root / "Part.oswprt", out)
    S.call("pdm_set_vault", {"path": str(root)}, "ui")
    was = {p.name: p.read_bytes() for p in out.iterdir()}
    (ws / "Part.oswprt").write_text("{}", encoding="utf-8")
    for name, args in (("pdm_check_in", {"path": "Part.oswprt"}), ("pdm_get_version", {"name": "Part.oswprt", "dest_dir": "to"}),
                       ("pdm_check_out", {"name": "Part.oswprt", "dest_dir": "to"}), ("pdm_undo_check_out", {"name": "Part.oswprt"}),
                       ("pdm_history", {"name": "Part.oswprt"}), ("pdm_change_state", {"name": "Part.oswprt", "state": "Pending Approval"})):
        with pytest.raises(S.CommandError, match="leads out of the vault"):
            S.call(name, args, "agent")
    got = S.call("pdm_search", {"text": "hidden"}, "agent")
    assert got["files"] == [] and got["not_read"] == ["Part.oswprt"]
    assert {p.name: p.read_bytes() for p in out.iterdir()} == was and not (ws / "to" / "Part.oswprt").exists()
    assert [f["name"] for f in S.call("pdm_search", {"text": "hidden"}, "ui")["files"]] == ["Part.oswprt"]


@pytest.mark.parametrize("name", ["..", ".", "", "a/b", *(["a\\b", "C:Part.oswprt", "Part.oswprt:stream"] if os.name == "nt" else [])])
def test_a_name_that_is_asked_for(vault, tmp_path, name):
    for go in (lambda: vault.get(name, None, tmp_path / "to"), lambda: vault.history(name)):
        with pytest.raises(VaultError, match="bad file name"):
            go()


def test_an_ordinary_vault_works(vault, tmp_path):
    assert vault.get("Part.oswprt", 1, tmp_path / "to").read_bytes() == (tmp_path / "Part.oswprt").read_bytes()
    assert [f["name"] for f in vault.search("plain")] == ["Part.oswprt", "Rig.oswasm"] and vault.where_used("Part.oswprt") == []
    vault.check_out("Part.oswprt", tmp_path / "to")
    assert vault.history("Part.oswprt")["checked_out"]
