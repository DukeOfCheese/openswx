"""Reference photos: a picture lying on a plane of the part, at real size, to sketch over and to model from. Saved
with the part. Pictures are re-encoded when they come in, so nothing hidden in the file (where it was taken, by
which camera) is kept."""

from __future__ import annotations

import base64
import hashlib
import io
import math

from openswx.commands.support import _plane_spec
from openswx.core.document import DocumentError
from openswx.session import APP, Vec2, command

__all__ = ["add_reference_photo", "edit_reference_photo", "delete_reference_photo", "list_reference_photos"]

MAX_SIDE = 1600  # pixels: larger pictures are scaled down
MAX_PIXELS = 100_000_000
MAX_PHOTOS = 12


def _photos(doc) -> list[dict]:
    if getattr(doc, "photos", None) is None:
        doc.photos = []
    return doc.photos


def usable(p) -> bool:
    """Whether an entry read from a file (anyone's) is a photo this version can show."""
    def nums(v, n):
        return isinstance(v, list) and len(v) == n and all(type(x) in (int, float) and math.isfinite(x) for x in v)
    return (isinstance(p, dict) and isinstance(p.get("id"), str) and isinstance(p.get("jpeg"), str) and isinstance(p.get("plane"), (str, dict))
            and nums(p.get("pixels"), 2) and min(p["pixels"]) > 0 and nums(p.get("center"), 2) and nums([p.get("width")], 1) and p["width"] > 0
            and nums([p.get("rotation", 0.0), p.get("opacity", 0.6)], 2))


def _find(doc, id: str) -> dict:
    for p in _photos(doc):
        if usable(p) and p["id"] == id:
            return p
    raise DocumentError(f"no reference photo {id!r}; list_reference_photos shows the ones there are")


def _read(path: str) -> tuple[str, list[int]]:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise DocumentError("reference photos need the Pillow package (pip install pillow)") from exc
    try:
        with Image.open(path) as im:
            if im.width * im.height > MAX_PIXELS:
                raise DocumentError("the picture is over 100 megapixels: scale it down first")
            im = ImageOps.exif_transpose(im)  # (a phone's pictures are often stored sideways)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", im.size, (255, 255, 255, 255)), im)
            im = im.convert("RGB")
            im.thumbnail((MAX_SIDE, MAX_SIDE))
            clean = Image.new("RGB", im.size)  # (the pixels only: no EXIF, GPS or comments)
            clean.paste(im)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise DocumentError(f"cannot read the picture: {exc}") from exc
    if min(clean.size) < 2:
        raise DocumentError("the picture is too small")
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=85)
    return base64.b64encode(out.getvalue()).decode(), list(clean.size)


def _positive(v: float, what: str) -> float:
    if not (math.isfinite(v) and v > 0):
        raise DocumentError(f"{what} must be over 0")
    return float(v)


def _info(doc, p: dict) -> dict:
    """The photo as it lies in the part, without its picture."""
    from openswx.core.features import FeatureError
    from openswx.core.features._base import resolve_plane
    (w, h), width, (cu, cv) = p["pixels"], p["width"], p["center"]
    s, a = width / w, math.radians(p.get("rotation", 0.0))
    c, n = s * math.cos(a), s * math.sin(a)
    # plane coordinates (u right, v up) of pixel (x right, y down), the photo turned about its middle
    row_u, row_v = [c, n, cu - c * w / 2 - n * h / 2], [n, -c, cv - n * w / 2 + c * h / 2]
    out = {"id": p["id"], "name": p.get("name", ""), "plane": p["plane"] if isinstance(p["plane"], str) else "a face",
           "pixels": [w, h], "size": [round(width, 6), round(h * s, 6)], "center": [cu, cv],
           "rotation": p.get("rotation", 0.0), "opacity": p.get("opacity", 0.6), "visible": not p.get("hidden", False),
           "picture": hashlib.sha256(p["jpeg"].encode()).hexdigest()[:16],
           "mm_per_pixel": s, "pixel_to_plane": [row_u, row_v]}
    try:
        pl = resolve_plane(doc.ctx, p["plane"])
        out["frame"] = {"origin": [*pl.origin], "x": [*pl.x_dir], "y": [*pl.y_dir]}
    except (FeatureError, ValueError):
        out["frame"] = None  # (its plane or face is gone from the model: nowhere to show it)
    return out


def _done(doc, p: dict) -> dict:
    doc.dirty = True
    doc.revision += 1
    return {"photo": _info(doc, p)}


@command(category="view")
def add_reference_photo(path: str, plane: str = "Front", width: float = 100.0, center: Vec2 = (0.0, 0.0),
                        name: str | None = None) -> dict:
    """Put a photo or a scanned drawing (PNG, JPEG, BMP, GIF, TIFF) on a plane of the part, to look at and sketch
    over: it is a picture, not geometry. plane: 'Front', 'Top', 'Right', a reference plane or a flat face. width:
    how wide the whole picture is in mm; when you do not know, leave it and set the scale from something of known
    length in it with edit_reference_photo(known_points, known_length). center: where its middle goes, in the
    plane's sketch coordinates (mm). The picture is saved in the part, scaled to at most 1600 pixels and without
    the camera's data. Returns the photo with its id; list_reference_photos(id) lets you see it. To turn dark
    shapes in a picture into lines instead, use sketch_from_image.
    In a cloud document an agent's call is asked about first ({needs: "inserted_files"}): the user
    answers in the openswx window, then call it again."""
    from pathlib import Path

    from openswx.core.features import FeatureError
    from openswx.core.features._base import resolve_plane
    doc = APP.doc
    if len(_photos(doc)) >= MAX_PHOTOS:
        raise DocumentError(f"a part holds at most {MAX_PHOTOS} reference photos: delete one first")
    _positive(width, "width (mm)")
    spec = _plane_spec(doc, plane)
    try:
        resolve_plane(doc.ctx, spec)
    except FeatureError as exc:
        raise DocumentError(str(exc)) from exc
    jpeg, pixels = _read(path)
    doc._checkpoint()
    used = {p.get("id") for p in _photos(doc) if isinstance(p, dict)}
    n = next(i for i in range(1, MAX_PHOTOS + 2) if f"photo{i}" not in used)
    photo = {"id": f"photo{n}", "name": name or Path(path).stem, "plane": spec, "width": float(width),
             "center": [float(center[0]), float(center[1])], "rotation": 0.0, "opacity": 0.6, "pixels": pixels, "jpeg": jpeg}
    doc.photos = [*_photos(doc), photo]
    return _done(doc, photo)


@command(category="view")
def edit_reference_photo(id: str, known_points: list[Vec2] | None = None, known_length: float | None = None,
                         width: float | None = None, center: Vec2 | None = None, rotation: float | None = None,
                         opacity: float | None = None, visible: bool | None = None) -> dict:
    """Scale, move, turn, fade or hide a reference photo; what you leave out stays as it is. The usual way to scale:
    known_points, two [x, y] pixels of the picture (from its top-left corner, as list_reference_photos(id) shows it),
    and known_length, the real distance between them in mm. Only things about as far from the camera as those two
    points come out at the right size. Otherwise width: the whole picture's width in mm. center: where its middle
    goes in the plane's sketch coordinates (mm). rotation: degrees anticlockwise. opacity: 0 to 1."""
    doc = APP.doc
    p = dict(_find(doc, id))
    if (known_points is None) != (known_length is None):
        raise DocumentError("give known_points and known_length together")
    if known_points is not None:
        if width is not None:
            raise DocumentError("give either width or known_points with known_length")
        if len(known_points) != 2:
            raise DocumentError("known_points is two points, [[x1, y1], [x2, y2]]")
        px = math.dist(known_points[0], known_points[1])
        if px < 1:
            raise DocumentError("the two known points are the same pixel")
        p["width"] = p["pixels"][0] * _positive(known_length, "known_length (mm)") / px
    if width is not None:
        p["width"] = _positive(width, "width (mm)")
    if center is not None:
        p["center"] = [float(center[0]), float(center[1])]
    if rotation is not None:
        p["rotation"] = float(rotation) % 360.0
    if opacity is not None:
        if not 0 <= opacity <= 1:
            raise DocumentError("opacity goes from 0 to 1")
        p["opacity"] = float(opacity)
    if visible is not None:
        p["hidden"] = not visible
    doc._checkpoint()
    doc.photos = [p if usable(q) and q["id"] == id else q for q in doc.photos]
    return _done(doc, p)


@command(category="view")
def delete_reference_photo(id: str) -> dict:
    """Take a reference photo out of the part (sketches drawn over it stay). Undo brings it back."""
    doc = APP.doc
    _find(doc, id)
    doc._checkpoint()
    doc.photos = [q for q in doc.photos if not (usable(q) and q["id"] == id)]
    doc.dirty = True
    doc.revision += 1
    return {"deleted": id, "left": [q["id"] for q in doc.photos if usable(q)]}


@command(mutates=False, category="query")
def list_reference_photos(id: str | None = None) -> dict:
    """The photos the user (or you) put on the part's planes to model from: for each its plane, size in mm, middle,
    rotation, mm_per_pixel, and pixel_to_plane, two rows [a, b, c] that turn a pixel (x right, y down from the
    top-left) into the plane's sketch coordinates: u = a x + b y + c, v = the same with the second row. With an id:
    that photo and the picture itself, to look at. Read shapes and proportions off it, sketch on the same plane at
    those coordinates, and ask the user for a real dimension if the scale has not been set; a photo shows neither
    depth nor hidden sides, so say what you assumed."""
    doc = APP.active_doc
    if id is None:
        return {"photos": [_info(doc, p) for p in getattr(doc, "photos", None) or [] if usable(p)]}
    p = _find(doc, id)
    return {"photo": _info(doc, p), "jpeg_base64": p["jpeg"]}
