"""The shape of an inserted part (Insert Part, Mirror Part) stored in the part it was inserted into.

An `insert_part` feature names a file, and a local part follows that file. In a cloud part the shape itself is stored,
because the file is on one person's computer: beside its `params` the feature then has

    "stored_shape": [{"brep": <the shape, as an Imported feature has it>, "path": <the file it was read from>,
                      "warning": <what the reader said about it, when it said something: files by name only>}]

A list, though there is only one: the collaboration engine sends a map key by key and a list without ids whole
(collab/patch.py), and of two updates at the same time one must win with its shape, file and warning together.

The shape is as it was read, before position, rotation and mirror. A feature with this key is built from it and its file
is never looked at, by anyone. The key with None in it means that there is no shape: the feature came out of a cloud part
that has none stored. It is an error that says what to do, also in a local copy.

The key is not among the parameters because Edit Feature in openswx 0.8.0 and older replaces those as a whole.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import threading
from contextlib import contextmanager, nullcontext

KEY = "stored_shape"
MAX_WARNING = 2000  # characters of a stored warning that are shown
MAX_SHOWN = 100_000  # paths remembered for an open document
_LOG = logging.getLogger("openswx")
_now = threading.local()  # .given: the file that the command running on this thread was given
# the folders of a full path in a sentence: C:\..., \\server\... and /...
_FOLDERS = re.compile(r"""(?<!\w)[A-Za-z]:[\\/]+(?:[^\\/:*?"<>|\n]+[\\/]+)*"""
                      r"""|(?<![\w.\\/])(?:[\\/]{2,}|/)(?=[^\s\\/])(?:[^\\/:*?"<>|\n]+[\\/]+)+""")


def inserted(f) -> bool:
    return isinstance(f, dict) and f.get("type") == "insert_part"


def holds(f: dict) -> bool:
    """Whether the feature has a shape of its own (one that can be read or not)."""
    return f.get(KEY) is not None


def _parts(stored) -> dict:
    """The {brep, path, warning} in a stored shape; empty when it is damaged."""
    return stored[0] if isinstance(stored, list) and len(stored) == 1 and isinstance(stored[0], dict) else {}


def file_name(path) -> str:
    """The name of the file `path`, to show: only the text is looked at."""
    from openswx.system.shareask import shown
    name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
    return shown(name) if name else "its file"


def names_only(text: str, paths=()) -> str:
    """`text` with files named without their folders. paths: some that it may have in it."""
    for p in sorted({str(p) for p in paths}, key=len, reverse=True):
        text = text.replace(p, file_name(p))
    return _FOLDERS.sub("", text)


def paths_in(ctx) -> list:
    """The files that were read, or gave nothing, for a rebuild."""
    return [f for f, _ in (*ctx.files, *ctx.lacks)]


def not_stored(path) -> str:
    return f"the shape is not stored in this part: use Update from File on a computer that has {file_name(path)}"


def encoded(shape) -> str:
    """`shape` as a string: the same for the same shape, whether it was displayed before or not."""
    from openswx.core.features import encode_shape
    from openswx.core.geom import own_copy
    return encode_shape(own_copy(shape))


class NotAsked(ValueError):
    """Reading a file took others along that the user has not been asked about: `files`."""

    def __init__(self, path, files: list[str]):
        super().__init__(f"{file_name(path)} uses {file_name(files[0])}, which was left out")
        self.files = files


@contextmanager
def giving(path):
    """A command was given the file `path`, which `store` then takes as it is."""
    before = getattr(_now, "given", None)
    _now.given = path
    try:
        yield
    finally:
        _now.given = before


def is_given(path) -> bool:
    """Whether the command being run was given the file `path` (`giving`)."""
    return path == getattr(_now, "given", None)


def _use(path: str, feature: str, used: str, part: str, whose) -> dict:
    from openswx.system import shares
    return {"path": path, "name": file_name(path), "key": shares.inserted_key(whose[0], feature, path), "used": used, "part": part}


def _with(path: str) -> str:
    """What stands for the feature's id where the file `path` itself names another one (a STEP file, for example)."""
    return f"in:{path}"


def _names_in(path: str) -> list[tuple[str, str, str]]:
    """[(what names it, that one's id, file)] of the files that the file `path` takes along. One that cannot be read has
    none: it gives no shape either."""
    from openswx.core.advanced import _load_part
    from openswx.system.shareask import shown
    ext = os.path.splitext(path)[1].lower()
    out = []
    try:
        if ext in (".oswprt", ".oswlib"):
            with open(path, "rb") as fh:
                d = json.loads(fh.read().decode("utf-8"))
            for f in d["features"]:
                if inserted(f) and KEY not in f and path_of(f):
                    out.append((shown(str(f.get("name"))), f.get("id"), path_of(f)))
        elif ext in (".step", ".stp"):
            with open(path, "rb") as fh:
                last, others = b"", False
                while not others and (piece := fh.read(1 << 20)):
                    others = b"DOCUMENT_FILE" in last + piece
                    last = piece[-20:]
            out = [(file_name(path), _with(path), f) for f, _ in _load_part(path)[1]] if others else []
    except Exception:  # noqa: BLE001 - whatever is wrong with the file: reading it says so
        _LOG.debug("not looked through: an inserted file", exc_info=True)
    return out


def taken(path, feature, name: str, part: str, whose, given: bool = False, known=()) -> tuple[set, list[dict]]:
    """What storing the shape of the file `path` takes along, for the inserted part `name` (its id: `feature`) of `part`
    (which one that is: `whose`, shares.whose): (the files that the user gave on this computer, those that they did not: see system/insertask.py). A file they did not
    give is not opened to see what it names, unless it is one of `known`, the files that are shown already. given: they
    gave `path` just now. A file inside another one counts as given when it was given for that one, too."""
    from openswx.core.advanced import _as_it_is
    from openswx.system import insertask, shares
    from openswx.system.shareask import shown
    ours, asks, seen = set(), [], set()
    top = f"{shown(name)} in {shown(part)}"
    todo = [(path, feature, top, given, whose)]
    while todo:
        path, feature, used, given, of = todo.pop(0)
        if not isinstance(path, str):
            continue
        real = shares.ordinary(path)
        now = _as_it_is(real)
        insertask.along(real, now)
        if not isinstance(now, tuple):
            continue  # (not there, or not to be read here: it gives nothing)
        if given or shares.gave_inserted(of, feature, path):
            ours.add(real)
        else:
            asks.append(_use(path, feature, used, top, whose))
            if real not in known:
                continue
        if real not in seen:
            seen.add(real)
            todo += [(inner, id_, f"{who} in {file_name(path)}" if who != file_name(path) else who, False,
                      (*whose, shares.of_file(real)))
                     for who, id_, inner in _names_in(real)]
    return ours, asks


def not_given(content, part: str, whose, known=()) -> list[dict]:
    """The files that the shapes of the local part `content` (`whose`: shares.whose) would take into the Cloud and the user
    did not give."""
    feats = content.get("features") if isinstance(content, dict) else None
    out = []
    for f in feats if isinstance(feats, list) else ():
        if inserted(f) and KEY not in f:
            out += taken(path_of(f), f.get("id"), str(f.get("name")), part, whose, known=known)[1]
    return out


def store(path, name: str, doc) -> list[dict]:
    """The shape of the file `path` to store in the open part `doc` for the inserted part `name`, read now. The user is asked first when
    it takes files along that they did not give (session.Asks: nothing was done)."""
    from openswx.core.advanced import _as_it_is
    from openswx.core.features import FeatureError
    from openswx.system import insertask, shares
    from openswx.system.shareask import shown
    real = doc.__dict__.get("_stands_in", doc)
    if isinstance(path, str) and _as_it_is(shares.ordinary(path)) is None:  # (nothing to ask about)
        raise FeatureError(f"no file {shown(file_name(path))}")
    whose, meta = shares.whose(doc), getattr(getattr(real, "_collab", None), "meta", None) or {}
    ours, asks = taken(path, "", name, doc.name, whose, given=is_given(path))
    goes = insertask.adding(real, list(dict.fromkeys([path, *sorted(ours), *(u["path"] for u in asks)]))) \
        if isinstance(path, str) and getattr(real, "_collab", None) is not None else None
    insertask.check(asks, without=False, project=meta.get("project_name"), goes=goes)
    try:
        return read(path, ours=ours, whose=whose)
    except NotAsked as exc:  # (a file that names others in a way that shows only as it is read)
        top = f"{shown(name)} in {shown(doc.name)}"
        insertask.check([_use(f, _with(path), file_name(path), top, whose) for f in exc.files], without=False,
                        project=meta.get("project_name"))
        raise


def read(path, again: bool = True, ours=None, whose=()) -> list[dict]:
    """The part file `path`, with the part files in it, as a feature stores it. again: read now, whatever was read before;
    otherwise only when it has changed since. ours: the files it may take along (`taken`, with `whose`; those that are
    there now); NotAsked when it takes others.
    The rules for reading an inserted part's file apply."""
    from openswx.core.advanced import _load_part_body, only_from_disk, reading_again
    from openswx.core.features import Ctx, FeatureError
    from openswx.system import shares
    ctx = Ctx()
    try:
        with reading_again() if again else nullcontext(), only_from_disk() if ours is not None else nullcontext():
            body = _load_part_body(path, ctx, "")
    except FeatureError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever a reader or the kernel makes of the file (as in a rebuild)
        raise FeatureError(f"{file_name(path)} could not be read: {exc}") from exc
    if ours is not None and (more := [f for f, _ in ctx.files if f not in ours and not shares.gave_inserted(whose, _with(path), f)]):
        raise NotAsked(path, more)
    warning = ctx.info.get("", {}).get("warning")
    return [{"brep": encoded(body), "path": path, **({"warning": names_only(warning, paths_in(ctx))} if warning else {})}]


def same(a, b) -> bool:
    """Whether two stored shapes are one shape, read with the same result."""
    a, b = _parts(a), _parts(b)
    return bool(a) and bool(b) and all(a.get(k) == b.get(k) for k in ("brep", "warning"))


def fits(f: dict) -> bool:
    """Whether the shape stored in the feature is the one of the file it names (`shape_of` says so when it is not)."""
    return _parts(f.get(KEY)).get("path") == path_of(f)


def shape_of(stored, path) -> tuple:
    """(the shape in `stored`, what to tell the user or None). `path`: the file the feature names, compared as text
    only. What is stored can come from anyone who edits the cloud part: FeatureError when it is no shape."""
    from openswx.core.features import FeatureError, decode_shape
    if stored is None:
        raise FeatureError(not_stored(path))
    parts = _parts(stored)
    text = parts.get("brep")
    try:
        if not isinstance(text, str) or not text:
            raise ValueError("no text")
        base64.b64decode(text, validate=True)
        shape = decode_shape(text)
        solid = bool(shape.solids())
    except (binascii.Error, ValueError, RuntimeError, OSError, AttributeError, TypeError) as exc:
        raise FeatureError(f"the stored shape is damaged: use Update from File on a computer that has {file_name(path)}") from exc
    if not solid:
        raise FeatureError(f"the stored shape of {file_name(path)} has no solid body")
    said, source = parts.get("warning"), parts.get("path")
    said = said[:MAX_WARNING] if isinstance(said, str) and said else None
    if isinstance(path, str) and source != path:  # (an older openswx changed the file, or two people did at once)
        of = file_name(source) if isinstance(source, str) else "another file"
        of = "another file of that name" if of == file_name(path) else of
        said = " ".join(filter(None, [said, f"This is the shape of {of}, not of {file_name(path)}: use Update from File to "
                                            f"store the right one."]))
    return shape, said


def with_shapes(content: dict, said: list[str], whose) -> dict:
    """`content`, a local part (`whose`: shares.whose) about to become a cloud part, with the shape of each inserted part that has none yet. One
    whose file cannot be read stays as it is, and `said` gets a sentence that names it; so does one that would take a
    file along that the user did not give and does not send (`not_given`). What a shape was read without is said too. `content` is not changed. A file that many parts
    use is read once."""
    from openswx.core.features import FeatureError
    feats = content.get("features")
    if not isinstance(feats, list):
        return content
    out, new = list(feats), False
    for i, f in enumerate(feats):
        if not inserted(f) or f.get(KEY) is not None:
            continue
        try:
            if KEY in f:
                raise FeatureError(not_stored(path_of(f)))
            ours, asks = taken(path_of(f), f.get("id"), "", "", whose)
            if asks:
                raise FeatureError(f"{asks[0]['name']} was left out" if asks[0]["path"] == path_of(f) else
                                   f"{file_name(path_of(f))} uses {asks[0]['name']}, which was left out")
            shape = read(path_of(f), again=False, ours=ours, whose=whose)
            out[i], new = {**f, KEY: shape}, True
            if warning := shape[0].get("warning"):  # (a file inside it is missing, for example)
                said.append(f"{f.get('name')}: {warning}")
        except Exception as exc:  # noqa: BLE001 - one file never keeps the part out of the Cloud
            _LOG.info("the shape of an inserted part was not stored", exc_info=True)
            said.append(_left(f, str(exc)))
    return {**content, "features": out} if new else content


def _hash(path: str) -> bytes:
    return hashlib.blake2b(path.encode("utf-8", "surrogatepass"), digest_size=16).digest()


def note_paths(doc) -> None:
    """Remember the files that the inserted parts of the cloud part `doc` name now (`was_shown`), for as long as it is
    open and for all its features together: a feature can be deleted and another one made with its name."""
    shown = doc.__dict__.setdefault("_shown_paths", set())
    for f in doc.features:
        if inserted(f) and (path := path_of(f)) and len(shown) < MAX_SHOWN:
            shown.add(_hash(path))


def note_given(doc, path) -> None:
    """A command of this session gave an inserted part of `doc` the file `path`."""
    if isinstance(path, str):
        doc.__dict__.setdefault("_given_paths", set()).add(_hash(path))


def was_shown(doc, f: dict, path) -> bool:
    """Whether `path` is a file that an inserted part of the cloud part `doc` named before, not the one that `f` names now,
    and not one that this session gave. (With too many to remember, any path may be one.)"""
    if not isinstance(path, str) or path == path_of(f) or _hash(path) in doc.__dict__.get("_given_paths", ()):
        return False
    shown = doc.__dict__.get("_shown_paths", ())
    return _hash(path) in shown or len(shown) >= MAX_SHOWN


def path_of(f: dict) -> str | None:
    """The file that the feature names, or None when it names none."""
    params = f.get("params")
    path = params.get("path") if isinstance(params, dict) else None
    return path if isinstance(path, str) else None


def _left(f: dict, why: str) -> str:
    end = "" if "Update from File" in why else ". Use Update from File on a computer that has the file"
    return f"{f.get('name')} has no shape in the cloud part: {why}{end}."


def detached(content):
    """`content` of a cloud part (or of an assembly with the parts in it) for use outside: an inserted part without a
    stored shape is marked as such, so the path in it is not followed here either. `content` is not changed, and is
    returned itself when there is nothing to mark."""
    if not isinstance(content, dict):
        return content
    out = content
    feats = content.get("features")
    if isinstance(feats, list) and any(inserted(f) and KEY not in f for f in feats):
        out = {**out, "features": [{**f, KEY: None} if inserted(f) and KEY not in f else f for f in feats]}
    comps = content.get("components")
    if isinstance(comps, list):
        new = [{**c, "part": detached(c["part"])} if isinstance(c, dict) and isinstance(c.get("part"), dict) else c for c in comps]
        if any(isinstance(a, dict) and a.get("part") is not b.get("part") for a, b in zip(comps, new)):
            out = {**out, "components": new}
    return out


def described(f: dict) -> dict:
    """The feature as it is shown to the page and to agents: the stored shape by its size, never the text of it."""
    if KEY not in f:
        return f
    text = _parts(f[KEY]).get("brep")
    return {**{k: v for k, v in f.items() if k != KEY}, "stored": holds(f),
            **({"stored_size": len(text)} if isinstance(text, str) else {})}


def digest(f: dict) -> str | None:
    """A short text that differs when the stored shape does, to compare parts."""
    text = _parts(f.get(KEY)).get("brep")
    return "stored " + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12] if isinstance(text, str) else None
