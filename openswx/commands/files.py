"""The file tree as commands, for the page and for MCP agents: roots, listing, new folders, rename, move,
delete and open, over the providers of openswx/files (Local folders, and the Cloud).

Entries come back as plain dicts (`can` a sorted list, `path` a list). A provider may talk to the collaboration
server; the command lock is let go while it does, so another command is never held up by a slow
server (the Cloud provider does it around each request). Opening one runs with the lock.

A Local file open in this openswx follows a rename or move made here and cannot be deleted from here. One open
in another openswx window (another process) is not known here: renamed, moved or deleted from this window, that
window keeps its old path, and its next save writes the file there again.
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

from openswx.core import sources
from openswx.core.document import DocumentError
from openswx.system import insertask, shareask, shares
from openswx.session import APP, command
from openswx.system.browser import child_env, windows_program

__all__ = ["files_roots", "files_list", "files_mkdir", "files_rename", "files_move", "files_copy", "files_delete",
           "files_open", "files_reveal"]


def _plain(e) -> dict:
    return {k: sorted(v) if isinstance(v, frozenset) else list(v) if isinstance(v, tuple) else v
            for k, v in dataclasses.asdict(e).items()}


def _root(root_id: str):
    from openswx import files
    roots = files.roots()
    for r in roots:
        if r.id == root_id:
            return r
    raise DocumentError(f"no file root {root_id!r}; files_roots lists them: " + ", ".join(r.id for r in roots))


def _target(prov, key) -> Path | None:
    """The file or folder a Local key names, resolved; None for a provider that is not on this disk, and for a
    link (renaming, moving or deleting a link changes the link only, never a file open through it)."""
    from openswx.files.local import Local
    if not isinstance(prov, Local):
        return None
    p = prov._locate(key)
    return None if p.is_symlink() else p.resolve()


def _open_under(target: Path | None) -> list[tuple]:
    """The open documents whose file (or drawing file) is `target` or inside it: (document, attribute, path)."""
    if target is None:
        return []
    found = []
    for doc in APP.documents.values():
        for attr in ("path", "drawing_path"):
            v = getattr(doc, attr, None)
            if not v:
                continue
            try:
                p = shares.real(v, doc)
            except OSError:
                continue
            if p == target or target in p.parents:
                found.append((doc, attr, p))
    return found


def _free_place(wanted: Path | None, found: list[tuple]) -> None:
    """Refuse to put something where an open document has its file while that is not there (deleted meanwhile): two
    documents would then have the same file."""
    if wanted is None or os.path.lexists(wanted):
        return  # (something is there: the item gets a name with a number)
    taken = [d for d, _, _ in _open_under(wanted) if not any(d is x for x, _, _ in found)]
    if taken:
        raise DocumentError(f"{wanted.name} is the place of the open document {APP.name_of(taken[0])}: close that first, or "
                            f"use another name")


def _moved(prov, found: list[tuple], old: Path | None, entry) -> None:
    """After a rename or a move inside a root: the open documents and the assemblies that use the files follow."""
    if old is None:
        return
    from openswx.commands.document import _shown_again
    new = prov.root.joinpath(*entry.path).resolve()
    if found:
        _follow_local(found, old, new)
    shares.moved_inserted(old, prov.root.joinpath(*entry.path))  # (a link itself, not what it leads to)
    sources.moved(old, new)  # (the assemblies refer to their parts where they are now, open or not)
    _shown_again()


def _follow_local(found: list[tuple], old: Path, new: Path) -> None:
    """A file or folder with open documents in it was renamed or moved (command lock held): they keep pointing at
    their file, so the next save writes where the file is now; Recent follows; a tab that carries the file's name
    takes the new one."""
    from openswx.system import recent
    for doc, attr, p in found:
        setattr(doc, attr, str(new / p.relative_to(old)) if p != old else str(new))
        if attr == "path" and p == old and doc.name == old.stem and new.stem != old.stem:
            key = next((k for k, v in APP.documents.items() if v is doc), None)
            name, n = new.stem, 2
            while name in APP.documents and name != key:
                name, n = f"{new.stem} ({n})", n + 1
            if key is not None and name != key:
                items = [(name if k == key else k, v) for k, v in APP.documents.items()]
                APP.documents.clear()
                APP.documents.update(items)  # (in place, in the same order: others hold this dict)
                doc.name = name
                if APP.active == key:
                    APP.active = name
                if isinstance(APP.context, dict) and APP.context.get("part") == key:
                    APP.context["part"] = name
    recent.relocate(old, new)
    APP.version += 1


# The Local places each command reads or changes, as (root argument, key argument, changed): with an agent
# workspace set, an agent's request may name only places inside it (a changed item strictly inside: renaming or
# moving the workspace itself would take it out). Cloud entries are not on this disk and are not limited. Every
# files_* command must be listed (session refuses an agent's request for one that is not); () names no place.
_PLACES = {
    "files_roots": (),
    "files_list": (("root", "key", False),),
    "files_mkdir": (("root", "parent", False),),
    "files_rename": (("root", "key", True),),
    "files_move": (("root", "key", True), ("to_root", "to_key", False)),
    "files_copy": (("root", "key", False), ("to_root", "to_key", False)),
    "files_delete": (("root", "key", True),),
    "files_open": (("root", "key", False),),
    "files_reveal": (("root", "key", False),),
}


def check_workspace(name: str, ws: Path, arguments) -> None:
    """session._check_workspace for the files_* commands (an agent's request, a workspace set): every Local entry
    the command reads or changes (its source, and the folder it writes into) must resolve inside the workspace
    `ws` (links followed, so none leads out of it); CommandError otherwise. A root or key the command itself
    would refuse is left to it, except a key that would leave its root."""
    from openswx.files.local import Local
    from openswx.session import CommandError
    for root_arg, key_arg, changed in _PLACES.get(name, ()):
        root_id, key = arguments.get(root_arg), arguments.get(key_arg)
        if not isinstance(root_id, str):
            continue
        try:
            prov = _root(root_id)
        except DocumentError:
            continue  # (no such root: the command says so)
        if not isinstance(prov, Local):
            continue
        try:
            if key is not None and not isinstance(key, str):
                raise ValueError(key)
            p = prov._real.joinpath(*prov._parts(key)).resolve()
        except (OSError, ValueError):
            p = None
        if p is None or not (ws in p.parents or (p == ws and not changed)):
            where = "/".join([prov.root.name, *(str(key).replace(chr(92), "/").split("/") if key else [])])
            raise CommandError(f"{name}: {where!r} ({root_id}) is outside the agent workspace {str(ws)!r}; agents "
                               f"may only read and change files there")


from openswx import session as _S  # noqa: E402
_S.WORKSPACE_CHECKS.update(dict.fromkeys(_PLACES, check_workspace))


def _run(fn, *args):
    """A provider call (the Cloud lets go of the command lock itself while it waits for the server, and takes it
    only to rename an open part); a disk error becomes a readable one."""
    try:
        return fn(*args)
    except PermissionError as exc:
        raise DocumentError(f"not allowed: {exc.filename or exc}") from exc
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise DocumentError(f"the file system refused: {exc}") from exc


@command(mutates=False, category="document")
def files_roots() -> dict:
    """The roots of the file tree, in the order the browser shows them: the Local ones (the documents folder,
    then the folders of the local_roots setting), then the Cloud when the collaboration extra is installed. Each
    is an entry {root, key, name, kind, path, can, sync, ...}; its `root` is the id the other files_* commands
    take. Signed out, the Cloud entry has sync.signed_in false (collab_sign_in)."""
    from openswx import files
    return {"roots": [_plain(_run(r.stat, None)) for r in files.roots()]}


@command(mutates=False, category="document")
def files_list(root: str, key: str | None = None) -> dict:
    """List a folder of a root (key: its address, from an entry's `key`; none lists the root itself; the Cloud
    goes organisation, project, folder; an organisation's library projects are under its "Libraries" entry,
    key libs:<org>, and `library` is true on them). Returns {parent, entries, unreadable}: each entry has root, key, name,
    kind (folder, part, assembly, file), path, size, modified, doc_id and role and online and sync (Cloud) and
    `can`, which of open, rename, move, delete, mkdir, create apply to it. Folders come first. The Cloud shows
    the listing saved on this computer when the server cannot be reached (parent.sync.offline)."""
    got = _run(_root(root).list, key)
    return {"parent": _plain(got.parent) if getattr(got, "parent", None) is not None else None,
            "entries": [_plain(e) for e in got], "unreadable": bool(getattr(got, "unreadable", False))}


@command(category="document")
def files_mkdir(root: str, name: str, parent: str | None = None) -> dict:
    """Make a folder called name in a folder of a root (parent: its key; none is the root itself; in the Cloud
    it is a project or a folder). Returns the new entry."""
    return _plain(_run(_root(root).mkdir, parent, name))


@command(category="document")
def files_rename(root: str, key: str, name: str) -> dict:
    """Rename a folder or file. A Cloud part keeps its open tab and Recent entry; a Local file that is open in
    openswx stays open and is saved to its new name. An agent may not change the ending of a file. Returns the entry."""
    from openswx.files.local import Local
    from openswx.system import agentfiles
    prov = _root(root)
    old = _target(prov, key)
    if _S.by_agent() and isinstance(prov, Local) and not prov._locate(key).is_dir():
        agentfiles.renamed(prov._locate(key).name, name)
    found = _open_under(old)
    _free_place(None if old is None else old.parent / name, found)
    was = _run(prov.placed, key) if root == "cloud" and _S.by_agent() else None
    try:
        e = _run(prov.rename, key, name)
    finally:  # (it can fail after the server has the new name)
        if was is not None and prov.may_have_changed:
            insertask.touched(prov.host, key, name=was[0])
    _moved(prov, found, old, e)
    return _plain(e)


@command(category="document")
def files_move(root: str, key: str, to_root: str, to_key: str | None = None,
               confirm_assemblies: Literal["copy", "move"] | None = None,
               changed_files: dict[str, Literal["cloud", "upload"]] | None = None) -> dict:
    """Move a folder or file into the folder to_key (none is the root itself) of to_root. Within a root it is a
    plain move (a Cloud part moves only inside its project; a Local file open in openswx stays open and is saved
    to its new place) and returns the entry in its new place.

    Local to Cloud (to_key: a project or folder key): each openswx part (.oswprt) becomes a cloud document there,
    and its local file goes to the recycle bin once the server has it; a part open in openswx stays open as the
    cloud part. A folder goes with its structure; SOLIDWORKS assemblies and other files are skipped and stay. If
    assemblies in the Local folders use any of the parts (or there are too many to check them all: complete
    false), nothing is moved and the answer is {needs: "confirm_assemblies", assemblies: [their files], parts:
    [...], complete}: call again with confirm_assemblies "copy" (the parts are copied to the Cloud and the local
    files stay, so the assemblies keep working) or "move" (moved anyway: those assemblies show them as missing).

    An openswx assembly (.oswasm), or a folder holding some, goes with every part and subassembly it uses, each
    once (a folder's assemblies together: those no other one uses are the assemblies, the rest their
    subassemblies), with the parts of the folder that no assembly uses, into cloud folders that keep the local
    layout; each component is pinned to the document its
    file became. Such a move always asks first: {needs: "confirm_assemblies", moved: false, moving: [{name,
    kind, source, how (new, reused: already in the Cloud from an earlier move or copy, from_copy: made from the
    copy the assembly keeps (detail says why), from_outside: a file outside the Local folders, uploaded, that
    stays), detail, folder, leaves (its file goes to the recycle bin), link (only when source is a link: the link goes,
    and the file it leads to, named here, stays)}], changed, leaving: [files], unsaved:
    [open documents of the move with unsaved changes], assemblies: [other assemblies that use what leaves],
    parts: [the files and links that leave], complete}. Call again with confirm_assemblies "move" (the unsaved documents
    are saved first, then every file that leaves goes to the recycle bin once the whole assembly is in the
    Cloud) or "copy" (saved too; every local file stays). A file changed since an earlier copy put it in the
    Cloud is listed in `changed` ({path, name, kind, doc_id}); until each is answered the move answers {needs:
    "changed_files", moved: false, changed}: give changed_files {path: "cloud" (keep the cloud document; the
    local file stays) or "upload" (a new document from the file)}. Open assemblies whose files leave reopen as
    the cloud assemblies. An agent's move never reads a file outside the agent workspace: a component whose
    file is outside it is made from the copy the assembly keeps.

    An agent's move or copy into the Cloud is asked about first, always: {needs: "inserted_files", waiting_for: "user", goes:
    {kind ("move" or "copy"), name, folder, count, files: [names], leaving: [names of the files that go to the recycle bin]},
    files, message}, and nothing was done. The user answers in the openswx window; tell them, and call this again with the same
    arguments once they have. Their yes is for that once: another target, copy instead of move, or more files is
    a new question, and confirm_assemblies "move" from an agent does not count as it. When they refuse, the call fails and
    says so. It is refused inside a batch: run it on its own.

    A file the user has not chosen on this computer goes along only when they say so (in the same question): the shape of an inserted part, and a
    component's file that they did not put in that assembly themselves, unless it is in the folder of the assembly that is moved
    or below it. (An assembly that lies directly in a Local root has no folder of its own; for the files of a subassembly the
    folder of the assembly that is moved counts. Files outside the Local folders are always asked about. When the user moves a
    whole folder, the files in it are not asked about.) The
    answer is then {needs: "inserted_files", files: [{name, used, kind ("inserted" or "component"), copy (of a component: what
    the assembly keeps, "other", "same", "none", or "some": not for all that use it), leaves (its file would go to the recycle
    bin)}], message} and nothing was done (more: how many files are not named). The list with confirm_assemblies does not
    count as the user's answer when an agent confirms it. The user answers in the openswx window;
    call this again then, with the same arguments. A component whose file they leave out is made from the copy the assembly
    keeps, a subassembly with the copies of its own parts; its unsaved changes stay unsaved. With no copy it has no shape, and
    `warning` names it. When more goes in the end than the list said, the move answers "confirm_assemblies" once more.
    `warning` also names the components that were made from copies, and an assembly that stays here with unsaved changes: its
    file keeps the copies it had, and saving it (save_part) stores what it shows. What comes into a moved folder after it was
    looked at stays there (skipped).

    Cloud to Local copies, as files_copy does (the cloud part or assembly stays). A move that failed partway can be
    run again: what is in the Cloud already is not made twice. Across roots returns {items: [{name, source, state
    (ok, skipped, failed), reason, doc_id, path}], ok, skipped, failed} (copied: true for Cloud to Local); many
    files take a while, so run it with start_job to follow its progress (a cancel stops it between files: the
    result then has cancelled: true, the files not reached listed as skipped)."""
    if to_root != root:
        return _across(root, key, to_root, to_key, move=True, confirm=confirm_assemblies, changed_files=changed_files)
    prov = _root(root)
    old = _target(prov, key)
    found = _open_under(old)
    into = _target(prov, to_key) if old is not None else None
    _free_place(None if into is None else into / old.name, found)
    was = _run(prov.placed, key) if root == "cloud" and _S.by_agent() else None
    try:
        e = _run(prov.move, key, to_key)
    finally:  # (as in files_rename)
        if was is not None and prov.may_have_changed:
            insertask.touched(prov.host, key, folder=was[1:])
    _moved(prov, found, old, e)
    return _plain(e)


@command(category="document")
def files_copy(root: str, key: str, to_root: str, to_key: str | None = None,
               changed_files: dict[str, Literal["cloud", "upload"]] | None = None) -> dict:
    """Copy a folder or part between the Local roots and the Cloud, keeping the original. Cloud to Local (to_key:
    a Local folder key, none for the root): each cloud part is saved as an .oswprt file with its imported bodies
    (offline, from what is kept on this computer), folders with their structure, names already taken get " (2)".
    A cloud assembly is saved into a new folder named after it: the assembly as an .oswasm and one file for each
    state of a part (.oswprt) or subassembly (.oswasm) it pins, instances sharing it and a second state of one
    document getting " (2)"; every component has its `file` and its embedded copy, so the copy opens as a local
    assembly. Offline or inside a batch the states come from what is kept on this computer; a state not there is
    listed as skipped ("not available: ...") and its components are placeholders.
    Local to Cloud (to_key: a project or folder key): for an agent the user is asked first ({needs: "inserted_files", goes,
    ...}: see files_move; once they have answered, call this again with the same arguments). Each openswx part becomes a cloud document there and the
    local file stays (inserted files, and component files from outside the folder of the assembly, that the user has not chosen here are
    asked about first, {needs: "inserted_files"}: see files_move); an openswx assembly (.oswasm), or a folder holding some, goes with every part and
    subassembly it uses, each once, as files_move does it, without showing the list first and keeping every local file
    (open parts, the open assemblies copied, and the open documents those show go as they are on screen, unsaved
    changes included; nothing is saved). A file changed since an earlier copy put it in
    the Cloud must be answered first: the answer is then {needs: "changed_files", moved: false, changed: [{path,
    name, kind, doc_id}]}; call again with changed_files {path: "cloud" or "upload"}. Returns {items: [{name,
    source, state (ok, skipped, failed), reason, doc_id, path}], ok, skipped, failed}; run it with start_job to
    follow the progress of many files (a cancel stops it between files: cancelled: true, the rest listed as
    skipped)."""
    if to_root == root:
        raise DocumentError("files_copy copies between the Local roots and the Cloud; inside one root, use "
                            "files_move")
    return _across(root, key, to_root, to_key, move=False, confirm=None, changed_files=changed_files)


def _progress(fraction: float, message: str) -> None:
    from openswx.system import jobs
    jobs.progress(fraction, message)  # (in a job: shown, and a cancel stops it between files)


def _across(root: str, key: str, to_root: str, to_key: str | None, *, move: bool, confirm: str | None,
            changed_files=None) -> dict:
    from openswx.session import agent_workspace
    return in_workspace(_go_across(root, key, to_root, to_key, move=move, confirm=confirm, changed_files=changed_files), agent_workspace())


def in_workspace(out: dict, folder: Path | None) -> dict:
    """The answer `out` of a move or copy for a request kept in `folder` (an agent's workspace; None: no limit): files elsewhere
    are only named, without their folder. Nothing is looked up."""
    if folder is None:
        return out

    def said(p):
        there = Path(os.path.abspath(p)) if isinstance(p, str) and Path(p).is_absolute() else None
        return p if there is None or there.is_relative_to(folder) else there.name

    def linked(row):
        file = row.get("link")
        return {} if file is None else {"link": said(file), "detail": row["detail"].replace(file, said(file))}
    for k in ("moving", "items"):
        if isinstance(out.get(k), list):
            out[k] = [{**row, "source": said(row.get("source")), **linked(row)} for row in out[k]]
    for k in ("assemblies", "parts", "leaving"):
        if isinstance(out.get(k), list):
            out[k] = [said(p) for p in out[k]]
    return out


def _go_across(root: str, key: str, to_root: str, to_key: str | None, *, move: bool, confirm: str | None,
               changed_files=None) -> dict:
    from openswx.files import asmplan, transfer
    from openswx.files.cloud import ROOT, Cloud
    from openswx.files.local import Local
    if confirm not in (None, "copy", "move"):
        raise DocumentError(f"confirm_assemblies is 'copy' or 'move', not {confirm!r}"[:200])
    answers = asmplan.checked_answers(changed_files)
    src, dst = _root(root), _root(to_root)
    if isinstance(src, Local) and isinstance(dst, Cloud):
        from openswx.session import agent_workspace, unlocked
        within = agent_workspace()  # (an agent's move: no file inside the folder may come from outside it)
        entry = _run(src.stat, key)
        with unlocked():
            asms = _run(lambda: transfer.assemblies_in([entry], within))
        if asms:
            return _across_assemblies(src, entry, asms, to_key, move=move, confirm=confirm, answers=answers,
                                      within=within)
        keep = not move
        users: list = []
        cut: frozenset = frozenset()  # (what cut the check short, shown and moved anyway: no longer keeps a file)
        since = time.time()  # (assemblies saved from here on are looked at again before a file goes to the trash)
        if move:
            with unlocked():  # (it only reads the disk, perhaps for a long while: other commands run meanwhile)
                named = transfer.named_in([entry], within)
                parts = list(named)
                check = transfer.assembly_check(parts)
            users, complete = check
            if (users or not complete) and confirm is None:
                out = {"needs": "confirm_assemblies", "assemblies": [str(p) for p in users],
                       "parts": [str(asmplan.leaves_as(p, at)) for p, at in named.items()], "moved": False, "complete": complete}
                if not complete:
                    out["message"] = transfer.incomplete_message(check)
                return out
            keep = confirm == "copy"
            cut = check.cut
        with unlocked():
            named = transfer.named_in([entry], within)
            parts = list(named)
            asks = transfer.files_to_ask(parts, within)
            goes = insertask.going("copy" if keep else "move", parts[0].name if parts and entry.kind != "folder" else entry.name,
                                   [(p, p.name) for p in parts], target=to_key, folder=entry.kind == "folder",
                                   leaving=() if keep else [asmplan.leaves_as(p, at) for p, at in named.items()],
                                   **(transfer.place(to_key) if _S.by_agent() else {}))
            into = transfer.project_name(to_key) if asks or goes else None
        insertask.check(asks, without=True, project=into, goes=goes)
        return _run(lambda: transfer.move_in([entry], to_key, on_progress=_progress, keep_local=keep,
                                             within=within, accepted=users, since=since, accepted_cut=cut,
                                             expected=frozenset(), loose={_norm(p) for p in parts})).to_dict()
    if isinstance(src, Cloud) and isinstance(dst, Local):
        entry = _run(src.stat, key)
        out = _run(lambda: transfer.copy_out([entry], to_key, on_progress=_progress, to_root=to_root)).to_dict()
        return {**out, "copied": True} if move else out
    raise DocumentError(f"{'moving' if move else 'copying'} goes between a Local root and the Cloud ({ROOT}); "
                        f"between two Local roots it is not available yet")


def _norm(p) -> str:
    return os.path.normcase(str(p))


def _across_assemblies(src, entry, asms: list[Path], to_key: str | None, *, move: bool, confirm: str | None,
                       answers: dict, within: Path | None) -> dict:
    """files_move / files_copy of Local entries holding openswx assemblies (`asms`) into the Cloud: the plan made
    and checked first with the command lock let go (what will go, what changed, which other assemblies use what
    leaves), the confirmation asked (a move), the changed files asked about, the unsaved documents saved (a
    confirmed move; planned again then, so a file the saving changed since an earlier copy is asked about too),
    then transfer.move_in does the move. The list is shown again when what goes in the end is more than it said."""
    from openswx.files import asmmove, asmplan, transfer
    from openswx.session import by_agent, unlocked
    real = src._resolve(entry.key)
    folder = real.is_dir()
    chosen = [real] if folder and not by_agent() else []  # (the user asks for all that is in it)
    link = None if folder else src._item(entry.key)
    since = time.time()  # (assemblies saved from here on are looked at again before a file goes to the trash)
    with unlocked():  # (the assemblies are read with the command lock let go)
        tops = transfer.assembly_tops(asms, within)
        at = transfer.named_in([entry], within, transfer.ASSEMBLY)

    def plan_of():
        shown = transfer.tops_as_shown(tops, [link if link is not None else at.get(t, t) for t in tops])  # (as on screen)
        with unlocked():  # (the disk is read, and the server asked, with the command lock let go)
            return _run(lambda: asmmove.plan_move(shown, to_key, within=within,
                                                  anchor=real.parent if folder else asmplan.AT_FIRST_TOP,
                                                  answers=answers, left=left, chosen=chosen))
    left: dict = {}  # (component files to go without)
    plan = plan_of()

    def first_saved() -> set[str]:
        """The files of the open documents that are saved before anything goes (command lock held)."""
        return {_norm(shares.real(d.path, d)) for d in _unsaved(plan, leave_alone())} if move else set()

    def left_files() -> set[str]:
        """The files to go without, but for one that goes for another component."""
        return {_norm(u.path) for uses in left.values() for u in uses.values()} - plan.files()

    def loose_in() -> dict[Path, Path]:
        """The parts of the folder that no assembly of it uses, each with its path there (command lock let go)."""
        mine = {_norm(p) for p in [*asms, *plan.assembly_paths()]} | left_files() | {_norm(p) for s in plan.sources.values() for p in (s.path, s.screen) if p is not None}
        return {p: named for p, named in transfer.named_in([entry], within).items() if _norm(p) not in mine} if folder else {}

    def rows_of(loose: dict[Path, Path]) -> list[dict]:
        """`loose` as rows of the list, as in asmplan.listing (command lock let go)."""
        return [{"name": p.stem, "kind": "part", "how": "new", "leaves": True, **asmplan.leaving_row(p, named),
                 "folder": named.parent.relative_to(real.parent).as_posix()} for p, named in loose.items()]

    def users_of(loose: dict[Path, Path]) -> tuple:
        """What leaves, the assemblies that stay and use it, and the check that found them (command lock let go)."""
        late = plan.leaving_once_saved(saved)
        own = {_norm(p) for p in [*asms, *plan.assembly_paths(), *(s.screen for s in late if s.kind == "assembly")]} - left_files()
        leaving = [s.path for s in plan.leaving()] + [s.screen for s in late] + list(loose)
        check = transfer.assembly_check(leaving) if move else transfer.Scan([], True)
        return leaving, [u for u in check[0] if _norm(u) not in own], check

    def files_of(loose: dict[Path, Path]) -> set[str]:
        return plan.files() | {_norm(p) for p in loose} | {_norm(s.screen) for s in plan.sources.values() if s.screen is not None and _norm(s.screen) in saved}

    def the_list(loose: dict[Path, Path], users: list[Path], check) -> dict:
        with unlocked():
            shown, more = asmplan.listing(plan, saved), rows_of(loose)
        shown["moving"] += more
        shown["leaving"] += [row["source"] for row in more]
        out = {"needs": "confirm_assemblies", "moved": False, **shown,
               "unsaved": [d.name for d in _unsaved(plan, leave_alone())], "assemblies": [str(p) for p in users],
               "parts": list(shown["leaving"]), "complete": check[1]}
        if not check[1]:
            out["message"] = transfer.incomplete_message(check)
        rows = {s.key for s in plan.sources.values() if s.origin in ("file", "outside")} | going()  # (listed with their file)
        insertask.tell([u.key for u in asmmove.not_chosen(plan) if u.source in rows],
                       files_of(loose) | (told["files"] if told else set()), {_norm(u) for u in users} | (told["users"] if told else set()))
        insertask.again()
        return out

    def going() -> set[str]:
        """The keys of the sources whose file goes to the recycle bin."""
        return {s.key for s in (*plan.leaving(), *plan.leaving_once_saved(saved))} if move and confirm != "copy" else set()

    def leave_alone() -> dict:
        """The files to go without, and those that are not used, as AssemblyDocument.save takes them."""
        return {**plan.alone, **{key: {name: u.stored for name, u in uses.items()} for key, uses in left.items()}}

    saved = first_saved()
    with unlocked():
        loose = loose_in()
    told = insertask.told() if move else None
    if move and confirm is None:
        told = None  # (a new list, whatever the last one said)
    if move and (confirm is None or (told is not None and not files_of(loose) <= told["files"])):  # (an assembly move always asks first)
        with unlocked():
            _, users, check = users_of(loose)
        return the_list(loose, users, check)
    agreed = [u.key for u in plan.outside if u.key in told["keys"]] if told is not None else []
    while True:
        changed = asmplan.listing(plan)["changed"]
        if changed:
            insertask.again()
            return {"needs": "changed_files", "moved": False, "changed": changed}
        shares.keep_inserted(agreed)
        with unlocked():
            asks = asmmove.files_to_ask(plan, going()) + transfer.files_to_ask(loose, within)
            moves = move and confirm != "copy"
            goes = asmmove.goes(plan, "move" if moves else "copy", to_key, name=entry.name if folder else None, folder=folder, loose=loose,
                                leaving=[*asmplan.listing(plan, saved)["leaving"], *(r["source"] for r in rows_of(loose))] if moves else ())
            into = transfer.project_name(to_key) if asks or goes else None
        insertask.check(asks, without=True, project=into, goes=goes)
        if not asmmove.leave_out(plan, left):
            break
        plan = plan_of()  # (with the copies in the place of those files: they bring no others)
    saved = first_saved()
    with unlocked():
        loose = loose_in()
        leaving, users, check = users_of(loose)
    if told is not None and not (files_of(loose) <= told["files"] and {_norm(u) for u in users} <= told["users"]):
        return the_list(loose, users, check)
    keep, leave = confirm == "copy" if move else True, leave_alone()
    unsaved = _unsaved(plan, leave) if move else []
    try:
        if unsaved:
            files, had, went = files_of(loose), _files_followed(unsaved), {_norm(p) for p in leaving}
            for d in unsaved:  # (confirmed: what is on screen is saved first, so the files that go hold it)
                if sources.edited(d) or getattr(d, "kind", "part") == "assembly":
                    file = d.path
                    insertask.still(file, d)
                    d.save(**({"leave": leave} if leave and getattr(d, "kind", "part") == "assembly" else {}))  # (it saves the changed documents it follows first)
                    insertask.saved(file, d)
                    APP.version += 1
            files |= _files_followed(unsaved) - had  # (those that the save made, for parts that had none)
            plan = plan_of()
            saved = set()
            with unlocked():
                loose = loose_in()
                if {_norm(p) for p in (*(s.path for s in plan.leaving()), *loose)} - went:
                    leaving, users, check = users_of(loose)
            told = told or {"files": files, "users": {_norm(u) for u in users}}
            told = {**told, "files": told["files"] | files}
            if files_of(loose) - told["files"] or {_norm(u) for u in users} - told["users"]:
                return the_list(loose, users, check)  # (something came up meanwhile)
            changed = asmplan.listing(plan)["changed"]
            if changed:  # (saving can make a file changed since an earlier copy: asked about now, not failed later)
                insertask.again()
                return {"needs": "changed_files", "moved": False, "changed": changed}
        out = _run(lambda: transfer.move_in([entry], to_key, on_progress=_progress, keep_local=keep, within=within,
                                            accepted=users, since=since, changed_files=answers, accepted_cut=check.cut,
                                            left=left, expected=plan.files(), loose={_norm(p) for p in loose})).to_dict()
    finally:
        short = _still_short(unsaved)
    if short:
        out["warning"] = " ".join(filter(None, [out.get("warning"), *(
            f"{shareask.shown(n)} still has unsaved changes: its file does not have all the shapes that it shows. Save it to keep them." for n in short)]))
    return out


def _files_followed(docs) -> set[str]:
    """The files of the components of the open assemblies among `docs`, and of the open subassemblies they show (command lock held)."""
    out, todo, seen = set(), [d for d in docs if getattr(d, "kind", "part") == "assembly"], set()
    while todo:
        d = todo.pop()
        if id(d) in seen:
            continue
        seen.add(id(d))
        for s in d._sources():
            if (f := sources.whole(s.file, s.base)) is not None:
                out.add(_norm(shares.real(f, d)))
            sub = s.open_in(d.live_docs)
            if getattr(sub, "kind", "part") == "assembly":
                todo.append(sub)
    return out


def _still_short(docs) -> list[str]:
    """The move that saved `docs` is over: the file names of those that still are open and show more than their files have. They
    count as changed like any other from now on."""
    from openswx.collab import doc as client
    out = []
    for d in docs:
        if getattr(d, "short", None) is None:
            continue
        d.short = None
        if d.dirty and client.client_for(d) is None and any(x is d for x in APP.documents.values()):
            out.append(Path(d.path).name)
    return out


def _unsaved(plan, leave: dict) -> list:
    """The open local documents of a move's plan with unsaved changes (command lock held): the parts and
    assemblies whose file the plan reads and that are changed, and the open assemblies of the plan that follow an
    open document that is changed or was never saved (saving the assembly saves it), with the changed documents
    they follow that have a file of their own, also through changed subassemblies (listed, and saved, before the assembly). leave: the files to go without
    (AssemblyDocument.save), whose documents stay as they are."""
    from openswx.collab import doc as client
    from openswx.files import transfer
    from openswx.files.asmplan import followed
    out: list = []
    met: set[int] = set()

    def add(d) -> None:  # (not one that an agent may not write: it stays as it is)
        if not any(x is d for x in out) and (not getattr(d, "path", None) or _S.in_reach(d.path)):
            out.append(d)

    def look(d) -> None:
        met.add(id(d))
        follows = list(followed(d)) if getattr(d, "kind", "part") == "assembly" else []
        alone = {id(s.open_in(d.live_docs)) for s in d._sources() if id(s) in d.left_alone(leave)} if follows and leave else ()
        follows = [x for x in follows if id(x[1]) not in alone]
        unsaved = [f for _, f in follows if getattr(f, "dirty", False) or not getattr(f, "path", None)]
        for f in unsaved:
            if getattr(f, "path", None) and client.client_for(f) is None:
                if getattr(f, "kind", "part") == "assembly" and id(f) not in met:
                    look(f)
                add(f)
        if getattr(d, "dirty", False) or unsaved:
            add(d)
    for s in plan.sources.values():
        if s.path is not None and s.origin in ("file", "outside"):
            d = transfer._open_doc(s.path)
            if d is not None and client.client_for(d) is None:
                look(d)
    return out


def _some(rows: list[dict]) -> str:
    """How many there are, and the first few names."""
    names = [shareask.shown(n) for n in sorted((str(r.get("name") or "") for r in rows), key=str.casefold)]
    return f"{len(names)}: {', '.join(names[:5])}" + (f" and {len(names) - 5} more" if len(names) > 5 else "") if names else "none"


def _ask_delete(who: tuple, prov, key: str) -> None:
    """Ask the user before an agent deletes a folder or document in the Cloud (insertask.access; who: insertask.sign_in). It is listed each time,
    also when they said yes, right before it is deleted: what came, went or got another name since is asked about again. (What changes between
    this list and the delete itself is not seen: the server takes no list of what it is to delete.)"""
    shown, got = shareask.shown, _run(prov.goes_with, key)
    if got is None:
        return  # (the delete says why not)
    what = got["kind"] if got["kind"] in ("folder", "assembly", "part") else "document"
    folder, place = what == "folder", got["place"]
    inside = [(f"{k}:{r['id']}", str(r.get("name") or ""), r.get(up)) for k, rows, up in (("doc", got["documents"], "folder_id"), ("folder", got["folders"], "parent_id"))
              for r in rows] if folder else []
    online = [str(x.get("name") or "") for d in got["documents"] for x in d.get("online") or [] if isinstance(x, dict)]
    online = sorted({shown(n) for n in online if n}, key=str.casefold)
    facts = [(what.capitalize(), shown(got["name"])), *([("In the folder", " \u203a ".join(map(shown, got["inside"])))] if got["inside"] else []),
             ("Library" if place.get("library") else "Project", shown(got["project"])), ("Organisation", shown(str(place.get("org") or ""))),
             *([("Documents in it", _some(got["documents"])), ("Folders in it", _some(got["folders"]))] if folder else []),
             *([("Open now by", ", ".join(online[:5]) + (f" and {len(online) - 5} more" if len(online) > 5 else ""))] if online else [])]
    insertask.access("files_delete", who, title=f"delete {'an' if what == 'assembly' else 'a'} {what} in the Cloud", name=shown(got["name"]), facts=facts,
                     notes=[*place.get("notes", ()), *insertask.was_touched(prov.host, (key, got["name"], got["up"]), inside), "This deletes it for everyone. openswx cannot bring it back."], same=(key,), always_no=True,
                     now=(got["name"], got["kind"], got["inside"], got["project"], place.get("org"), place.get("library"),
                          *(sorted((str(r["id"]), str(r.get("name"))) for r in got[k]) for k in ("documents", "folders"))))


@command(category="document")
def files_delete(root: str, key: str) -> dict:
    """Delete a folder or file. Local ones go to the recycle bin (refused while the file, or a file in the folder,
    is open in openswx: close it first); a Cloud one is deleted on the server (a folder with everything in it) and
    cannot be got back from here. Returns {deleted: key}.

    For an agent the user is asked first before anything in the Cloud is deleted, each time: {needs: "inserted_files", waiting_for: "user",
    goes: {kind: "access", title, name, server, account, facts: [{label, text}], notes}, message}, and nothing was deleted. They answer in the openswx
    window; tell them, and call this again with the same arguments once they have. Their yes is for that once, and for what was in
    the folder then. When they refuse, the call fails and says so, also after it was renamed or its contents changed. In a batch, a macro or a job it is refused: run it on its own."""
    who, prov = insertask.sign_in() if root == "cloud" else None, _root(root)
    found = _open_under(_target(prov, key))
    if found:
        names = sorted({Path(p).name for _, _, p in found})
        raise DocumentError(f"{names[0]} is open in openswx; close it first" if len(names) == 1 else
                            f"{', '.join(names)} are open in openswx; close them first")
    if root != "cloud":
        _run(prov.delete, key)
        return {"deleted": key}
    if _S.by_agent():
        _ask_delete(who, prov, key)
    with insertask.sending():
        _run(prov.delete, key)
    return {"deleted": key}


@command(category="document")
def files_open(root: str, key: str, include_volume: bool = True, network_shares: dict | None = None) -> dict:
    """Open a document of the file tree: a Local file as open_part does, a Cloud part as collab_open does (live
    collaboration). Returns {opened: path or document id, ...} with what that command returns.
    For local files set include_volume to false to omit uncached volume_mm3 for display (see open_part). A file that
    uses others on a network share the user has not allowed is not opened: see open_part, also for network_shares."""
    prov = _root(root)
    e = _run(prov.stat, key)
    if e.kind == "folder":
        raise DocumentError(f"{e.name} is a folder, not a document: files_list shows what is in it")
    if "open" not in e.can:
        raise DocumentError(f"{e.name} cannot be opened")
    if e.doc_id:  # (not collab_open itself: a command inside a command keeps the lock while it waits for the server)
        from openswx.collab.commands_collab import open_cloud_document
        return {"opened": e.doc_id, **open_cloud_document(e.doc_id)}
    from openswx.commands.document import _ask_about, _open, _recent
    from openswx.files.local import Local
    from openswx.session import confine
    if not isinstance(prov, Local):
        raise DocumentError(f"{e.name} cannot be opened: it is not a document")
    path = prov.root.joinpath(*e.path)
    # Looked at again just before it is read (open_part's own checks do not run here; files_open's ran on its
    # arguments before): still inside the root, and for an agent the workspace, links followed. A link swapped
    # in between this look and the read is not caught.
    real = prov._resolve(e.key)
    if not real.is_file():
        raise FileNotFoundError(str(path))
    confine("files_open", real)
    with shareask.opening(network_shares) as ask:
        waiting = _ask_about(ask, path)
        if waiting is not None:
            return waiting
        APP.drop_throwaway()
        got = _open(path, True, include_volume)
        _recent(path)
        return {"opened": e.key, "path": str(path), **got}


def _reveal_command(path: Path) -> str | list[str]:
    """How this system's file manager shows `path`: Explorer and Finder select it in its folder; on Linux the
    folder (the file's, for a file) opens, since there is no common way to select a file there."""
    if sys.platform == "win32":  # (one string: Explorer reads /select, then the quoted path; quotes cannot be in a name)
        return f'"{windows_program("explorer.exe")}" /select,"{path}"'
    if sys.platform == "darwin":
        return ["open", "-R", str(path)]
    return ["xdg-open", str(path if path.is_dir() else path.parent)]


def _launch(cmd) -> None:
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, env=child_env())


@command(mutates=False, category="document")
def files_reveal(root: str, key: str | None = None) -> dict:
    """Show a Local file or folder in the system's file manager (Show in Explorer on Windows, Show in Finder on
    macOS with the file selected; on Linux its folder opens). root: a Local root id from files_roots; key: the
    entry's key (none: the root folder itself). Only places inside a Local root can be shown; Cloud entries have
    no file on this computer. Returns {revealed: the path shown}."""
    from openswx.files.local import Local
    prov = _root(root)
    if not isinstance(prov, Local):
        raise DocumentError("only Local files and folders are on this computer; copy a cloud part to a Local "
                            "folder (files_copy) to have a file")
    path = prov._locate(key)  # (inside the root, or ValueError)
    if not os.path.lexists(path):
        raise FileNotFoundError(key or str(path))
    try:
        _launch(_reveal_command(path))
    except OSError as exc:
        raise DocumentError(f"the file manager could not be started: {exc}") from exc
    return {"revealed": str(path)}
