"""MCP server exposing the openswx commands as tools for agents.

Run standalone over stdio (`python -m openswx mcp`, which also serves the web UI so you can watch the
agent work) or over streamable HTTP mounted at /mcp by `python -m openswx serve`.

There are several hundred commands, more than an agent should carry in its context, so they come in
toolsets. A connection starts with `core` (part modelling essentials) and the three tools `list_toolsets`,
`enable_toolset` and `batch`; `enable_toolset("sheet_metal")` adds that area's tools (clients are told the
tool list changed). `OPENSWX_TOOLSETS` / `--toolsets` chooses the starting sets, e.g. `core,assembly` or `all`.
"""

from __future__ import annotations

import base64
import functools
import json
import os

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from openswx import session as S


def _agent_errors(fn):
    """Surface command errors to the agent verbatim (MCP hides messages of unexpected exceptions)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            with S.serving():
                return fn(*args, **kwargs)
        except S.CommandError as exc:
            raise ToolError(str(exc)) from exc
    return wrapper


INSTRUCTIONS = """These tools drive openswx, an open-source parametric CAD application (parts, assemblies,
drawings). When you talk to the user, call it openswx. It is not SOLIDWORKS and is not connected to SOLIDWORKS
or Dassault Systemes; it has its own geometry kernel (OpenCASCADE). Its menus and feature names will look
familiar to SOLIDWORKS users, and it can open SOLIDWORKS part files, but nothing here runs in SOLIDWORKS.

Units are millimetres and degrees. Standard planes: Front (XY, normal +Z), Top (XZ, normal +Y),
Right (YZ, normal +X).

Typical part workflow:
1. create_sketch(plane) -> sketch name, e.g. 'Sketch1'. Planes: 'Front'|'Top'|'Right', 'Plane1', or a
   planar face from get_topology.
2. Add geometry: sketch_rectangle / sketch_circle / sketch_line / sketch_arc / sketch_polygon / sketch_slot.
   Results name sketch items by their short labels: entities ('Line3', 'Circle5'), points ('P2'),
   relations ('R4') and dimensions ('D1'); use the labels to refer to them ('ORIGIN' is the sketch origin).
   Each item also has a long id ('<user>.<client>.<n>', seen in get_feature); either is accepted.
3. Constrain: sketch_relation (coincident, horizontal, ...) and sketch_dimension (Smart Dimension).
   get_feature('Sketch1') shows solve status: under_defined / fully_defined / over_defined.
4. Features: extrude, cut_extrude, revolve, cut_revolve, fillet, chamfer, shell, hole,
   linear_pattern, circular_pattern, mirror, reference_plane.
5. Selecting faces/edges: get_topology() lists them with an id ('Face3', 'Edge7') and, where it has one, a
   persistent `name`. Ids change with every model edit; names do not, so prefer the name when you will
   refer to the same face or edge again later. Either is accepted wherever a face or edge is asked for.
6. Change design intent with set_dimension('D1@Sketch1', value) or edit_feature(name, params);
   suppress_feature, delete_feature, undo/redo are available.
7. Verify with get_mass_properties() and look at the part with get_view_image().

Designs made of several pieces (a bracket and its pins, a box and its lid, anything that would be made or bought
as separate parts) are an assembly, not one part with several bodies:
1. Model each piece as its own part: new_part(name) for each (it becomes a document tab), then sketch and features.
2. new_assembly(name), then insert_component(part name, position) for each part. Components are named
   '<part>-1', '<part>-2', ...; the first is fixed.
3. Place them with add_mate between component faces ('Plate-1/Face3', faces from get_topology on the part, or
   persistent names) or move_component. activate_document(name) switches between the parts and the assembly;
   edits to a part update the assembly.
4. save_part(path) on the assembly writes each part to its own .oswprt file beside the .oswasm.
More assembly tools (patterns, BOM, interference, exploded views) are in the 'assembly' toolset.

The user can circle a spot on the model in the window and write what to change there. When they say "here", "this"
or "what I marked", or get_model shows open_marks, call list_marks() for the notes and the faces and edges inside
each loop, and list_marks(id) to see the picture they drew on; call resolve_mark(id, reply) when a mark is dealt with.

To model something from a photo (the user gives you its path, or get_model shows reference_photos), enable the
'document' toolset: add_reference_photo puts it on a plane, list_reference_photos(id) shows it to you, and
edit_reference_photo sets its scale from one real length. Then sketch over it on the same plane.

Send several commands at once with batch([{"name": ..., "args": {...}}, ...]): it is one Undo step and, if a
command fails, nothing is changed.

Only the core tools are listed at first. list_toolsets() shows the other areas (sketch tools, more features,
surfaces, sheet metal, weldments, assemblies, drawings, simulation, manufacturing, ...) and
enable_toolset(name) adds an area's tools to this connection.

Files: files_roots() and files_list(root, key) browse what Home's file browser shows, the documents folder (root
'local') and, signed in to a collaboration server, the Cloud (root 'cloud': organisations, projects, folders,
parts and assemblies, each with its sync state); files_open, files_mkdir, files_rename, files_move, files_copy and
files_delete act on them ('document' toolset). Taking anything local into the Cloud (files_copy, files_move, collab_enable, a file
imported into a cloud part) asks the user first: the answer has needs "inserted_files" and nothing was done, so tell
the user, and make the same call again once they have answered in the openswx window. Not inside a batch. files_delete in the Cloud asks them in the same way. Moving a local part into the Cloud makes it a cloud part and sends
the local file to the recycle bin; a local assembly goes with every part and subassembly it uses (files_move asks
first with what will go, and changed_files answers for files changed since an earlier copy; files_copy and
collab_enable on the open assembly keep the local files); copying a cloud part out saves an .oswprt, and a cloud
assembly a new folder with one file per part and subassembly. Problems syncing a cloud part are
in collab_issues, with collab_issue_open, collab_issue_apply (make a refused change again) and
collab_issue_dismiss ('collab' toolset). A cloud assembly pins each component to a state of a cloud part or
subassembly: insert_component(document_id=...) puts one in (collab_insertable lists what can go in), and
collab_updates / collab_update review and take its parts' newer changes; collab_fetch_state brings a part's state
onto this computer first (to use it inside a batch). edit_in_context on a cloud part opens it for editing in the
assembly, and return_to_assembly re-pins the component to what you made. If it reports a re-pin pending (the
server had not yet answered your edits), collab_apply_repins makes it as soon as they are accepted.
Every change appears live in the openswx window.
"""

CORE = [
    "new_part", "open_part", "save_part", "import_file", "export_file", "list_documents",
    "get_model", "get_feature", "get_topology", "get_mass_properties", "measure",
    "undo", "redo", "edit_feature", "delete_feature", "suppress_feature", "set_material", "set_dimension",
    "create_sketch", "sketch_line", "sketch_centerline", "sketch_rectangle", "sketch_circle", "sketch_arc",
    "sketch_polygon", "sketch_slot", "sketch_relation", "sketch_dimension", "sketch_delete",
    "extrude", "cut_extrude", "revolve", "cut_revolve", "fillet", "chamfer", "shell", "hole",
    "linear_pattern", "circular_pattern", "mirror", "reference_plane", "set_global_variable", "set_equation",
    # several parts make an assembly: the basics are here, so agents need not find the assembly toolset first
    "activate_document", "new_assembly", "insert_component", "add_mate", "move_component",
    # what the user circled in the window ("change this here")
    "list_marks", "resolve_mark",
]
# toolset -> (description, command categories it takes in)
TOOLSETS = {
    "sketch": ("Every sketch tool: splines, ellipses, text, trim / extend / offset / mirror, patterns, 3D sketches, DXF",
               ("sketch",)),
    "features": ("More part features: sweep, loft, draft, rib, dome, wrap, Hole Wizard, threads, patterns, face tools, "
                 "multibody tools, reference geometry", ("features", "bodies")),
    "surfaces": ("Surface modelling: extruded / revolved / swept / lofted / boundary / filled surfaces, knit, trim, thicken",
                 ("surfaces",)),
    "sheet_metal": ("Sheet metal: flanges, hems, jogs, bends, forming tools, corner relief, flat pattern", ("sheet_metal",)),
    "weldments": ("Weldments, mold tools and the Design Library", ("weldments", "mold", "library")),
    "document": ("Documents and the file browser (files_roots, files_list, files_open, files_mkdir, files_rename, "
                 "files_move, files_copy, files_delete: Local folders and the Cloud), history, configurations, "
                 "design tables, equations, appearance, custom properties, named views",
                 ("document", "edit", "configurations", "equations", "view", "query")),
    "assembly": ("Assemblies: components, mates, patterns, exploded views, motion, interference, fasteners, routing",
                 ("assembly", "routing")),
    "drawing": ("Drawings: sheets, views, dimensions, annotations, tables, export; DimXpert and inspection reports",
                ("drawing", "mbd", "inspection")),
    "simulation": ("Simulation and evaluation: static / frequency / buckling / thermal / nonlinear / fatigue studies, "
                   "flow, draft / thickness / curvature analysis, costing", ("simulation", "evaluate")),
    "manufacturing": ("CAM toolpaths and G-code, plastics fill analysis", ("cam", "plastics")),
    "ecosystem": ("PDM vault, rendering scenes and decals, Composer steps, eDrawings export, macro recording",
                  ("pdm", "render", "composer", "file", "tools")),
    "collab": ("Live collaboration: sign in to an openswx-collab server, share or open cloud parts and assemblies, "
               "new cloud assemblies (collab_new_assembly) and what can go into them (collab_insertable, "
               "collab_fetch_state; then insert_component(document_id=...)), their parts' newer changes "
               "(collab_updates to review, collab_update to re-pin; edit_in_context on a cloud part, then "
               "return_to_assembly re-pins it, collab_apply_repins at once), the Sync issues list (collab_issues, "
               "collab_issue_open, collab_issue_apply, collab_issue_dismiss), locks, history, named versions, "
               "presence; collab_enable shares the open part, or copies the open assembly in with its parts. "
               "Folders, and moving parts and assemblies into and out of the Cloud, are the files_* tools of the "
               "'document' toolset", ("collab",)),
}
# commands that remove or overwrite something the user may not get back
DESTRUCTIVE = {"close_document", "delete_custom_material", "discard_recovered", "delete_library_item",
               "save_part", "export_file", "pack_and_go", "pdm_undo_check_out", "files_delete"}
NOT_READ_ONLY = {"resolve_mark"}  # (not an edit of the model, yet it changes what the user sees)
PICTURES = ("get_view_image", "list_marks")  # (tools of their own below: they can answer with an image)
ALWAYS = ("batch",)  # (listed whatever the toolsets)

# Some MCP clients show the model the tool list but not the server's instructions; the tools an agent meets first
# then say themselves what the program is (the command docstrings and docs/commands.md stay as they are)
NOT_SOLIDWORKS = ("openswx is its own open-source CAD program (OpenCASCADE kernel). It is not SOLIDWORKS and does "
                  "not run or connect to SOLIDWORKS; call it openswx when you talk to the user.")
NOTED = ("new_part", "open_part", "import_file", "get_model", "batch")


def tool_description(name: str) -> str:
    """A command's MCP tool description: its docstring, plus the note on what openswx is for the NOTED tools."""
    doc = S.COMMANDS[name]["doc"] or ""
    return f"{doc}\n\n{NOT_SOLIDWORKS}" if name in NOTED else doc


def toolset_commands(name: str) -> list[str]:
    if name == "core":
        return [n for n in CORE if S.COMMANDS[n]["mcp"]]
    if name == "all":
        return [n for n, m in S.COMMANDS.items() if m["mcp"]]
    if name == "plugins":
        return [n for n, m in S.COMMANDS.items() if m["mcp"] and m.get("plugin")]
    if name not in TOOLSETS:
        raise KeyError(name)
    cats = TOOLSETS[name][1]
    return [n for n, m in S.COMMANDS.items() if m["mcp"] and m["category"] in cats]


def starting_toolsets(toolsets: str | list[str] | None = None) -> list[str]:
    raw = toolsets if toolsets is not None else os.environ.get("OPENSWX_TOOLSETS")
    if raw is None:  # (the environment wins; else Tools > Options)
        from openswx.system import settings
        raw = settings.get("mcp_toolsets")
        try:
            return starting_toolsets(raw)
        except ValueError:  # a setting typed wrongly must not stop agents connecting
            return ["core"]
    names = [t.strip() for t in (raw.split(",") if isinstance(raw, str) else raw) if t.strip()] or ["core"]
    bad = [t for t in names if t not in ("core", "all", "plugins", *TOOLSETS)]
    if bad:
        raise ValueError(f"unknown toolset(s) {bad}; expected core, all or one of {sorted(TOOLSETS)}")
    return names


def _annotations(name: str, meta: dict) -> ToolAnnotations:
    return ToolAnnotations(read_only_hint=not meta["mutates"] and name not in NOT_READ_ONLY, open_world_hint=False,
                           destructive_hint=(name.startswith("delete_") or name in DESTRUCTIVE) if meta["mutates"] else False)


def build_mcp(toolsets: str | list[str] | None = None) -> MCPServer:
    from openswx import __version__
    mcp = MCPServer("openswx", title="openswx CAD", instructions=INSTRUCTIONS, version=__version__, log_level="WARNING")
    enabled: set[str] = set()
    listed: set[str] = set()

    def list_reference_photos(id: str | None = None) -> list:
        res = S.list_reference_photos(id=id)
        jpeg = res.pop("jpeg_base64", None)
        return [json.dumps(res), *([Image(data=base64.b64decode(jpeg), format="jpeg")] if jpeg else [])]

    def add(names) -> list[str]:
        new = []
        for name in names:
            meta = S.COMMANDS[name]
            if name in listed or not meta["mcp"] or name in PICTURES:
                continue
            if name == "list_reference_photos":  # (listed with its toolset; answers with the picture)
                mcp.add_tool(_agent_errors(list_reference_photos), name=name, description=tool_description(name),
                             annotations=_annotations(name, meta), structured_output=False)
                listed.add(name)
                new.append(name)
                continue
            mcp.add_tool(_agent_errors(meta["fn"]), name=name, description=tool_description(name), annotations=_annotations(name, meta))
            listed.add(name)
            new.append(name)
        return new

    for ts in starting_toolsets(toolsets):
        enabled.add(ts)
        add(toolset_commands(ts))
    add(ALWAYS)

    @mcp.tool(name="get_view_image", description=S.COMMANDS["get_view_image"]["doc"],
              annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def get_view_image(view: str = "isometric", width: int = 800, height: int = 600, show_edges: bool = True) -> Image:
        try:
            res = S.get_view_image(view=view, width=width, height=height, show_edges=show_edges)
        except S.CommandError as exc:
            raise ToolError(str(exc)) from exc
        return Image(data=base64.b64decode(res["png_base64"]), format="png")

    @mcp.tool(name="list_marks", description=S.COMMANDS["list_marks"]["doc"], structured_output=False,
              annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def list_marks(id: str | None = None, include_done: bool = False) -> list:
        try:
            res = S.list_marks(id=id, include_done=include_done)
        except S.CommandError as exc:
            raise ToolError(str(exc)) from exc
        png = res.pop("png_base64", None)
        return [json.dumps(res), *([Image(data=base64.b64decode(png), format="png")] if png else [])]

    @mcp.tool(name="list_toolsets", annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def list_toolsets() -> dict:
        """The areas of openswx whose tools can be added to this connection with enable_toolset, with what each
        covers, how many tools it has and whether it is already enabled."""
        out = {"core": {"description": "Part modelling essentials", "tools": len(toolset_commands("core")),
                        "enabled": "core" in enabled or "all" in enabled}}
        sets = dict(TOOLSETS)
        if toolset_commands("plugins"):
            sets["plugins"] = ("Commands added by installed plugins", ())
        for name, (desc, _cats) in sets.items():
            cmds = toolset_commands(name)
            out[name] = {"description": desc, "tools": len(cmds), "enabled": all(c in listed or c in PICTURES for c in cmds)}
        return {"toolsets": out, "listed_tools": len(listed) + 4}

    @mcp.tool(name="enable_toolset", annotations=ToolAnnotations(read_only_hint=False, open_world_hint=False))
    async def enable_toolset(name: str, ctx: Context) -> dict:
        """Add an area's tools to this connection (name from list_toolsets, or 'all'). Returns the names of
        the tools added; their descriptions arrive with the refreshed tool list."""
        try:
            cmds = toolset_commands(name)
        except KeyError:
            raise ToolError(f"unknown toolset {name!r}; expected one of {['core', *TOOLSETS, 'plugins', 'all']}") from None
        new = add(cmds)
        enabled.add(name)
        if new:
            try:
                await ctx.notify_tools_changed()
            except Exception:  # noqa: BLE001 - a client without list-changed support re-lists on its own
                pass
        return {"toolset": name, "added": new, "listed_tools": len(listed) + 4}

    @mcp.resource("openswx://model", description="Current document summary (feature tree, volume, state)",
                  mime_type="application/json")
    def model_resource() -> dict:
        return S.get_model()

    @mcp.resource("openswx://commands", description="Every command by toolset, with its one-line description",
                  mime_type="application/json")
    def commands_resource() -> dict:
        def line(n):
            return (S.COMMANDS[n]["doc"] or "").strip().splitlines()[0] if S.COMMANDS[n]["doc"] else ""
        return {ts: {n: line(n) for n in toolset_commands(ts)} for ts in ("core", *TOOLSETS)}

    @mcp.resource("openswx://feature/{name}", description="One feature of the active part: parameters, sketch, status",
                  mime_type="application/json")
    def feature_resource(name: str) -> dict:
        return S.get_feature(name)

    return mcp
