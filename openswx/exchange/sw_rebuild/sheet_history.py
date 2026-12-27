"""Bind resolved SOLIDWORKS sheet parameters and sketch constraints to their surviving faces."""
from __future__ import annotations

import math

from build123d import GeomType

from openswx.core.document import rename_refs
from openswx.core.sketch import Sketch
from openswx.exchange.sldprt import part_face_ids

from ._base import _Oracle, _tagged_faces
from .sketches import _sketch_dict


def _groups(tree):
    """A flange with several edges shares its trailing parameters across the individual bends."""
    for i, feature in enumerate(tree):
        if feature["cls"] != "moEdgeFlange_c":
            continue
        profiles, bends = [], []
        for item in tree[i + 1:]:
            if item["cls"] == "moProfileFeature_c" and not bends:
                profiles.append(item)
            elif item["cls"] == "moOneBend_c":
                bends.append(item)
            else:
                break
        if not bends or len(bends) != len(profiles):
            raise ValueError("ambiguous edge flange profiles")
        k = next((p["value"] for p in bends[-1]["params"] if p["name"] == "D2"), None)
        for profile, bend in zip(profiles, bends):
            label = feature["name"]
            if len(bends) > 1:
                label += f' ({bend["name"]})'
            yield feature, label, profile, bend, k


def _value(feature, name):
    return next(p["value"] for p in feature["params"] if p["name"] == name)


def _rename(doc, names):
    """Change all names together, including permutations of auto-numbered sketches."""
    labels = [names.get(f["name"], f["name"]) for f in doc.features]
    if len(set(labels)) != len(labels):
        raise ValueError("ambiguous sheet feature names")
    for i, f in enumerate(doc.features):
        if f["name"] != labels[i]:
            key = f'__sheet_{f["id"]}'
            rename_refs(doc.features, [], f["name"], key)
            f["name"] = key
    for f, label in zip(doc.features, labels):
        if f["name"] != label:
            rename_refs(doc.features, [], f["name"], label)
            f["name"] = label


def _transfer_sketch(profile, target, setback):
    """The original sketch extends to the sharp corner. Match only surviving points/lines after
    tangent setbacks, reliefs and later trim cuts. A profile can face either way along the hinge."""
    original, _ = _sketch_dict(profile)
    probe = Sketch(target)
    matches = []
    for sign in (1, -1):
        mapping = {}
        for key, (x, y) in original["points"].items():
            for pid, point in probe.points.items():
                if math.dist(point, (x * sign, y - setback)) < 1e-6:
                    mapping[key] = pid
                    break
        matches.append(mapping)
    refs = max(matches, key=len)
    for key, line in original["entities"].items():
        if line["type"] != "line" or line["construction"]:
            continue
        pair = {refs.get(line["p1"]), refs.get(line["p2"])}
        for eid, edge in target["entities"].items():
            if edge["type"] == "line" and pair == {edge["p1"], edge["p2"]}:
                refs[key] = eid
                break
    for kind in ("relations", "dimensions"):
        for constraint in original[kind]:
            if not all(key in refs for key in constraint["refs"]):
                continue
            translated = {**constraint, "refs": [refs[key] for key in constraint["refs"]]}
            if kind == "dimensions" and not math.isclose(probe.measure(translated), constraint["value"], abs_tol=1e-6):
                continue
            target[kind].append({**translated, "label": translated["id"]})


def bind_history(doc, path, config, tree, sketches, shape, bends):
    """Use the face IDs to bind each actual bend to its source definition, independent of traversal order."""
    template, = [f for f in tree if f["cls"] == "moTemplateSheetMetal_c"]
    base, = [f for f in tree if f["cls"] == "moSMBaseFlange_c"]
    root = next(f for f in reversed(tree[:tree.index(base)]) if f["cls"] == "moProfileFeature_c")
    thickness = template["thickness"] * 1000
    default_k = _value(template, "D2")
    default_radius = _value(template, "D1") * 1000
    if not (0 <= default_k <= 1 and math.isfinite(default_radius) and default_radius > 0):
        raise ValueError("invalid sheet defaults")
    first = next(f for f in doc.features if f["type"] == "base_flange")
    if not math.isclose(thickness, first["params"]["thickness"], abs_tol=1e-6):
        raise ValueError("inconsistent sheet thickness")
    first["params"].update(thickness=thickness, bend_radius=default_radius, k_factor=default_k)
    names = {}
    order = {}
    oracle = _Oracle(shape)
    cache = {"entries": part_face_ids(path, config, body=shape)}

    def panel(feature, label, profile, setback):
        sk = feature["params"]["sketch"]
        names[sk], names[feature["name"]] = profile["name"], label
        order[sk] = order[feature["name"]] = len(order)
        _transfer_sketch(sketches[profile["name"]], doc.find(sk)["params"]["sketch"], setback)
        for cut in doc.features:
            if cut["type"] != "cut_extrude":
                continue
            sketch = doc.find(cut["params"]["sketch"])
            if sketch["params"]["plane"] == feature["name"]:
                names[sketch["name"]] = profile["name"] + " (cuts)"
                order[sketch["name"]] = order[cut["name"]] = order[sk]
                _transfer_sketch(sketches[profile["name"]], sketch["params"]["sketch"], setback)

    panel(first, base["name"], root, 0)
    used = set()
    for flange, label, profile, bend, local_k in _groups(tree):
        faces = _tagged_faces(path, config, bend["id"], oracle, cache)
        arc, = [f for f in faces if f.geom_type == GeomType.CYLINDER and f in bends]
        feature = bends[arc]
        if feature["name"] in used:
            raise ValueError("duplicate bend reference")
        used.add(feature["name"])
        radius, angle = _value(bend, "D1") * 1000, math.degrees(_value(bend, "D4"))
        params = feature["params"]
        if not math.isclose(radius, params["bend_radius"], abs_tol=1e-6) or not math.isclose(
                angle, params["angle"], abs_tol=1e-6):
            raise ValueError("source bend disagrees with its cylinder")
        k = next((v for v in (default_k, local_k) if v is not None and abs(v - params["k_factor"]) < 1e-6), None)
        if k is None:
            raise ValueError("source K-factor disagrees with the blank")
        params.update(bend_radius=radius, angle=angle, k_factor=k,
                      solidworks={"flange": flange["name"], "flange_id": flange["id"],
                                  "bend": bend["name"], "bend_id": bend["id"], "profile": profile["name"]})
        panel(feature, label, profile, radius * math.tan(math.radians(angle) / 2))
    if len(used) != len(bends):
        raise ValueError("incomplete bend history")
    doc.features.sort(key=lambda f: order[f["name"]])
    cuts = (f for f in doc.features if f["type"] == "cut_extrude")
    for index, cut in enumerate(cuts, 1):
        names[cut["name"]] = f"Cut-Extrude{index}"
    _rename(doc, names)
