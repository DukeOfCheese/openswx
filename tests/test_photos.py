"""Reference photos: a picture on a plane at real size (commands/photos.py)."""
import base64
import io
import math

import pytest

from openswx import session as S

Image = pytest.importorskip("PIL.Image")


@pytest.fixture
def picture(tmp_path):
    """400 x 200, white, with a black square whose corners are pixels (100, 50) and (200, 150), and GPS data."""
    im = Image.new("RGB", (400, 200), "white")
    im.paste("black", (100, 50, 200, 150))
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    exif.get_ifd(0x8825)[2] = (33.0, 55.0, 0.0)
    p = tmp_path / "bracket.jpg"
    im.save(p, exif=exif, quality=95)
    return str(p)


def at(photo, x, y):
    return [a * x + b * y + c for a, b, c in photo["pixel_to_plane"]]


def test_scale_from_a_known_length(picture):
    S.new_part("P")
    p = S.add_reference_photo(picture, plane="Top", width=80)["photo"]
    assert p["id"] == "photo1" and p["name"] == "bracket" and p["size"] == [80, 40] and p["pixels"] == [400, 200]
    assert at(p, 0, 200) == pytest.approx([-40, -20]) and at(p, 400, 0) == pytest.approx([40, 20])
    # the square is 25 mm: its corners come out 25 mm apart, and the middle stays where it was
    p = S.edit_reference_photo("photo1", known_points=[[100, 50], [200, 50]], known_length=25)["photo"]
    assert p["mm_per_pixel"] == pytest.approx(0.25) and p["size"] == [100, 50]
    assert math.dist(at(p, 100, 50), at(p, 200, 150)) == pytest.approx(25 * math.sqrt(2))
    assert at(p, 200, 100) == pytest.approx([0, 0])


def test_turned_and_moved(picture):
    S.new_part("P")
    S.add_reference_photo(picture, width=400)
    p = S.edit_reference_photo("photo1", rotation=90, center=[10, 5], opacity=0.3)["photo"]
    assert at(p, 200, 100) == pytest.approx([10, 5])
    assert at(p, 400, 100) == pytest.approx([10, 205])  # its right side now points up
    assert at(p, 200, 0) == pytest.approx([-90, 5])  # and its top to the left
    assert p["opacity"] == 0.3 and p["frame"]["x"] == [1, 0, 0]


def test_the_picture_keeps_no_camera_data(picture):
    S.new_part("P")
    S.add_reference_photo(picture)
    raw = base64.b64decode(S.list_reference_photos("photo1")["jpeg_base64"])
    im = Image.open(io.BytesIO(raw))
    assert b"SecretCamera" not in raw and not im.getexif()
    assert im.size == (400, 200) and im.convert("L").getpixel((150, 100)) < 20 and im.convert("L").getpixel((20, 20)) > 235


def test_a_sideways_phone_picture_and_a_big_one(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6  # (stored turned: shown 90 degrees clockwise)
    Image.new("RGB", (4000, 2000), "red").save(tmp_path / "phone.jpg", exif=exif)
    S.new_part("P")
    assert S.add_reference_photo(str(tmp_path / "phone.jpg"))["photo"]["pixels"] == [800, 1600]


def test_saved_undone_and_deleted(picture, tmp_path):
    S.new_part("P")
    S.add_reference_photo(picture, width=80)
    S.save_part(str(tmp_path / "p.oswprt"))
    S.edit_reference_photo("photo1", visible=False)
    assert S.list_reference_photos()["photos"][0]["visible"] is False
    S.undo()
    assert S.list_reference_photos()["photos"][0]["visible"] is True
    S.delete_reference_photo("photo1")
    assert S.list_reference_photos() == {"photos": []} and "reference_photos" not in S.get_model()
    S.undo()
    assert S.get_model()["reference_photos"] == ["photo1"]
    S.close_document()
    S.open_part(str(tmp_path / "p.oswprt"))
    p = S.list_reference_photos("photo1")
    assert p["photo"]["size"] == [80, 40] and len(p["jpeg_base64"]) > 500


def test_what_is_refused(picture, tmp_path):
    S.new_part("P")
    (tmp_path / "x.png").write_bytes(b"not a picture")
    for args, words in (({"path": str(tmp_path / "x.png")}, "cannot read"), ({"path": picture, "width": 0}, "over 0"),
                        ({"path": picture, "plane": "Nowhere"}, "unknown plane")):
        with pytest.raises(S.CommandError, match=words):
            S.add_reference_photo(**args)
    S.add_reference_photo(picture)
    for args, words in (({"known_points": [[0, 0], [1, 1]]}, "together"), ({"opacity": 2}, "0 to 1"),
                        ({"known_points": [[5, 5], [5, 5]], "known_length": 3}, "same pixel")):
        with pytest.raises(S.CommandError, match=words):
            S.edit_reference_photo("photo1", **args)
    with pytest.raises(S.CommandError, match="no reference photo"):
        S.edit_reference_photo("photo9", width=5)


def test_a_file_with_broken_photos_opens(picture):
    S.new_part("P")
    S.add_reference_photo(picture)
    doc = S.APP.doc
    d = doc.to_dict()
    d["photos"] = [7, {"id": "photo2"}, {**d["photos"][0], "pixels": [0, 0]}, d["photos"][0]]
    doc.load_dict(d)
    assert [p["id"] for p in S.list_reference_photos()["photos"]] == ["photo1"] == S.get_model()["reference_photos"]


def test_agents_get_the_picture(picture):
    import asyncio

    from mcp import Client

    from openswx.server.mcp_server import build_mcp
    S.new_part("P")
    S.add_reference_photo(picture)

    async def go():
        async with Client(build_mcp("core")) as c:
            before = [t.name for t in (await c.list_tools()).tools]
            await c.call_tool("enable_toolset", {"name": "document"})
            r = await c.call_tool("list_reference_photos", {"id": "photo1"})
            return before, [t.name for t in (await c.list_tools()).tools], r.content
    before, after, content = asyncio.run(go())
    assert "list_reference_photos" not in before and {"list_reference_photos", "add_reference_photo"} <= set(after)
    assert [x.type for x in content] == ["text", "image"] and content[1].mime_type == "image/jpeg"
    assert "jpeg_base64" not in content[0].text
