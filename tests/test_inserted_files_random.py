"""Random edits of three open parts whose inserted files change, go away, are damaged and come back, also in an earlier
version with its old date, compared with a plain model of which version each part must show (the rules of
test_inserted_files_gone.py). The seeds are fixed."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import os
import random
import shutil

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_inserted_files_gone import AREA, choose, part, ui  # noqa: E402, F401
from test_inserted_shapes import cube_file, error, insert  # noqa: E402
from test_step_files import _set  # noqa: E402

SIZES = range(3, 12)  # each used once in a run, so that the volume tells the version
STEPS = 45


def _part_with(path, inner):
    """A closed part that is the file `inner`, inserted."""
    S.new_part(path.stem)
    insert(str(inner))
    S.save_part(str(path))
    S.APP.documents.clear()
    return path


class Model:
    """Three files, each inside the next one: the first is a cube that changes, the others stay the same."""

    def __init__(self, step: bool):
        self.step = step  # the second file is a STEP file that uses the first
        self.cube, self.there = 0, [True, True, True]  # on the disk: the number of the version (None: damaged)
        self.last = [0, 0, 0, 0]  # the version of the cube in what was read last of each file, and the one found last
        self.had = [{0}, {0}, {0}]  # the versions of the cube that each file was read with
        self.found = 0  # the version of the cube that was found last, for whichever part
        self.damaged = False  # whether it was found damaged since

    def read(self, i: int, last: list):
        """The version that file `i` gives now, None for an error; `last` is brought up to date."""
        if self.there[0]:
            last[3] = self.cube
        for f in range(3):  # (each is what it was with the cube found last, if it was ever read with that one)
            last[f] = last[3] if last[3] in self.had[f] else last[f]
        if not self.there[i]:
            return last[i]
        if i == 0:
            got = self.cube
        elif i == 1 and self.step:
            got = self.cube if self.there[0] else last[1]
        else:
            got = self.read(i - 1, last)
        if got is not None:
            last[i] = got
        return got

    def says(self, i: int, looks: bool, shown) -> set:
        """What the part with file `i` may show after an edit. looks: the edit asks for every file. shown: what it does
        show, which tells whether the files were read."""
        last = list(self.last)
        now = self.read(i, last)
        may = {now}
        if not looks and self.found in self.had[i]:
            may.add(self.found)  # (the version found last, by any part: none that was found before)
        if not looks and self.damaged:
            may.add(None)
        if shown != now and shown == self.found and shown in may:
            self.last[:i + 1] = [shown if shown in had else was for had, was in zip(self.had, self.last[:i + 1], strict=False)]
        if shown == now:
            if not looks and shown == self.found:  # (it does not tell whether the files were looked at)
                last[3] = self.last[3]
            self.last = last
            self.found = self.found if last[3] is None else last[3]
            for f in range(i, 0 if self.step and i else -1, -1):  # (a file of a STEP file is not read on its own)
                if now is None or not self.there[f]:
                    break
                self.had[f].add(now)  # (one that is there is read, also with what is kept of one in it that is gone)
            if now is None:
                self.damaged = True
            elif all(self.there[:i + 1]):
                self.damaged = False
        return may


@pytest.mark.parametrize("step", [False, True])
@pytest.mark.parametrize("seed", (3, 4, 10, 24, 77, 93, 130))
def test_each_part_shows_the_version_it_must(tmp_path, choose, monkeypatch, step, seed):
    rnd, saved = random.Random(seed), tmp_path / "saved"
    if step:
        made = {n: _set(tmp_path / f"v{n}", "main", [2, n], monkeypatch) for n in SIZES}
        versions = {n: m[2] for n, m in made.items()}
        shutil.copytree(tmp_path / "v3", tmp_path / "work")
        files = [tmp_path / "work" / made[3][2].name, tmp_path / "work" / made[3][0].name]
    else:
        versions = {n: cube_file(tmp_path / f"v{n}" / "Cube.oswprt", n) for n in SIZES}
        files = [tmp_path / "work" / "Cube.oswprt"]
        files[0].parent.mkdir()
        shutil.copy2(versions[3], files[0])
        files.append(_part_with(tmp_path / "work" / "Mid.oswprt", files[0]))
    files.append(_part_with(tmp_path / "work" / "Top.oswprt", files[1]))
    saved.mkdir()
    for f in files[1:]:
        shutil.copy2(f, saved / f.name)
    docs = [(part(f), S.APP.active) for f in files]
    first = [len(d._undo) for d, _ in docs]
    every = choose(files[0]) == "always"
    model, volumes, log, left = Model(step), [27], [], list(SIZES[1:])

    def dated():  # (every version has a date of its own, and keeps it)
        os.utime(files[0], ns=(10 ** 18 + len(log) * 10 ** 9,) * 2)

    def kept(n):
        shutil.copy2(files[0], saved / f"version {n}")
    kept(0)

    for _ in range(STEPS):
        i, op = rnd.randrange(3), rnd.choice(
            ["put", "put", "put back", "put back", "delete", "damage", "take away", "bring back", *["before", "after", "undo", "redo", "rebuild"] * 3])
        log.append(f"{op} {i}")
        doc, name = docs[i]
        if op == "put" and left:
            n = left.pop(rnd.randrange(len(left)))
            shutil.copyfile(versions[n], files[0])
            dated()
            volumes.append(n ** 3)
            model.cube, model.there[0] = len(volumes) - 1, True
            kept(model.cube)
        elif op == "put back":
            model.cube, model.there[0] = rnd.randrange(len(volumes)), True
            shutil.copy2(saved / f"version {model.cube}", files[0])
            log[-1] += f" version {model.cube}"
        elif op == "delete":
            files[0].unlink(missing_ok=True)
            model.there[0] = False
        elif op == "damage":
            files[0].write_text("{", encoding="utf-8")
            dated()
            model.cube, model.there[0] = None, True
        elif op == "take away" and i:
            files[i].unlink(missing_ok=True)
            model.there[i] = False
        elif op == "bring back" and i:
            shutil.copy2(saved / files[i].name, files[i])
            model.there[i] = True
        if op not in ("before", "after", "undo", "redo", "rebuild"):
            continue
        ui("activate_document", name=name)
        if op in ("before", "after"):
            ui("edit_feature", name="Boss-Extrude1" if op == "before" else "Boss-Extrude2", params={"depth": rnd.randint(1, 4)})
        elif op == "rebuild" or (len(doc._undo) > first[i] if op == "undo" else doc._redo):
            ui(op)
        else:
            continue
        if model.there[0] and model.cube is None and not all(model.there[1:i + 1]):
            continue  # (a file in between is gone and the cube is damaged: an error and the last shape are both right)
        depth = {f["name"]: f["params"].get("depth") for f in doc.features}
        got = None if error(doc) else doc.body.volume - AREA * depth["Boss-Extrude1"] - 100 * depth["Boss-Extrude2"]
        shown = next((v for v in range(len(volumes)) if got is not None and abs(volumes[v] - got) < 1e-3), None)
        assert got is None or shown is not None, (got, log)
        log[-1] += f" -> {shown}"
        assert shown in (may := model.says(i, every or op == "rebuild", shown)), (shown, may, volumes, "; ".join(log))
