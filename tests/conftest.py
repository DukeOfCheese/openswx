import os

# tests read and rebuild files afresh: results cached on disk by earlier runs must not answer for them
import tempfile

# the user's own openswx folder (settings, token, custom materials, logs) is not the tests' to read or write
os.environ.setdefault("OPENSWX_HOME", tempfile.mkdtemp(prefix="openswx-tests-"))
os.environ.setdefault("OPENSWX_PAGE_KEY", "page-key-of-the-tests-0123456789abcdefghijklmnopq")  # (the UI tests' links carry it)
os.environ.setdefault("OPENSWX_CACHE", "off")
os.environ.setdefault("OPENSWX_ISOLATE", "off")  # (readers run in-process: a child per file would triple the run time)
os.environ.setdefault("OPENSWX_PLUGINS", "off")  # (plugins installed on this machine are not under test)
os.environ.setdefault("OPENSWX_AUTOSAVE", "off")
os.environ.setdefault("OPENSWX_TRAY", "off")  # (no tray icons from processes the tests start)
os.environ.setdefault("OPENSWX_SHOW_HOME", "0")  # (the window opens on the editor, as the UI tests expect; test_ui_home turns it on)
os.environ.setdefault("OPENSWX_LOG", "off")  # (test runs do not write to the user's application log)  # (no autosave thread or recovery files from test runs)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_application():
    """Every test starts with no open documents: a part left open by one test must not be picked up by name
    (insert_component("Plate")) in the next."""
    from openswx import session as S
    S.APP.documents.clear()
    S.APP.active = None
    S.APP.context = None
    S.APP.macro = None
    yield
    import sys
    autosave = sys.modules.get("openswx.system.autosave")
    if autosave is not None:  # (no autosave write, nor its read of the settings, runs on behind the next test)
        assert autosave.cancel_all(10), "an autosave write did not finish"


def pytest_configure(config):
    """Under pytest-xdist (-n), each test file runs on one worker, its tests in order (the live collaboration tests
    share one server per file and their steps follow each other)."""
    if getattr(config.option, "dist", None) == "load":
        config.option.dist = "loadfile"
