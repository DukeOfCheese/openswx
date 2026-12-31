# Architecture

A contributor's map of the code in this repository: where things live, what happens when a command runs, and
where to add code. It describes the code as it is, not as it should be.

## One command registry

Every action is a Python function decorated with `@command` from `openswx/session.py`.

```python
from openswx.session import command

@command(category="features")
def extrude(sketch: str, depth: float = 10.0) -> dict:
    """Docstring: what it does, its arguments and units, what it returns."""
    ...
```

The decorator wraps the function and records it in `session.COMMANDS[name]` with its `mutates`, `category`,
`mcp` flags and its docstring (`doc`). The docstring is the MCP tool description, so it is part of the
interface, not a comment.

The same registry feeds four surfaces:

| Surface | Entry point | Origin recorded in the log |
|---|---|---|
| Browser UI | `POST /api/command` in `openswx/server/web_server.py` | `ui` |
| MCP over HTTP | `/mcp`, mounted in `web_server.create_app` | `agent` |
| MCP over stdio | `openswx mcp` (`__main__.py` -> `mcp_server.py`, relaying through `mcp_bridge.py`) | `agent` |
| Python / CLI / tests | `openswx.api.Part`, `openswx.shell.cli`, `session.call` | `agent` / `ui` |

The command modules are imported by `openswx/commands/__init__.py`; `session.py` imports that package at the
bottom, then `openswx/collab/commands_collab.py`, then calls `openswx.system.plugins.load_all()`. Importing
`openswx.session` therefore registers every built-in command exactly once.

## Command lifecycle

1. **UI request.** `openswx/web/js/app.js` (`App.api`, `App.run`, `App.commandOrJob`) posts
   `{"name": ..., "args": {...}}` to `/api/command`. Long-running commands go through the `start_job` command
   instead (see [Threading and jobs](#threading-and-jobs)).
2. **Server.** `web_server.create_app` installs `openswx/server/security.py`'s `Guard` middleware (token,
   loopback/origin checks, view-only links), then `run_command` rejects writes on a view-only link and calls
   `await asyncio.to_thread(S.call, name, args, "ui")` so the event loop is not blocked.
3. **Dispatch.** `session.call` checks that the command exists and that the arguments fit its signature
   (`argument_problem`), sets the thread-local origin (`ui` or `agent`), and invokes the decorated wrapper.
4. **Wrapper.** The `@command` wrapper in `session.py`:
   - confines file arguments to `OPENSWX_WORKSPACE` for agent calls (`FILE_ARGS`, `_check_workspace`; the
     file tree's root and key through `WORKSPACE_CHECKS` (`files.check_workspace`), a batch's commands one
     by one, and files a command finds itself through `confine`);
   - takes `APP.lock` (a 30 s timeout, not a wait forever) and records the command in `APP.running`, which
     `/api/health` reports as `busy`;
   - runs collaboration hooks (`COMMAND_HOOKS`, `before` / `after`) for the outermost mutating command;
   - watches a clean document and marks it dirty if a command changed it without setting `dirty` itself
     (`_fingerprint`, `_mark_dirty`);
   - runs the function body;
   - maps `DocumentError`, `FeatureError`, `SketchError`, `ValueError`, `KeyError` and `FileNotFoundError`
     to `CommandError` (the message a user or agent sees); unexpected exceptions keep their traceback and are
     logged as defects;
   - calls `APP.bump`, which increments `APP.version`, appends to `APP.log` (last 200 entries) and is what the
     SSE stream watches;
   - records the command in the active document's journal (`_journal`, skipped for `NO_JOURNAL` and `pdm_`,
     `macro_`, `collab_` commands) and starts the autosave thread on first change.
5. **Document change.** A command such as `extrude` (`openswx/commands/features.py`) calls
   `APP.doc.add_feature(...)`. `openswx/core/document.py` takes an undo checkpoint, inserts the feature and
   calls `rebuild()`.
6. **Rebuild.** `PartDocument.rebuild` walks the active feature list, evaluates equations and configuration
   overrides, and calls the builder for each type from `core/features/`'s `BUILDERS`. A content hash of the
   feature chain lets `_rb_cache` resume from the first changed feature. `core/sketch.py` solves sketches,
   `core/naming.py` gives faces persistent names, and each feature's result or error lands in `document.state`.
   The document's `revision` goes up, `dirty` is set.
7. **Mesh.** `PartDocument.mesh()` (`core/document.py`) tessellates the body via `core/geom.tessellate` and adds
   sketch, plane and reference overlays. The UI fetches it after a version change, not on every command: the
   binary `GET /api/mesh.bin` it prefers (typed-array buffers, decoded by `viewport.decodeMeshBinary`), falling
   back to `GET /api/mesh` JSON.
8. **Live update.** `GET /api/events` in `web_server.py` is a server-sent-event stream: it polls `APP.version`
   (and the collaboration revision) every 50-150 ms and sends `data: {"version": ..., "last": ...}`. `app.js`
   reloads `GET /api/state` and the mesh when the version differs, and shows agent-origin commands in the
   activity pane.

`POST /api/preview` is the exception to the mutation path: `session.preview` (same file) runs a whitelisted
feature command (`preview_refusal`) on a throw-away copy of the active document and returns its mesh without
touching the real document, the undo stack or the journal.

## Package layout

| Path | Contents |
|---|---|
| `openswx/session.py` | `APP` (the `Application` object: documents, active document, lock, version, log, running commands), the `@command` registry, `call`, `preview`, workspace rules, command hooks, journal helpers, the `Application` lifecycle. `COMMANDS` is the single source of truth. |
| `openswx/api.py` | `Part` / `Sketch`: a small object API over `session.call`, for notebooks and scripts. |
| `openswx/core/` | The model. `document.py` (`PartDocument`: features, rebuild, undo, save/load), `assembly.py` (`AssemblyDocument`: components, mates, solver), `sketch.py` (constraint solver), `features/` (`BUILDERS`, mass properties, shape encoding), `geom.py` (tessellation and references), `naming.py` (persistent face names), `equations.py`, `materials.py`, `advanced.py`, `sheet_more.py`, `hardware.py`. |
| `openswx/commands/` | The commands, grouped by area: `document.py`, `sketch.py`, `features.py`, `assembly.py`, `asm.py`, `drawing.py`, `simulation.py`, `more/`, `mfg.py`, `app.py`, `tol.py`, `review.py`, `settings.py`, `blocks.py`, `simreport.py`, `std.py`. `support.py` holds the shared helpers (selection specs, foreign-file readers, drawing/simulation edits) that command modules import; `session.py` re-exports the moved names. |
| `openswx/exchange/` | File formats: `sldprt.py` (SOLIDWORKS reader), `sw_tree.py`, `sw_sketch.py`, `sw_rebuild/`, `sw_drawing.py`, `parasolid.py` / `parasolid_write.py`, `dxf_io.py`, `fcstd.py`, `migrate.py` (native format versions). |
| `openswx/drawing/` | `drawing.py`, `drawing_sheets/`, `drawing_more.py`: sheets, views, annotations, tables, and export. |
| `openswx/analysis/` | `fea.py`, `fea_tet.py` (optional Netgen mesher), `cfd.py`, `tolerance.py`, `inspection.py`, `render.py`, `evaluate.py`, `analysis_more.py`, `fea_more.py`. |
| `openswx/manufacturing/` | `cam.py`, `plastics.py`, `piping.py`, `electrical.py`, `ecosystem.py`: CAM, G-code, fill analysis and routing. |
| `openswx/system/` | `settings.py`, `recovery.py` (autosave), `snapshots.py` (shared undo storage), `jobs.py` (background jobs), `isolated.py` (child-process file readers), `cache.py`, `plugins.py`, `applog.py`, `security`-adjacent helpers, `recent.py`, `shares.py` (which network shares a stored path may lead to), `updates.py`, `fileassoc.py`. |
| `openswx/server/` | `web_server.py` (FastAPI app, REST, SSE), `mcp_server.py` (tools and toolsets), `mcp_bridge.py` (stdio-to-HTTP relay), `security.py` (token, origin, view-only links). |
| `openswx/shell/` | `cli.py` (headless one-shot commands: `convert`, `render`, `massprops`, `check`, `drawing`, `script`, `diff`), `desktop.py` (pywebview window around the same server). |
| `openswx/web/` | The UI: `index.html`, plain ES modules in `js/` (`app.js` plus mixins in `js/mixins/`, `more.js`, `mfg.js`, `home.js`, `files.js`, `collab.js`, `drawing.js`, `sketcher.js`, `viewport.js`, `propman.js`, `keys.js`), styles in `css/` (one file per widget group, imported by `style.css`), SVGs in `svgs/`, vendored libraries in `vendor/`. No build step. |
| `tools/` | `gen_command_docs.py` (generates `docs/commands.md`), conformance cases, benchmarks, SOLIDWORKS survey. |
| `packaging/` | `entry.py`, `openswx.spec` (PyInstaller), `build.py`, `build_linux.sh`, smoke tests. |

`session.py`, `api.py` and `icons.py` stay at the top level because they are shared entry points.

## Threading and jobs

- **Command lock.** `APP.lock` is an `RLock` held for the whole outermost command; nested commands
  (a command calling another) reuse it. This serialises model changes with undo, autosave and collaboration
  view updates. `session.unlocked()` releases it around a long read-only computation (used by solvers), then
  takes it back, so the UI can still orbit and measure.
- **Busy state.** `APP.running` maps thread id to `(command, start time)`; `APP.busy` reports the longest
  running command, exposed by `GET /api/health`. The UI uses it to warn instead of hanging.
- **Jobs.** `openswx/system/jobs.py` runs a long command on a worker thread, with `jobs.progress()` (which
  raises `jobs.Cancelled` after a cancel) and `jobs.start` / `get` / `cancel` / `wait`. The commands
  `start_job`, `job_status` and `cancel_job` (`openswx/commands/app.py`) expose them; `app.js`'s
  `commandOrJob` shows a progress toast for the commands listed in `web/js/lib/constants.js` (`LONG_JOBS`).
  A command that finished before the cancel reached it ends as `done` with `cancel_too_late`, except the few
  calculations that leave nothing behind (`jobs._LEAVES_NOTHING`), which end as `cancelled`.
- **Autosave.** `openswx/system/recovery.py` starts a daemon thread when the first change bumps the
  application version. It writes dirty documents to `<home>/recovery/<pid>-<time>/` with a heartbeat, so a
  later start can offer them back; a clean exit removes the folder.
- **Isolated readers.** `openswx/system/isolated.py` reads foreign CAD files in a child process (so a kernel
  crash or hang costs one file, not the application); `OPENSWX_ISOLATE=off` keeps it in-process for tests.
- **Collaboration.** One network thread holds the WebSocket of every cloud part (`openswx/collab/net.py`), and
  one applier thread shows what arrives under `APP.lock` (`openswx/collab/doc.py`; see below).
- **Tests.** `tests/conftest.py` sets `OPENSWX_ISOLATE=off`, `OPENSWX_PLUGINS=off`, `OPENSWX_AUTOSAVE=off`,
  `OPENSWX_LOG=off`, `OPENSWX_TRAY=off` (no tray icon from `openswx mcp`) and a temporary `OPENSWX_HOME`, and
  clears `APP.documents` before each test.

## Documents, persistence, undo and snapshots

- **Documents.** `Application.documents` is `{name: document}` and `Application.active` names the current one.
  `active_doc` creates a throw-away `Part1` on demand; `open_part`, `new_part` and `new_assembly` manage the
  active document. Assemblies are `core/assembly.py`'s `AssemblyDocument`; they use `live_docs` to resolve
  component parts by name. Each component also keeps a copy of its part (`part`) and, when the part has its own
  file, a `file` reference relative to the `.oswasm`: `AssemblyDocument.save` saves linked parts to their files first,
  and `refresh_from_files` (on open) reads them back, falling back to the copy when a file is missing.
- **Native format.** `.oswprt` / `.oswasm` are JSON written by `PartDocument.to_dict` and read by
  `PartDocument.load_dict`, with `openswx/exchange/migrate.py` upgrading older versions; `.oswdrw` is the
  drawing document written by `save_drawing_document`. A file holds the
  feature tree, parameters, sketches, configurations, variables, properties, appearances and, when known, the
  command journal that rebuilds the document (`export_script` replays it). `save` / `open` are in
  `core/document.py`; `save_part` / `open_part` are in `commands/document.py`.
- **Rebuild is the source of truth.** Geometry is never serialised as the model: it is recomputed from features
  by `rebuild()`. The imported B-rep of a foreign file is one of the feature parameters (`encode_shape`).
- **Undo / redo.** Every mutating document operation calls `_checkpoint()`, which packs `to_dict()` into
  `openswx/system/snapshots.py` and keeps the last 100 entries. `snapshots.pack` replaces long strings (an
  imported body, an embedded component) with content-addressed references to one shared store, so a hundred
  undo steps hold the body once. `undo` / `redo` unpack a snapshot and `load_dict` it.
- **What a component follows.** `core/sources.py` is the one place that says which file or open document a component of a
  local assembly shows: the document open from its own file, or, for a part without one, the very document it came from;
  never one that only has the same name. The components of one part share a `Source`, and undo steps hold the same
  objects, so a save, rename, move or close applies to every state Undo can bring back.
- **Inserted parts.** An `insert_part` feature of a local part names a file and is built from it. In a cloud part
  (`PartDocument.follows_files` is False) it is built from the shape in the feature's `stored_shape` (a list of one, which
  the sync engine sends as one value), and the path is only a name. `core/inserted.py` reads, checks and describes stored shapes. A part leaves the Cloud through
  `to_dict()`, which marks inserted parts without a shape (`stored_shape: null`), so their paths are not followed
  either; `to_dict(as_shared=True)` is the content as the server has it. `update_inserted_part` reads a file again.
  Before a shape is stored in a cloud part, `inserted.taken` lists the files it takes along that the user did not give on
  this computer, and `system/insertask.py` ends the command with a question (`session.Asks`, which the outermost command
  returns as `{needs: "inserted_files"}`); the answer is a command of its own, then the command is run again.
  What the user gave is remembered for one part (`shares.whose`: its file, its cloud document or the open document), and
  `shares.same_inserted` carries it over when that part is saved, renamed or put in the Cloud; for a file that is replaced,
  moved away or deleted by openswx it is dropped (`saved_inserted`, `moved_inserted`, `forget_inserted`). `inserted.with_shapes`,
  which every way into the Cloud goes through, leaves out what has no answer.
- **An agent's request into the Cloud.** `files_copy`, `files_move`, `collab_enable` and the commands that store a file in an open
  cloud document (`agentfiles.INTO`, `inserted.store`) tell `insertask.check` what goes (`insertask.going`). For an agent it puts
  that and the files without an answer into one question. A yes is kept for the request (command, active document, arguments) until it is made
  again (`begin`), and counts when the kind, the server and the target are the same, nothing more goes or leaves than was listed, and all of it is as it
  was (`stamp`: what an open document holds and its file's time and size, so opening or closing a file is no change). While the
  request runs, `insertask.refused` turns away every command of an agent that changes or writes something, or changes the sign-in (`insertask.ACCOUNT`), once it has the command
  lock, and the request does not begin while another such command is half done. So what was asked about is what is sent, but for
  files that others change: `insertask.still` and `along` look at those again where they are read for the upload. The request sends to the server that
  was asked about only: `commands_collab._server` takes the token from `insertask.token_for`, which stops the request when the user has
  signed in to another one, or with another account, meanwhile. A no is kept for the kind, the server, the account, the target and that list. When a command that puts a file into an open document
  fails and changed nothing, its yes is given back (`done`). Not in a batch, and not for a script that has not said it is the user's.
- **An agent's request that changes access.** `collab_invite`, `collab_set_role`, `collab_remove_member`, `collab_set_project_role`,
  `collab_remove_project_member`, `collab_set_library` and `collab_copy_project` look up who and what they are about on
  the server and call `insertask.access`, which asks through the same question (`goes` of kind "access": a title, facts and notes). A yes
  is kept for the server, the account and what is sent, and counts while the names and roles that were shown are the same. The
  command sends the ids it looked up, over the same connection. A yes comes back when the request did not get out (`sending`).
  `files_delete` in the Cloud asks in the same way: a yes is for the documents and folders that were in the folder (`Cloud.goes_with`), and
  it is refused when the server does not list them. A no to a delete is for the folder or document, whatever it is called or holds by then
  (`always_no`). `insertask.touched` remembers, in memory, what an agent renamed or moved there, and the question says it. `collab_accept_invite`, `collab_link_provider`, `collab_unlink_provider`, and `collab_sign_in` with an invitation, are for the user only.
- **Component files from outside the assembly's folder.** The plan of an assembly on its way into the Cloud lists them
  (`asmplan.Outside`). `_Gather.asked_about` says which they are: files that are not in the folder of the assembly that is moved
  or copied, or below it. That folder also counts for the files of its subassemblies. A Local root is nobody's own folder, and
  files outside the Local folders are always listed, also in the folder of an assembly that lies there. A folder that the user moves or copies whole (`chosen`, never an agent's)
  counts with all that is in it. Then `asmmove.files_to_ask` puts those that the user did not choose for that assembly into the same
  question. Inserting or replacing a component notes its file for the assembly (`shares.note_component`), as does saving a
  part that was made here and had no file yet; it is kept and carried over like the files of inserted parts, also when openswx moves the
  component's file; when openswx deletes that file, or moves another one into its place, it is dropped (`forget_deleted`,
  `_moved_components`). The list that `files_move` shows, with each path and whether the file leaves, counts as the user's answer
  (`insertask.tell`), not as one from an agent. An agent with a workspace gets only the names of files elsewhere
  (`commands/files.py`, `in_workspace`). A file that is left out is replaced by the copy in the assembly's
  own file: an open assembly holds what it read from the component's file, and saving writes that into it. So the copies are
  taken when the user has answered, before anything is saved, and the plan is made again with them (`left`); saving then leaves
  those files and copies as they are. When such a copy is not what the assembly shows, the assembly stays `dirty`, so closing it
  asks and its recovery copy stays; while the move goes on, `sources.edited` tells that apart from edits
  (`AssemblyDocument.is_short`). With an agent workspace, a file outside it is not used at all: its component is the copy in the
  assembly's file, whatever is open (`_Gather.its_copy`), and saving leaves both alone (`Plan.alone`). The copy of a subassembly brings the copies of its own parts, so no file joins the plan
  this way. `files_move` compares the final plan with the list that was shown and shows it again when a file, or an assembly that
  stays and uses what leaves, was not in it. It does so before and after saving; the files of open documents that are saved
  first count as leaving (`Plan.leaving_once_saved`). `move_in` takes only the loose parts that were looked at (`loose`).
- **Slow drives.** An edit asks for the date of every inserted file. `system/slowdrives.py` adds up the time for each drive,
  and the user can have the files there looked at only on Rebuild. That is about what is built already: a file that has to
  be read is always looked at. `advanced._LAST` has the version of each file that was found last, in any open part, and what it
  gave: it stands for a file that is not looked at or is out of reach, and steps made from another version are made again
  (`advanced.still_holds`).
- **Dirty tracking.** `PartDocument.dirty` is set by rebuilds; the `@command` wrapper additionally compares a
  fingerprint of a previously clean document, without its journal, to catch property-only edits (`_mark_dirty`).
- **Journal.** `session._journal` appends the command name and arguments to `document.journal` after each
  mutating command; commands about files and session state are excluded (`NO_JOURNAL`). This is what
  `export_script` and `openswx script` turn back into Python.
- **Recovery.** `recovery.save_now` writes dirty documents (and their metadata) using the same `to_dict`
  format; `recovery.recovered` lists copies whose process is gone, and the UI offers them on start
  (`list_recovered`, `recover_document`, `discard_recovered`).
- **Display state.** The mesh is derived on request (`PartDocument.mesh`) and carries a `revision`; nothing
  about tessellation is stored in the document.

## MCP

`openswx/server/mcp_server.py` builds the MCP server from the same `COMMANDS` registry.

- **Toolsets.** There are more commands than fit in an agent's context, so tools are grouped by command
  `category` in `TOOLSETS`. A connection starts with `core` (the list in `CORE`) plus `list_toolsets`,
  `enable_toolset` and `batch`. `enable_toolset` adds an area and notifies the client that the list changed.
  `OPENSWX_TOOLSETS` / `openswx mcp --toolsets` / `serve --toolsets` choose the starting sets.
- **Tool descriptions and hints.** A tool's description is the command docstring (`tool_description`); MCP
  annotations come from `mutates` and `DESTRUCTIVE` (`_annotations`). A command with `mcp=False` is not a tool.
- **Resources.** `openswx://model`, `openswx://commands` and `openswx://feature/{name}` are resources in
  `build_mcp`.
- **HTTP and stdio.** `python -m openswx serve` mounts the streamable-HTTP app at `/mcp`. `python -m openswx
  mcp` relays JSON-RPC through `openswx/server/mcp_bridge.py`: to the one open window (each window records its
  port in `~/.openswx/windows/`, `openswx/server/windows.py`), else to a server in its own process. The bridge adds a
  `connect_window` tool that replays the client's `initialize` on another server to move the agent, and notes on
  tool results that tell the agent to ask the user when there is no window, several, or a new one. `--standalone`,
  `--workspace` and `--toolsets` serve MCP over stdio from the process itself, as before.
- **Plugins.** Commands that came from a plugin carry a `plugin` marker in `COMMANDS`; they appear in the
  `plugins` toolset (`toolset_commands("plugins")`), which also shows up in `list_toolsets` when non-empty.
- **File formats.** `openswx/exchange/formats.py` is the one list of formats openswx opens, imports and exports.
  `open_part`, `import_file`, `export_file`, `list_file_formats`, the web UI's Open filter and Export menu, the
  desktop dialogs, `openswx convert`, `/api/download` and the Windows "Open with" keys all read it; a plugin adds
  to it with `plugins.register_format` (a reader and/or a writer). See `docs/plugins.md`.
- **Access control.** `openswx/server/security.py` requires the per-user token for `/api/` and `/mcp` unless
  started with `--no-token`, checks origins, confines remote access unless `--allow-remote`, and supports a
  view-only share token that the server rejects non-query commands for. `OPENSWX_WORKSPACE` additionally
  confines agent file arguments (`session._check_workspace`), also in batches and jobs, and the files that documents
  name (`shares.may_insert`). `PartDocument.save` and `AssemblyDocument.save` (and their `save_copy`) ask `session.in_reach`,
  so whatever saves a document for an agent writes only there; `save_part` then makes a copy of a document whose file is
  elsewhere, `_save_parts` leaves such a part unsaved and says so, and `autosave.hold_changed` keeps what an agent changed in
  one for the user's Save (its recovery copy says so too, `recovery.clean_exit` keeps that copy when nobody was asked, and
  `desktop.may_close` always asks). Other files a command writes besides the one it is given are in `agentfiles.also_written`; a
  default folder of openswx, and each file written into a folder it is given, goes through `session.confine`. While it is set, `/api/upload` takes files from the user's page only. An open document is shared with the agent: parts used
  in one that the user opened, put them into or edited are available to it.

## Collaboration

Live collaboration lives in `openswx/collab/` and is optional (`openswx[collab]`: the sync engine
`openswx_collab_core` and `websockets`). It speaks protocol 2 of an openswx-collab server 0.2 or later; the protocol
and the server live in the separate `openswx-collab` repository (`docs/protocol.md` there is the contract).

- `commands_collab.py` adds the `collab_*` commands (sign in, share, open, lock, history, revert, presence, the
  team on Home). Every network wait runs inside `session.unlocked()`, never holding `APP.lock`.
- `doc.py` holds one `DocClient` per open cloud part around the sync **engine** (`openswx_collab_core.Engine`),
  which keeps the confirmed document, the queue of changes not yet answered, undo, and what each server answer
  means. It never touches the open `PartDocument`.
- `session.COMMAND_HOOKS` is the integration point. After each outermost mutating command, still under
  `APP.lock`, the hook hands `doc.to_dict()` to the engine (`local_change`), appends the record to the local
  store (fsync) and queues the frame. **Nothing waits for the server**: a change the server refuses comes back
  later as a rollback, shown as a toast. Undo and redo on a cloud part go to the engine (`redirect`) and work
  offline.
- The **applier** (one thread) takes `APP.lock`, hands the frames that arrived to the engine (`receive`), patches
  the open part in place with the operations that come back (`patch.py`) and rebuilds from the first feature
  they touch (the rebuild cache keeps everything before it), so another user's change never lands mid-command
  and a one-feature change rebuilds only from that feature.
- `net.py`: one asyncio thread for every cloud part's socket, reconnecting with back-off (0.5 s doubling to 30 s);
  frames are never queued across a drop (the engine resends what is pending after the next welcome).
- `store.py`: each cloud part's snapshot and queue of changes on disk (`<home>/collab/docs/<host>/<id>/`), so a
  part opened on this computer before opens offline, even after a crash, and sends its changes when the
  connection is back. Home's file browser shows the Cloud listings last seen there (`files/cloud.py`).
- Feature ids are made by the client (`<user id>.<client id>.<n>`, `ids.py`), so features are created offline;
  a feature name someone took meanwhile is refused (`name_taken`) and renamed to the next free one without a
  toast, and two people's items in one sketch with one label are relabelled by the side still pending.
- `copies.py`: when changes made offline or more than 30 s earlier are rolled back, the part as it was is kept
  as `<documents>/Sync copies/<part> (your edits, <YYYY-MM-DD HH-MM>).oswprt`.
- `issues.py`: the Sync issues list (`collab_issues`). Every rollback of a refused change is an issue kept on disk
  (`<home>/collab/docs/<host>/issues/`) with the document right after it (the engine's `live()`) and as you had
  it, so Apply again re-makes the edit on the part as it is now as one change the engine judges; held queues
  (from the part's client or store), kept copies and failed moves (`files/transfer.py`) are issues too.
- `blobs.py`: strings of 16 KB or more (imported bodies) travel as content-addressed blobs, uploaded before the
  change that names them and fetched before a frame that refers to them is applied.
- The web server exposes `GET /api/collab` and `POST /api/collab/presence`; presence is handled without the
  command lock so moving a pointer does not wait for a rebuild. The SSE stream carries a `collab` revision and
  the status fields that changed.
- Cloud assemblies: `asmdoc.py` (`AsmClient`, the `DocClient` of an assembly) pins each component to a state of
  another document instead of holding a copy. `resolve.py` fetches the pinned tree off the command lock into the
  state cache (`states.py`, `<home>/collab/docs/<host>/states/`, trimmed to `state_cache_mb`), and the network thread
  fetches the states a frame pins before the applier shows it; `asmform.py` fills the assembly's content with
  those states and shows remote changes as given (positions as solved by their author, nothing sent back).
  `updates.py` is the update check (`GET .../references`, one thread for every open assembly), the banner,
  Review and Update.
- `auth.py` handles accounts and tokens, `backup.py` local copies.
- Tests: `tests/test_collab_live.py`, `test_collab_cloud_home.py` and `test_collab_e2e.py` run two openswx
  processes (`tests/collab_peer.py`) against the built Rust server (`tests/collab_server.py`), the e2e ones
  through relays the test cuts (offline, restart, kept copies, 20 drops in a row), and
  `test_collab_assembly_live.py` three (an owner, an editor, a viewer) on one cloud assembly; `test_collab_speed.py`
  times a 5 MB part (marker `collab_speed`, deselected by default: `pytest -m collab_speed
  tests/test_collab_speed.py -s`).

## Web UI

The UI is served statically from `openswx/web/`. `index.html` is a single page; `web_server.index` injects the
SVG sprite (`openswx/icons.py`, built from `web/svgs/`) and, when appropriate, marks the Home page as the
start page. `js/app.js` is the `App` core: it owns the command call, the SSE connection, the refresh loop
(`refreshOnce` fetches `/api/state` and the mesh: `/api/mesh.bin`, or `/api/mesh` JSON when that fails) and
document-recovery prompt. Mixins in `js/mixins/`
(`ui`, `tree`, `sketch-pm`, `input`, `features`, `panels`, `files`, `settings`) and `more.js`, `mfg.js`,
`home.js`, `files.js` (Home's file browser), `collab.js` add methods to `App`; they must not reuse an `App` method name
(`tests/test_web_mixins.py`).
`viewport.js`/`sketcher.js`/`drawing.js`/`propman.js` are the 3D viewport, sketch editor, drawing editor and
property manager. Styles live in `web/css/`, one file per widget group imported in order by `style.css`.

## Where to add code

- **A new command:** write a `@command` function in the module for its area under `openswx/commands/`, give it
  a real docstring (arguments, units, return value), add it to that module's `__all__`, and make sure a test
  names it. Run `python tools/gen_command_docs.py`; `tests/test_docs.py` checks the generated doc, the
  description length and the test coverage. If you add a built-in category, add it to `TOOLSETS` in
  `openswx/server/mcp_server.py` (otherwise only `all` reaches it; plugin commands reach agents through the
  `plugins` toolset).
- **A new document feature type:** implement the builder in `openswx/core/features/` (`BUILDERS`), store
  plain JSON parameters, and expose it through a command. Add a test with an independent check (analytic
  volume/area or a stored reference), not a number copied from the code's output.
- **A new file format:** add the reader/writer under `openswx/exchange/`, call it from `session._import_file` or
  `commands/document.py`'s export path, and keep format facts in `docs/re/` before implementation.
- **A new module:** it is collected into the desktop build automatically by `collect_submodules` in
  `packaging/openswx.spec`; a new package directory still has to be added to `[tool.setuptools] packages` in
  `pyproject.toml`.
- **An extension without touching the tree:** publish a package that declares an `openswx.plugins` entry
  point; see `docs/plugins.md`, `examples/openswx-gears/` and `openswx/system/plugins.py`.
- **A UI feature:** add a method to a mixin (never shadow `App`), a CSS file under `web/css/` if it is a new
  widget group, and an SVG in `web/svgs/` for a new pictogram; no build step is involved.
