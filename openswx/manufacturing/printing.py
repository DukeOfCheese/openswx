"""3D printing: which of the six axis-aligned ways up suits a body best, and the body turned that way on the bed."""

from __future__ import annotations

import math

from openswx.core.document import DocumentError

UPS = (("+X", (1, 0, 0)), ("-X", (-1, 0, 0)), ("+Y", (0, 1, 0)), ("-Y", (0, -1, 0)), ("+Z", (0, 0, 1)), ("-Z", (0, 0, -1)))
# up -> the turn (axis, degrees) that takes it to +Z, the printer's up
_TURN = {"+X": ((0, 1, 0), -90), "-X": ((0, 1, 0), 90), "+Y": ((1, 0, 0), 90), "-Y": ((1, 0, 0), -90), "+Z": None, "-Z": ((1, 0, 0), 180)}


def orientations(body, overhang_angle: float = 45.0, bed: list[float] | None = None) -> list[dict]:
    """The six ways up, best first: least support, then most on the bed, then lowest (see print_orientation, the
    command). bed: [x, y, z] of the printer; each row then says whether it fits."""
    import numpy as np

    from openswx.core.geom import tessellate
    if not 0 < overhang_angle < 90:
        raise DocumentError("overhang_angle must be between 0 and 90 degrees")
    mesh = tessellate(body, tol=0.02)
    tris = []
    for f in mesh["faces"]:
        v = np.asarray(f["v"], float).reshape(-1, 3)
        t = np.asarray(f["t"], int).reshape(-1, 3)
        if len(t):
            tris.append(v[t])
    if not tris:
        raise DocumentError("the part has no faces to analyse")
    T = np.concatenate(tris)  # (n, 3 corners, 3 coordinates)
    cross = np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0])
    area = np.linalg.norm(cross, axis=1) / 2
    keep = area > 1e-12
    T, cross, area = T[keep], cross[keep], area[keep]
    normal = cross / (2 * area[:, None])
    centre = T.mean(axis=1)
    # the mesh's facets may wind either way: point each normal away from the solid's inside using the volume sign
    if float(np.einsum("ij,ij->i", centre, cross).sum()) < 0:
        normal = -normal
    limit = -math.cos(math.radians(overhang_angle))  # n . up below this: steeper than the angle allows
    out = []
    for label, up in UPS:
        d = np.asarray(up, float)
        h = T @ d  # height of every corner
        base, top = float(h.min()), float(h.max())
        low = h.max(axis=1) - base  # how far the facet's highest corner is above the bed
        nd = normal @ d
        on_bed = (low < 1e-4 * max(top - base, 1.0) + 1e-6) & (nd < -0.999)
        over = (nd < limit) & ~on_bed
        proj = area * np.abs(nd)
        support = float((proj[over] * (h[over].mean(axis=1) - base)).sum())
        size = [float(np.ptp(T[:, :, i])) for i in range(3)]
        axis = int(np.argmax(np.abs(d)))
        footprint = sorted(size[i] for i in range(3) if i != axis)
        row = {"up": label, "height": round(top - base, 4), "bed_contact_area": round(float(area[on_bed].sum()), 4),
               "overhang_area": round(float(area[over].sum()), 4), "support_volume": round(support, 4),
               "footprint": [round(footprint[0], 4), round(footprint[1], 4)]}
        if bed:
            b = sorted(float(x) for x in bed[:2])
            row["fits"] = footprint[0] <= b[0] + 1e-9 and footprint[1] <= b[1] + 1e-9 and (top - base) <= float(bed[2]) + 1e-9
        out.append(row)
    out.sort(key=lambda r: (not r.get("fits", True), r["support_volume"], -r["bed_contact_area"], r["height"]))
    return out


def on_bed(body, up: str):
    """`body` turned so that `up` points up (+Z), resting on z = 0 with its middle at the origin."""
    from build123d import Axis, Location, Vector
    turn = _TURN[up]
    if turn is not None:
        body = body.rotate(Axis((0, 0, 0), turn[0]), turn[1])
    b = body.bounding_box()
    return body.moved(Location(Vector(-(b.min.X + b.max.X) / 2, -(b.min.Y + b.max.Y) / 2, -b.min.Z)))
