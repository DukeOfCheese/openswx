"""Random sequences of what a user does with an assembly and its parts. After every step: no two documents have the same
file, no file changed without being named, a part that is not open shows what its file holds, and what is saved, packed or
recovered shows the same when it is opened again. For a long run: python tests/test_keep_open_random.py SEEDS [FIRST]."""
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from core_helpers import S  # noqa: E402
from openswx.core import sources  # noqa: E402
from openswx.core.assembly import AssemblyDocument  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from openswx.system import recovery  # noqa: E402
from test_keep_open_work import _cube, _file, _rig  # noqa: E402
from test_network_shares import PARTS  # noqa: E402
from test_stored_paths import HOST, share  # noqa: E402,F401  (a fixture)

MARK = "only in the file that is left out"
who = ["ui"]


def ui(name, /, **args):
    return S.call(name, args, who[0])


ACTS = ("context context context edit edit edit undo asm_undo asm_undo asm_undo asm_redo asm_redo move move save_tab save_tab save_as "
        "save_onto rename relocate close_tab close_tab save save save reopen crash crash_asm lose_file back_file drill drill pack "
        "other new insert replace delete autosave batch_fails").split()
# what a step may be refused for, without anything being wrong
FINE = ("nothing to undo", "nothing to redo", "has never been saved to a file", "passes through no component", "is open as", "no component",
        "agent workspace", "already in", "is a mirror", "another document", "(as planned)", "no feature", "place of the open document")


class World:
    def __init__(self, folder: Path, seed: int, far: str | None = None, touched: list | None = None):
        """far: the path of a part that is left out; touched: the paths on a share that were looked at (none may be)."""
        self.far, self.touched, self.asks = far, touched, {"network_shares": {PARTS: "skip"}} if touched is not None else {}
        self.dir, self.rnd, self.log, self.n = folder, random.Random(seed), [], 10
        S.APP.documents.clear()
        block, peg = _file(folder / "parts" / "Block.oswprt", 10), _file(folder / "parts" / "Peg.oswprt", 5)
        _file(folder / "else" / "Block.oswprt", 20)
        more = [_file(folder / "parts" / "Far.oswprt", 4)] if far else []
        self.rig = _rig(folder, block, block, *more, peg)
        if far:
            more[0].unlink()
            data = json.loads(self.rig.read_text(encoding="utf-8"))
            data["components"][2]["file"] = far
            self.rig.write_text(json.dumps(data), encoding="utf-8")
            os.environ["OPENSWX_WORKSPACE" if touched is None else "OPENSWX_DOCUMENTS"] = str(folder.parent if touched is None else folder)
            who[0] = "agent" if touched is None else "ui"
        self.opener = who[0]  # (then the user and the agent take turns, but only the agent opens the assembly)
        self.gone = folder.parent / f"{folder.name}-gone"
        self.open(self.rig)
        self.named: set[str] = set()
        self.returned: set[str] = set()  # files that only opening the assembly again reads: put back from outside, or come to where a
        # recovered part had none

    # ------------------------------------------------------------------------------------------ what is looked at

    def open(self, path) -> None:
        S.call("open_part", {"path": str(path), **self.asks}, self.opener)

    def asm(self):
        return next(d for d in S.APP.documents.values() if getattr(d, "kind", "part") == "assembly")

    def go(self) -> None:
        ui("activate_document", name=S.APP.name_of(self.asm()))

    def parts(self) -> list[str]:
        return [n for n, d in S.APP.documents.items() if getattr(d, "kind", "part") == "part"]

    @staticmethod
    def shown(asm, docs) -> dict:
        return {c.name: round(c.doc(docs).body.volume, 3) for c in asm.components}

    def fresh(self, path) -> AssemblyDocument:
        """The assembly file as another session opens it."""
        asm = AssemblyDocument("fresh")
        asm.path = str(path)
        asm.load_dict(json.loads(Path(path).read_text(encoding="utf-8")))
        asm.refresh_from_files(self.dir.parent if self.opener == "agent" else None)
        return asm

    def same(self, got: dict, want: dict) -> bool:
        waits = {c.name for c in self.asm().components if c.file and str(Path(c.file)).lower() in self.returned
                 and c.linked(S.APP.documents) is None}
        return {k: v for k, v in got.items() if k not in waits} == {k: v for k, v in want.items() if k not in waits}

    def disk(self) -> dict:
        return {str(p.resolve()).lower(): p.read_bytes() for p in self.dir.rglob("*") if p.is_file()}

    # ------------------------------------------------------------------------------------------------- the steps

    def say(self, result: dict) -> dict:
        self.named |= {str(Path(p).resolve()).lower() for p in [result.get("saved"), *result.get("parts", ()), *result.get("files", ())] if p}
        return result

    def deeper(self) -> None:
        self.n += 1
        ui("edit_feature", name="Boss-Extrude1", params={"depth": self.n})

    def to_part(self) -> bool:
        names = self.parts()
        if names:
            ui("activate_document", name=self.rnd.choice(names))
        return bool(names)

    def context(self):
        self.go()
        ui("edit_in_context", component=self.rnd.choice(self.asm().components).name)
        if self.rnd.random() < .5:
            self.deeper()

    def edit(self):
        if self.to_part():
            self.deeper()

    def undo(self):
        ui("undo")
        if S.APP.active_doc.body is None:  # (an assembly shows its copy of an open part with no body, until that is saved and read)
            ui("redo")

    def asm_undo(self, which="undo"):
        self.go()
        was = {c.id: (c.file, c.source) for c in self.asm().components}
        ui(which)
        for c in self.asm().components:
            assert c.id not in was or c.source is not was[c.id][1] or c.file == was[c.id][0], "undo changed a file"

    def asm_redo(self):
        self.asm_undo("redo")

    def move(self):
        self.go()
        self.n += 1
        ui("move_component", name=self.asm().components[-1].name, position=[200 + self.n, 0, 0])

    def save_tab(self):
        self.say(ui("save_part"))

    def save_as(self):
        if self.to_part():
            self.n += 1
            self.say(ui("save_part", path=str(self.dir / "else" / f"New{self.n}.oswprt")))

    def save_onto(self):
        if self.to_part():
            onto = self.rnd.choice(sorted(self.dir.rglob("*.oswprt")))
            taken = [d for d in S.APP.documents.values() if d is not S.APP.active_doc and sources.same_place(onto, d.path)]
            before = onto.read_bytes()
            try:
                self.say(ui("save_part", path=str(onto)))
            except S.CommandError as exc:
                assert taken and "is open as" in str(exc) and onto.read_bytes() == before
            else:
                assert not taken

    def rename(self):
        f = self.rnd.choice(sorted(p for p in self.dir.rglob("*.oswprt")))
        self.n += 1
        e = ui("files_rename", root="local", key=f.relative_to(self.dir).as_posix(), name=f"R{self.n}.oswprt")
        self.named |= {str(f.resolve()).lower(), str((f.parent / e["name"]).resolve()).lower()}

    def relocate(self):
        f = self.rnd.choice(sorted(p for p in self.dir.rglob("*.oswprt")))
        waiting = {c.file for c in self.asm().components if c.file and not c.source.may_be_read()}
        to = "else" if f.parent.name != "else" else "parts"
        e = ui("files_move", root="local", key=f.relative_to(self.dir).as_posix(), to_root="local", to_key=to)
        new = str((self.dir / to / e["name"]).resolve()).lower()
        self.named |= {str(f.resolve()).lower(), new}
        self.returned |= {new for c in self.asm().components if c.file in waiting and str(Path(c.file)).lower() == new}

    def close_tab(self):
        names = self.parts()
        if names:
            ui("close_document", name=self.rnd.choice(names))

    def save(self):
        self.go()
        shown = self.shown(self.asm(), S.APP.documents)
        self.say(ui("save_part"))
        assert self.shown(self.asm(), S.APP.documents) == shown, "saving changed what is shown"
        assert not self.asm().dirty, "unsaved right after saving"
        assert self.same(self.shown(self.fresh(self.asm().path), {}), shown), "stored is not what is shown"

    def reopen(self):
        self.save()
        shown, path = self.shown(self.asm(), S.APP.documents), self.asm().path
        S.APP.documents.clear()
        self.open(path)
        assert self.same(self.shown(self.asm(), S.APP.documents), shown), "reopened is not what was shown"
        self.returned.clear()

    def crash(self, only_assembly=False):
        """Everything is recovered, in any order, or the assembly alone; then saved and opened again."""
        self.go()
        self.move()
        shown = self.shown(self.asm(), S.APP.documents)
        recovery.save_now(S.APP)
        kept = Path(tempfile.mkdtemp(prefix="kept"))
        shutil.copytree(recovery.session_dir(), kept / "1")
        S.APP.documents.clear()
        found, gone = recovery.recovered, recovery.discard
        entries = [{"id": m.stem, "saved": 0, "path": None, **json.loads(m.read_text(encoding="utf-8")),
                    "file": str(next(p for p in m.parent.glob(f"{m.stem}.osw*")))} for m in sorted((kept / "1").glob("*.json"))]
        entries = [e for e in entries if e["kind"] == "assembly" or not only_assembly]
        self.rnd.shuffle(entries)
        recovery.recovered, recovery.discard = lambda: entries, lambda i=None: 1
        try:
            for e in entries:
                ui("recover_document", id=e["id"])
        finally:
            recovery.recovered, recovery.discard = found, gone
            shutil.rmtree(kept, ignore_errors=True)
        assert self.shown(self.asm(), S.APP.documents) == shown, "recovered is not what was shown"
        if only_assembly:
            self.reopen()

    def crash_asm(self):
        self.crash(only_assembly=True)

    def lose_file(self):
        f = self.dir / "parts" / "Block.oswprt"
        if f.exists() and not self.gone.exists():
            self.named.add(str(f.resolve()).lower())
            f.rename(self.gone)
            if self.rnd.random() < .5 and sources.owner(S.APP.documents, f) is None:
                self.say(ui("save_part")) if S.APP.active_doc.path else None
                ui("close_document", name=S.APP.name_of(self.asm())) if not self.asm().dirty else None
                if not any(getattr(d, "kind", "part") == "assembly" for d in S.APP.documents.values()):
                    self.open(self.rig)

    def back_file(self):
        f = self.dir / "parts" / "Block.oswprt"
        if self.gone.exists() and not f.exists():
            self.named.add(str(f.resolve()).lower())
            self.gone.rename(f)
            self.returned.add(str(f.resolve()).lower())

    def drill(self):
        self.go()
        ui("hole_series", position=[0, 2.5, -2.5], direction=[1, 0, 0], diameters=[1])

    def pack(self):
        self.go()
        out = Path(tempfile.mkdtemp(prefix="pack", dir=self.dir.parent))
        try:
            ui("pack_and_go", folder=str(out))
            assert self.shown(self.fresh(next(out.glob("*.oswasm"))), {}) == self.shown(self.asm(), S.APP.documents), "packed is not what is shown"
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def other(self):
        ui("open_part", path=str(self.rnd.choice(sorted(self.dir.rglob("*.oswprt")))))

    def new(self):
        self.n += 1
        _cube("Block", self.n)

    def insert(self):
        self.go()
        source = self.rnd.choice([*self.parts(), *map(str, sorted(self.dir.rglob("*.oswprt")))])
        ui("insert_component", source=source, position=[0, 100 + self.n * 50, 0])

    def replace(self):
        self.go()
        ui("replace_component", name=self.asm().components[0].name, source=self.rnd.choice([*self.parts(), *map(str, sorted(self.dir.rglob("*.oswprt")))]))

    def delete(self):
        self.go()
        if len(self.asm().components) > 2:
            ui("delete_component", name=self.asm().components[-1].name)

    def autosave(self):
        before = {n: json.dumps(d.to_dict()) for n, d in S.APP.documents.items()}
        recovery.save_now(S.APP)
        assert {n: json.dumps(d.to_dict()) for n, d in S.APP.documents.items()} == before, "the autosave changed a document"

    def batch_fails(self):
        self.go()
        shown, tabs = self.shown(self.asm(), S.APP.documents), list(S.APP.documents)
        files = [c.file for c in self.asm().components]
        with pytest.raises(S.CommandError):
            ui("batch", commands=[{"name": "edit_in_context", "args": {"component": self.asm().components[0].name}},
                                  {"name": "edit_feature", "args": {"name": "Boss-Extrude1", "params": {"depth": 77}}},
                                  {"name": "delete_feature", "args": {"name": "nothing"}}])
        assert self.shown(self.asm(), S.APP.documents) == shown and list(S.APP.documents) == tabs
        assert [c.file for c in self.asm().components] == files

    # ----------------------------------------------------------------------------------------------------- the rules

    def step(self) -> None:
        act = self.rnd.choice(ACTS)
        if self.opener == "agent":
            who[0] = self.rnd.choice(["agent", "ui"])
        if act.startswith("crash") and who[0] == "agent":
            return
        self.log.append(act)
        self.named, before = set(), self.disk()
        try:
            getattr(self, act)()
        except S.CommandError as exc:
            assert any(x in str(exc) for x in FINE), str(exc)
            wrote = str(exc).partition("these part files were: ")[2]
            self.named |= {str(Path(p).resolve()).lower() for p in wrote.split(", ") if p}
        now = self.disk()
        if self.far:
            assert not self.touched, f"looked at {self.touched}"
            held = [*(p.decode("utf-8", "replace") for p in now.values()), *(json.dumps(d.to_dict()) for d in S.APP.documents.values())]
            assert not any(MARK in text for text in held), "a part that was left out was read"
        changed = {p for p in {*before, *now} if before.get(p) != now.get(p)}
        assert changed <= self.named, f"changed without a word: {changed - self.named}"
        docs = [d for d in S.APP.documents.values() if d.path]
        assert not [d.path for i, d in enumerate(docs) for e in docs[:i] if sources.same_place(d.path, e.path)], "two documents have one file"
        for c in self.asm().components:
            if c.linked(S.APP.documents) is None and c.file and not sources.same_place(c.file, self.far) and Path(c.file).exists() and not c.source.unsaved and not c.missing \
                    and str(Path(c.file)).lower() not in self.returned:
                held = PartDocument.open(c.file).body.volume
                assert c.doc(S.APP.documents).body.volume == pytest.approx(held, abs=1e-3), f"{c.name} shows something else than its file"


def _run(folder: Path, seed: int, steps: int, *left_out) -> None:
    folder.mkdir(parents=True)
    os.environ["OPENSWX_DOCUMENTS"] = str(folder)
    world = World(folder.resolve(), seed, *left_out)
    ui("files_roots")
    for _ in range(steps):
        try:
            world.step()
        except Exception as exc:
            raise AssertionError(f"seed {seed}: {type(exc).__name__}: {exc}\n{world.log}") from exc


@pytest.mark.parametrize("seed", range(6))
def test_random_work_loses_nothing(tmp_path, monkeypatch, seed):
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path))
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    recovery.clean_exit()
    recovery._state["stop"].clear()
    try:
        _run(tmp_path / "work", seed, 25)
    finally:
        recovery.clean_exit()


@pytest.mark.parametrize("seed", range(int(os.environ.get("RANDOM_FIRST", 0)), int(os.environ.get("RANDOM_FIRST", 0)) + int(os.environ.get("RANDOM_SEEDS", 3))))
@pytest.mark.parametrize("where", ["share", "workspace"])
def test_random_work_with_a_part_that_is_left_out(tmp_path, monkeypatch, share, seed, where):  # noqa: F811
    """The same with a part on a share the user left out, and by an agent and the user in turn, with one outside the workspace."""
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path))
    monkeypatch.setenv("OPENSWX_WORKSPACE", "")
    file = (share.folder if where == "share" else tmp_path / "far") / "Far.oswprt"
    S.APP.documents.clear()
    _file(file, 9)
    data = json.loads(file.read_text(encoding="utf-8"))
    file.write_text(json.dumps({**data, "properties": {"Note": MARK}}), encoding="utf-8")
    recovery.clean_exit()
    recovery._state["stop"].clear()
    share.touched.clear()
    try:
        _run(tmp_path / "ws" / "work", seed, 40, *((HOST + "/Far.oswprt", share.touched) if where == "share" else (str(file),)))
    finally:
        who[0] = "ui"
        recovery.clean_exit()


if __name__ == "__main__":
    first, bad = int(sys.argv[2]) if len(sys.argv) > 2 else 0, 0
    for k in range(first, first + int(sys.argv[1])):
        base = Path(tempfile.mkdtemp(prefix="rnd"))
        os.environ["OPENSWX_HOME"] = str(base / "home")
        try:
            _run(base / "work", k, 40)
        except AssertionError as e:
            bad += 1
            print(str(e)[:900], flush=True)
        finally:
            recovery.clean_exit()
            recovery._state["stop"].clear()
            S.APP.documents.clear()
            shutil.rmtree(base, ignore_errors=True)
    print(f"seeds {first} to {first + int(sys.argv[1]) - 1}: {bad} bad")
