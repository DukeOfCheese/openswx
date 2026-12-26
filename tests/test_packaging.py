"""The release packages: the portable zip holds the licence and the notices, the installer installs each once."""
import importlib.util
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_windows_zip_holds_the_licence_and_the_notices(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("packaging_build", ROOT / "packaging" / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    app = tmp_path / "openswx"
    app.mkdir()
    (app / "openswx.exe").write_bytes(b"")  # (stands in for what PyInstaller makes)
    monkeypatch.setattr(build, "DIST", tmp_path)
    monkeypatch.setattr(build, "ISCC", [])  # (no installer: only the zip)
    build.build_windows("0.0.0", True)
    with zipfile.ZipFile(tmp_path / "openswx-0.0.0-win64.zip") as z:
        for name in ("LICENSE", "NOTICE"):
            assert z.read(f"openswx/{name}.txt") == (ROOT / name).read_bytes()


def test_the_installer_installs_each_of_them_once():
    script = (ROOT / "packaging" / "openswx.iss").read_text(encoding="utf-8")
    lines = [ln for ln in script.splitlines() if ln.startswith("Source:")]
    for name in ("LICENSE", "NOTICE"):
        assert sum(f'DestName: "{name}.txt"' in ln for ln in lines) == 1
    folder, = (ln for ln in lines if r"{#SourceDir}\*" in ln)  # (the app folder has the zip's copies at its top)
    assert re.search(r'Excludes: "([^"]*)"', folder)[1].split(",") == [r"\LICENSE.txt", r"\NOTICE.txt"]
