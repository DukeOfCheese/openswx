"""Headless command-line tools: one-shot jobs on a file, for scripts and CI (no window, no server).

  openswx convert IN OUT              any format openswx opens -> .step .iges .stl .3mf .glb .brep .x_t .oswprt
                                      (and formats plugins added); warnings (for example a SOLIDWORKS part whose
                                      feature history was not rebuilt, and why) go to stderr, never stdout
  openswx render FILE -o out.png      a picture (--view isometric|front|top|..., --size 1600x1200)
  openswx massprops FILE              mass properties as JSON
  openswx check FILE                  the file's requirements and a rebuild check; exit status 1 if any fails; for a
                                      SOLIDWORKS part the report has a "history" summary (rebuilt or not, and why);
                                      --require-history also fails it when that history was not rebuilt
  openswx drawing FILE -o out.pdf     the file's drawing (or a standard three-view one) as .pdf .dxf .svg
  openswx script FILE [-o out.py]     the document as a Python script (when its history was recorded)
  openswx diff A B                    what changed between two .oswprt / .oswasm files
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

COMMANDS = ("convert", "render", "massprops", "check", "drawing", "script", "diff")


def history_summary(res: dict) -> dict | None:
    """What `open_part` did about a SOLIDWORKS part's feature history, or None when no history was asked for."""
    fh = res.get("feature_history")
    if fh:
        out = {"rebuilt": True, "features": fh.get("features"), "imported": fh.get("imported_geometry"),
               "not_rebuilt": fh.get("not_rebuilt"), "volume_mm3": fh.get("volume_mm3"),
               "stored_volume_mm3": fh.get("stored_volume_mm3")}
        for k in ("partial", "notes"):
            if k in fh:
                out[k] = fh[k]
        return out
    prefix = "feature history not rebuilt: "
    for n in res.get("notes") or []:
        if isinstance(n, str) and n.startswith(prefix):
            return {"rebuilt": False, "reason": n[len(prefix):]}
    return None


def warn(res: dict) -> None:
    """Pass `open_part`'s warning on to stderr (stdout is parsed by scripts and stays unchanged)."""
    if res.get("warning"):
        print(f"openswx: warning: {res['warning']}", file=sys.stderr)
    h = history_summary(res)
    if h and h.get("partial") and res.get("geometry"):
        print(f"openswx: note: {res['geometry']}", file=sys.stderr)


def exports() -> dict[str, str]:
    """Extension -> export_file format, for `convert` (built-in formats and those plugins added)."""
    from openswx.exchange import formats
    return {e: f.id for f in formats.all_formats() if f.export for e in f.extensions}


def add_parsers(sub) -> None:
    p = sub.add_parser("convert", help="convert a CAD file (headless)")
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument("--no-history", action="store_true", help=".sldprt: read the stored body only (faster)")
    p = sub.add_parser("render", help="render a picture of a file (headless)")
    p.add_argument("file")
    p.add_argument("-o", "--output", required=True)
    p.add_argument("--view", default="isometric")
    p.add_argument("--size", default="1600x1200", help="WIDTHxHEIGHT in pixels")
    p = sub.add_parser("massprops", help="print a file's mass properties as JSON")
    p.add_argument("file")
    p = sub.add_parser("check", help="check a file's requirements and that it rebuilds (exit 1 on failure)")
    p.add_argument("file")
    p.add_argument("--review", action="store_true", help="also run the design review; its errors fail the check")
    p.add_argument("--require-history", action="store_true",
                   help=".sldprt: fail when its feature history was not rebuilt as editable features (the stored body was "
                        "opened instead, or the editable history stops part way)")
    p = sub.add_parser("drawing", help="export a file's drawing (headless)")
    p.add_argument("file")
    p.add_argument("-o", "--output", required=True)
    p = sub.add_parser("script", help="print a document as a Python script")
    p.add_argument("file")
    p.add_argument("-o", "--output")
    p = sub.add_parser("diff", help="compare two openswx files")
    p.add_argument("a")
    p.add_argument("b")


def run(a) -> int:
    import os
    os.environ.setdefault("OPENSWX_AUTOSAVE", "off")  # (one-shot jobs: nothing to recover)
    from openswx import session as S

    def fail(msg: str) -> int:
        print(f"openswx: {msg}", file=sys.stderr)
        return 2

    def open_(path: str, history: bool = True):
        if not Path(path).exists():
            raise S.CommandError(f"no such file: {path}")
        args = {"path": str(Path(path).resolve()), **({} if history else {"history": False})}
        skipped: dict[str, str] = {}
        while True:  # (nobody to ask here: the file is opened without what is on a share that is not allowed)
            r = S.call("open_part", {**args, "network_shares": skipped}, "ui")
            if r.get("needs") != "network_shares":
                break
            skipped.update({s["share"]: "skip" for s in r["shares"]})
        if skipped:
            print(f"openswx: warning: files on {', '.join(skipped)} were left out: open the file in the openswx window "
                  f"to allow them", file=sys.stderr)
        return r

    try:
        if a.cmd == "convert":
            out = Path(a.output)
            ext = out.suffix.lower()
            warn(open_(a.input, not a.no_history))
            if ext in (".oswprt", ".oswasm"):
                r = S.call("save_part", {"path": str(out.resolve())}, "ui")
                print(r["saved"])
                return 0
            ex = exports()
            if ext not in ex:
                return fail(f"cannot write {ext or 'a file without an extension'}; expected one of {sorted(ex)} or .oswprt")
            r = S.call("export_file", {"path": str(out.resolve()), "format": ex[ext]}, "ui")
            if r.get("warning"):
                print(f"openswx: warning: {r['warning']}", file=sys.stderr)
            print(out.resolve())
            return 0
        if a.cmd == "render":
            try:
                w, h = (int(x) for x in a.size.lower().split("x"))
            except ValueError:
                return fail("--size must look like 1600x1200")
            warn(open_(a.file))
            r = S.call("get_view_image", {"view": a.view, "width": w, "height": h}, "ui")
            Path(a.output).write_bytes(base64.b64decode(r["png_base64"]))
            print(Path(a.output).resolve())
            return 0
        if a.cmd == "massprops":
            warn(open_(a.file))
            print(json.dumps(S.call("get_mass_properties", {}, "ui"), indent=1, default=str))
            return 0
        if a.cmd == "check":
            res = open_(a.file)
            warn(res)
            model = S.call("get_model", {}, "ui")
            broken = [f["name"] for f in model.get("features", []) if f.get("status") == "error"]
            req = S.call("check_requirements", {}, "ui")
            report = {"file": str(Path(a.file).resolve()), "rebuild_errors": broken, "requirements": req["requirements"]}
            hist = history_summary(res)
            if hist is not None:
                report["history"] = hist
            if res.get("warning"):
                report["warnings"] = [res["warning"]]
            ok = req["ok"] and not broken
            if a.require_history and hist is not None and (not hist["rebuilt"] or hist.get("partial")):
                ok = False  # (the report's "history" says why)
            if a.review and model.get("kind", "part") == "part":
                rev = S.call("review_model", {}, "ui")
                report["review"] = rev["findings"]
                ok = ok and rev["ok"]
            report["ok"] = ok
            print(json.dumps(report, indent=1, default=str))
            return 0 if ok else 1
        if a.cmd == "drawing":
            warn(open_(a.file))
            doc = S.APP.active_doc
            if not (getattr(doc, "drawing", None) and doc.drawing.get("sheets")):
                S.call("drawing_new", {}, "ui")
            S.call("export_drawing", {"path": str(Path(a.output).resolve())}, "ui")
            print(Path(a.output).resolve())
            return 0
        if a.cmd == "script":
            warn(open_(a.file))
            r = S.call("export_script", {"path": str(Path(a.output).resolve())} if a.output else {}, "ui")
            print(r["path"] if a.output else r["script"], end="" if not a.output else "\n")
            return 0
        if a.cmd == "diff":
            r = S.call("compare_documents", {"a": str(Path(a.a).resolve()), "b": str(Path(a.b).resolve())}, "ui")
            print(json.dumps(r, indent=1, default=str))
            return 0 if r["identical"] else 1
    except S.CommandError as exc:
        return fail(str(exc))
    return 2
