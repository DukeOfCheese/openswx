"""Figures the program reports, checked against values worked out by hand: mixed materials, nested and suppressed
components, envelopes, exploded views, other units, edits in another tab. A wrong figure raises no error, so
nothing else would notice."""
import math
import re

import pytest

from openswx import session as S
from openswx.session import CommandError

call = S.call


def box(name, w, d, h, density=None):
    """A w x d x h block with a corner at the origin (density in kg/m3)."""
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [w, d])
    S.extrude(sk, depth=h)
    if density:
        S.set_material(name + " material", density)


def faces(normal, prefix=""):
    """The ids of the planar faces looking along `normal`."""
    return [f["id"] for f in call("get_topology", {})["faces"] if f["type"] == "plane" and f["id"].startswith(prefix)
            and sum(a * b for a, b in zip(f["normal"], normal)) > 0.99]


def pair():
    """A (1 g) at the origin and B (3 g) 5 mm along x: 10 mm cubes that share 5 x 10 x 10 = 500 mm3."""
    box("A", 10, 10, 10, 1000)
    box("B", 10, 10, 10, 3000)
    S.new_assembly("Pair")
    S.insert_component("A")
    S.insert_component("B", position=[5, 0, 0])


def bar(name, material, length=50.0):
    """A 10 x 10 mm bar along x."""
    S.new_part(name)
    sk = S.create_sketch("Right")["sketch"]
    S.sketch_rectangle(sk, [-5, 0], [5, 10])
    S.extrude(sk, depth=length)
    S.set_material(material)


def pull(force=1000.0, fixed="", loaded=""):
    """Hold the -x end and pull the +x end of the active document."""
    S.simulation_add_fixture(faces((-1, 0, 0), fixed)[0])
    S.simulation_add_force(faces((1, 0, 0), loaded)[-1], force=[force, 0, 0])


def texts(svg, dim=None):
    """The drawing's texts, or those of one dimension."""
    return re.findall(rf'<text data-dim="{dim}"[^>]*>([^<]*)<' if dim else r"<text[^>]*>([^<]*)<", svg)


# --- the volume in the model's summary

def test_model_volume_leaves_envelopes_out():
    pair()
    S.insert_component("B", position=[100, 0, 0])
    S.set_envelope("B-2", True)
    model, props = call("get_model", {}), call("get_mass_properties", {})
    assert model["volume_mm3"] == pytest.approx(2000) == props["volume"]
    assert model["bodies"] == 2 == props["bodies"]


def test_model_volume_follows_a_part_edited_two_levels_down():
    pair()
    S.new_assembly("Mid")
    S.insert_component("Pair")
    S.new_assembly("Top")
    S.insert_component("Mid")
    S.insert_component("Mid", position=[0, 0, 100])
    assert call("get_model", {})["volume_mm3"] == pytest.approx(2 * 2000)
    S.APP.active = "A"
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    S.APP.active = "Top"
    assert call("get_mass_properties", {})["volume"] == pytest.approx(2 * 3000)
    assert call("get_model", {})["volume_mm3"] == pytest.approx(2 * 3000)
