"""Build it: from the model to the thing. The parts to make and to buy, how to print the ones to make, the order to
put them together in, and the files for it."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from openswx.commands.support import OTHER_SHOWN, parts_warning
from openswx.core import integrals, partnames
from openswx.core.assembly import _file_name
from openswx.core.document import DocumentError
from openswx.session import APP, command, confine

__all__ = ["build_guide", "build_files"]

BED = [220.0, 220.0, 250.0]  # (a common desktop printer)
LONGEST = 150  # bytes of a file's name, without its ending: Windows and Linux allow 255


def _parts(doc) -> list[dict]:
    """Each different part once: {"part", "doc", "components"}; a part document is its own only part."""
    if getattr(doc, "kind", "part") != "assembly":
        return [{"part": doc.name, "doc": doc, "components": []}]
    out: dict[str, dict] = {}
    names = partnames.names(doc)  # (grouped as the BOM groups them)
    for c in doc.components:
        if not c.in_bom or c.placeholder:
            continue
        row = out.setdefault(names[c], {"part": names[c], "doc": c.doc(doc.live_docs), "components": []})
        row["components"].append(c.name)
    return list(out.values())


def _method(d) -> str:
    if getattr(d, "kind", "part") == "assembly":
        return "subassembly"
    if {k.lower(): v for k, v in (d.properties or {}).items()}.get("standard"):  # (Toolbox and standard parts say so)
        return "buy"
    return "sheet_metal" if getattr(d.ctx, "sheet", None) is not None else "make"


def _row(p: dict, bed: list[float]) -> dict:
    from openswx.manufacturing.printing import orientations
    d, body = p["doc"], p["doc"].body
    props = {k.lower(): v for k, v in (getattr(d, "properties", None) or {}).items()}
    row = {"part": p["part"], "quantity": max(1, len(p["components"])), "how": _method(d), "components": p["components"],
           "description": str(props.get("description", "") or ""), "material": (getattr(d, "material", None) or {}).get("name")}
    if body is None:
        sheets = getattr(getattr(d, "ctx", None), "surfaces", None)
        return {**row, "how": "nothing", "note": "this part is made of surfaces only, with no solid to make" if sheets
                else "this part has no body yet"}
    b = body.bounding_box()
    row["size"] = [round(v, 3) for v in (b.size.X, b.size.Y, b.size.Z)]
    if not body.solids():
        row["note"] = "this part is made of surfaces only: only a .step can be written, there is no solid to print"
    elif row["how"] == "make":
        best = orientations(body, bed=bed)[0]
        row["print"] = {"up": best["up"], "height": best["height"], "fits_bed": best["fits"],
                        "needs_supports": best["support_volume"] > 0.01 * integrals.volume(body), "bed_contact_area": best["bed_contact_area"]}
    return row


def _pairs(asm) -> list[tuple[str, str, str]]:
    """(component, component, mate type) for each mate; a patterned or mirrored component is joined as its seed is."""
    out = [(m["a"]["component"], m["b"]["component"], m["type"]) for m in asm.mates]
    for c in asm.components:
        seed = (c.derived or {}).get("seed") if isinstance(c.derived, dict) else None
        if isinstance(seed, str):
            out += [(c.name if a == seed else a, c.name if b == seed else b, t) for a, b, t in out if seed in (a, b)]
    return out


def _count(names: list[str], part_of: dict) -> str:
    by: dict[str, list] = {}
    for n in names:
        by.setdefault(part_of[n], []).append(n)
    return ", ".join(ns[0] if len(ns) == 1 else f"{len(ns)} × {p}" for p, ns in by.items())


def _steps(asm, parts: list[dict]) -> tuple[list[dict], str, list[str]]:
    part_of = {n: p["part"] for p in parts for n in p["components"]}
    bought = {n for p in parts if _method(p["doc"]) == "buy" for n in p["components"]}
    order = list(part_of)
    if len(order) < 2:
        return [], "none", []
    pairs = [(a, b, t) for a, b, t in _pairs(asm) if a in part_of and b in part_of]
    near: dict[str, dict[str, set]] = {n: {} for n in order}
    for a, b, t in pairs:
        near[a].setdefault(b, set()).add(t)
        near[b].setdefault(a, set()).add(t)
    placed: list[str] = []
    steps: list[dict] = []

    def add(names: list[str]) -> None:
        onto = sorted({o for n in names for o in near[n] if o in placed}, key=order.index)
        mates = sorted({t for n in names for o in onto for t in near[n].get(o, ())})
        who = _count(names, part_of)
        if not placed:
            text = f"Start with {who}."
        elif onto:
            verb = "Fit" if all(n in bought for n in names) else "Add"
            text = f"{verb} {who} to {_count(onto, part_of)}" + (f" ({', '.join(t.replace('_', ' ') for t in mates)})." if mates else ".")
        else:
            text = f"Add {who}."
        steps.append({"step": len(steps) + 1, "add": names, "onto": onto, "text": text})
        placed.extend(names)

    exploded = asm.explode.get("steps", [])
    if exploded:  # taken apart in this order: put back together the other way round
        first: dict[str, int] = {}
        for i, st in enumerate(exploded):
            for n in st["components"]:
                if n in part_of:
                    first.setdefault(n, i)
        still = [n for n in order if n not in first]
        if still:
            add(still)
        for i in range(len(exploded) - 1, -1, -1):
            names = [n for n in order if first.get(n) == i]
            if names:
                add(names)
        return steps, "exploded view", []

    def biggest(names):
        vol = {p["part"]: (integrals.volume(p["doc"].body) if p["doc"].body is not None else 0.0) for p in parts}
        return max(names, key=lambda n: (len(near[n]), vol[part_of[n]]))

    own = [n for n in order if n not in bought] or order
    fixed = [c.name for c in asm.components if c.fixed and c.name in own]
    add([biggest(fixed or own)])
    for group in (own, [n for n in order if n not in own]):  # the parts first, then the bolts, bearings and so on
        while left := [n for n in group if n not in placed]:
            joined = [n for n in left if any(o in placed for o in near[n])]
            if not joined:
                add([left[0]])
                continue
            nxt = max(joined, key=lambda n: (sum(len(t) for o, t in near[n].items() if o in placed), -order.index(n)))
            # the same part going onto the same things: one step ("4 x ISO 4762 M5x16")
            to = {o for o in near[nxt] if o in placed}
            add([n for n in joined if part_of[n] == part_of[nxt] and {o for o in near[n] if o in placed} == to])
    return steps, "mates", [n for n in order if not near[n]]


def _guide(doc, bed: list[float] | None) -> tuple[dict, list[dict]]:
    bed = [float(v) for v in (bed or BED)]
    if len(bed) != 3 or min(bed) <= 0:
        raise DocumentError("bed is the printer's size, three lengths over 0 (mm)")
    parts = _parts(doc)
    rows = [_row(p, bed) for p in parts]
    out = {"document": doc.name, "bed": bed, "parts": rows, "steps": [], "steps_from": "none", "warnings": []}
    warn = out["warnings"]
    for r in rows:
        if "note" in r:
            warn.append(f"{r['part']}: {r['note']}")
        elif "print" in r and not r["print"]["fits_bed"]:
            warn.append(f"{r['part']} does not fit the printer ({bed[0]:g} x {bed[1]:g} x {bed[2]:g} mm) in any of the six "
                        "ways up")
    if getattr(doc, "kind", "part") == "assembly":
        for p in parts:
            if any(OTHER_SHOWN in str(doc.component(n).raw.get("import_issue")) for n in p["components"]):
                warn.append(f"{p['part']}: another configuration is shown and written, because the file does not hold the body of this one")
        out["steps"], out["steps_from"], loose = _steps(doc, parts)
        if loose:
            warn.append(f"no mates say where these go: {', '.join(loose)}")
        gone = [c.name for c in doc.components if c.placeholder]
        if gone:
            warn.append(f"not on this computer, so left out: {', '.join(gone)}")
        if said := parts_warning(doc):
            warn.append(said)
    return out, parts


@command(mutates=False, category="composer")
def build_guide(bed: list[float] | None = None) -> dict:
    """How to build the active part or assembly for real. parts: each different part with its quantity, size (mm),
    material and `how`: 'make', 'buy' (Toolbox and standard parts), 'sheet_metal' or 'subassembly'; the ones to make
    say how to 3D print them (which model axis points up, height, whether it fits the printer and needs supports).
    steps: the order to put an assembly together, taken from its exploded view if it has one, else worked out from
    the mates (the fixed part first, then what mates to it, bought parts such as screws last); it does not check that a
    part can physically get past the others. bed: the printer's size [x, y, z] in mm (default 220 x 220 x 250).
    build_files writes the files; explode_step sets the order yourself."""
    return _guide(APP.active_doc, bed)[0]


def _safe(name: str, used: set) -> str:
    base = _file_name(re.sub(r'[^\w .()+-]', "_", name).strip(" .") or "part")
    while len(base.encode("utf-8")) > LONGEST:  # (the end stays: the size is there)
        base = base[:len(base) // 2 - 1] + "_" + base[len(base) // 2 + 1:]
    out, n = base, 2
    while out.lower() in used:
        out, n = f"{base} ({n})", n + 1
    used.add(out.lower())
    return out


@command(mutates=False, category="composer")
def build_files(folder: str, bed: list[float] | None = None) -> dict:
    """Write what is needed to build the active part or assembly into `folder` (made if it is not there): for each
    part to make a .3mf already turned the best way up on the print bed and a .step; for a sheet-metal part or a
    subassembly a .step; parts.csv with everything to make and buy; and BUILD.md with the parts and the steps. Files
    of those names are replaced. bed: as for build_guide. Returns the files, anything that could not be written and
    warnings. Each .step is read back: one that would not hold the part's solid is not written but listed in failed (a
    file of that name from an earlier run stays as it was), and a volume that reads back different is warned of. A
    .3mf whose mesh would not be closed is in failed too. BUILD.md lists under "Check first" what was not written and
    every warning."""
    from openswx.exchange.file_check import write_3mf, write_step
    from openswx.manufacturing.printing import on_bed
    from openswx.system import safefile
    guide, parts = _guide(APP.active_doc, bed)
    out = Path(folder)
    for listed in ("parts.csv", "BUILD.md"):
        confine("build_files", out / listed)  # (it may be a link that leads elsewhere)
    out.mkdir(parents=True, exist_ok=True)
    files, failed, used = [], [], set()
    for row, p in zip(guide["parts"], parts):
        row["files"] = []
        if row["how"] in ("buy", "nothing"):
            continue
        body, name = p["doc"].body, _safe(row["part"], used)

        def mesh(path, body=body, up=row.get("print", {}).get("up")):
            return write_3mf(on_bed(body, up), path)
        jobs = [(".step", lambda path, body=body: write_step(body, path))]
        if "print" in row:
            jobs.insert(0, (".3mf", mesh))
        for ext, write in jobs:
            path = out / f"{name}{ext}"
            try:
                confine("build_files", path)
                if said := write(path):
                    guide["warnings"].append(f"{path.name}: {said}")
                row["files"].append(path.name)
                files.append(path.name)
            except Exception as exc:  # noqa: BLE001 - one part's export failing must not lose the others
                why = safefile.why(exc) if isinstance(exc, OSError) else str(exc)
                older = path.is_file()  # (a file is only replaced by one that is whole)
                if older:
                    why += f". The {path.name} in the folder is from an earlier run"
                failed.append({"file": path.name, "reason": why})
                row.setdefault("failed", []).append(f"{path.name} (the one in the folder is from an earlier run)" if older else path.name)
    with open(out / "parts.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Part", "Quantity", "How", "Description", "Material", "X (mm)", "Y (mm)", "Z (mm)", "Files"])
        for r in guide["parts"]:
            said = " ".join(r["files"])
            if r.get("failed"):
                said = "; ".join(x for x in (said, "not written: " + ", ".join(r["failed"])) if x)
            w.writerow([r["part"], r["quantity"], r["how"], r["description"], r["material"] or "", *r.get("size", ["", "", ""]), said])
    (out / "BUILD.md").write_text(_markdown(guide, failed), encoding="utf-8")
    return {"folder": str(out.resolve()), "files": [*files, "parts.csv", "BUILD.md"], "failed": failed, "warnings": guide["warnings"]}


HOW = {"make": "Make", "buy": "Buy", "sheet_metal": "Sheet metal", "subassembly": "Put together first", "nothing": "Nothing to make"}


def _markdown(g: dict, failed: list[dict]) -> str:
    cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    out = [f"# Build {g['document']}", "", "## Parts", "", "| Part | Quantity | How | Printing | Files |", "|---|---|---|---|---|"]
    for r in g["parts"]:
        p = r.get("print")
        how = HOW[r["how"]] + (f": {r['description']}" if r["how"] == "buy" and r["description"] else "")
        tip = "" if not p else f"{p['height']:g} mm tall, {'supports needed' if p['needs_supports'] else 'no supports'}{'' if p['fits_bed'] else ', too big for the printer'}"
        out.append(f"| {cell(r['part'])} | {r['quantity']} | {cell(how)} | {tip} | {cell(', '.join(r['files']))} |")
    if g["steps"]:
        out += ["", "## Steps", "", *(f"{s['step']}. {s['text']}" for s in g["steps"])]
    check = [*(f"{f['file']}: {f['reason']}" for f in failed), *g["warnings"]]
    if check:
        out += ["", "## Check first", "", *(f"- {cell(w)}" for w in check)]
    return "\n".join(out) + "\n"
