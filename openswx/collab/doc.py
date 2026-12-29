"""The client of one cloud part on protocol 2: the sync engine (openswx-collab-core), the local store, the
command hook and the applier. Replaces the document half of the 0.1.x client.

Who does what
-------------
* The **engine** keeps the sync rules: the confirmed document, the queue of changes not yet answered, undo,
  and what each answer means. It never touches openswx's document.
* The **hook** (`Hook`, a session command hook) runs after each outermost mutating command, still under
  `APP.lock`: it hands `doc.to_dict()` to the engine (`local_change`), appends the record to the local store
  (fsync) and queues the frame on the network. Nothing waits for the server: a command never fails because
  of it. Undo and redo on a cloud part go to the engine (`redirect`) and work offline.
* The **network** (`Network`: net.py, one thread for every cloud part) owns the sockets. It calls `hello`, `on_frame`,
  `on_disconnected` and `on_state`, and sends what it is given with `send` (dropping frames while no socket
  is open: the engine resends every pending change after the next welcome).
* The **applier** (one thread for every cloud part) takes `APP.lock`, hands the frames that arrived to the
  engine (`receive`), patches the open part in place with the operations that come back (`patch.apply_ops`)
  and rebuilds from the first feature they touch, then shows what happened (toasts, kept copies).

Locks
-----
The engine contract's same-lock rule (`after` must be `live()` plus this command's edit, read under the
lock that guards `receive` and applying its operations) is kept with `APP.lock`: frames are received only by
the applier holding `APP.lock`, and the hook calls `local_change` holding it too, so a remote change is never
between reading the document and diffing it. The applier also stays away while a hooked command is between
`before` and `after` (`busy`, a count: it may have let go of the lock in `session.unlocked()`, and another hooked
command may run and end meanwhile), and a preview holds `APP.lock` for as long as its clone is in `APP.documents`,
so a remote change never lands on the clone.

Whoever opens or shares a cloud document holds its opening (commands_collab.py: `_OPENING`), so there is never a
second client of a document while the first one is being opened. It is an event, not a lock: it is taken with
`APP.lock` held for a moment, and waited for only with `APP.lock` let go.

`DocClient.mu` guards every engine call (calls must not overlap) and the client's own state; it is taken
inside `APP.lock`, never the other way round, and is never held during a rebuild. The network thread takes
only `mu`, briefly (`hello`, `on_disconnected`, soft frames), never `APP.lock`.

Presence, drafts, peers and lock messages ("soft" frames, which no document depends on) are handled on the
network thread as they come, without waiting for a command; everything else goes through the engine.

Blobs
-----
Long strings (imported bodies) travel as blob references (blobs.py). The engine only ever holds references: the
document is externalized (`DocClient.blobs`) before every `local_change`, which first writes each new blob to the
store's `blobs/` folder (fsync), so no record refers to bytes that are not on disk. The open part only ever holds
strings: operations and `live()` are internalized just before they are applied to it. The network uploads a
change's blobs before sending it and fetches a frame's blobs before handing it over, so every reference the
applier meets is here. A `missing_blob` refusal (the server lost a blob) is not shown as a rollback: the change
is made again at once (once: a second one is an ordinary refusal) and its blobs uploaded again. A blob the server
refuses for good (too large, no access) holds the part (`on_held`): its changes stay on disk, unsent, until
collab_discard_held gives them up with a kept copy (the hold is kept in the store's meta.json, so it outlives a
restart). Kept copies and backups are internalized too. Blob files nothing refers to any more go when the snapshot
is written (`_collect_blobs`).

Part format
-----------
A part of an older format (the welcome says `upgradable`: we are an editor or the owner, and our format is newer)
is moved to ours without asking, once nothing of ours waits for an answer: the engine's document is migrated with
exchange/migrate.py and sent as the upgrade (`Engine.upgrade`); its acceptance makes the part editable, with a
notice ("upgraded"). Refused stale (someone changed it first), the next welcome is asked for at once and offers it
again. When someone else upgrades a part to a format newer than ours, it is view only here from their change on
(newer_format), and changes of ours still waiting (made on the old format) are given up with a kept copy and a Sync
issue (`_give_up_newer`).
"""

from __future__ import annotations

import collections
import contextlib
import copy
import itertools
import json
import logging
import re
import threading
import time
import uuid
from typing import Protocol

from openswx_collab_core import Engine, EngineStopped, StateVersionError, decode_server, encode_client

from openswx import session as S
from openswx.collab import blobs as B
from openswx.collab import copies, ids, issues, patch, protected, syncstate
from openswx.collab.states import store_gate
from openswx.collab.store import DocStore, StoreCorrupt, StoreInUse
from openswx.core import inserted
from openswx.core.document import (FORMAT, DocumentError, PartDocument, consumed_sketches, feature_refs, part_version,
                                   rename_dimension_refs, rename_refs)
from openswx.exchange import migrate

log = logging.getLogger("openswx.collab")

CLIENTS: dict[str, "DocClient"] = {}  # cloud document id -> its client
_NOTICE_IDS = itertools.count(1)  # notice ids, unique for this run across every client (a reopened part's go on)
REVISION = [0]  # goes up whenever anything a screen shows about collaboration changes

ROLLBACK_EVENTS = ("refused", "name_taken", "too_old")
FATAL = ("signed_out", "gone", "server_too_old", "replaced", "error")  # (states the network stops in)
DIRECT = frozenset({"peer.joined", "peer.left", "presence", "draft", "presence.batch", "peer.list", "lock.result",
                    "lock.changed", "pong", "version.created", "reference.update"})  # (frames no document depends on)
DIRECT_MAX = 256 * 1024  # (larger frames are never soft ones: not worth decoding twice)
# The snapshot (engine.save(): the whole document) is rewritten after SNAPSHOT_EVERY records appended or changes
# received since the last one, after a rollback (the engine contract), on close, and once the part has been
# quiet for SNAPSHOT_IDLE seconds (the applier) - never once per accepted change: on a large part it is the
# slow part of handling an answer, and it runs under APP.lock.
SNAPSHOT_EVERY = 50
SNAPSHOT_IDLE = 2.0
MAX_READS = 1000
HELD_REASON_MAX = 200  # characters of the server's reason shown for a held part
UPGRADE_TRIES = 5  # reconnects after upgrades refused stale in a row (someone keeps editing), then view only
# This user's changes and their answers, for re-pinning an assembly's components after Edit Part in context
# (asmdoc.py): the change ids made in this process (`own_changes`, the last OWN_KEPT, per document: a part closed
# and opened again goes on counting), and in the store's meta the last ANSWERS_KEPT accepted ({change id: seq}),
# refused ([change id]) and replaced ({rolled-back id: the id it was made again as, or "" when it was not made
# again}, after name_taken or missing_blob) - read back after a restart, so hostile input (`read_answers`). The meta
# is written once per batch of frames (`_flush_answers`), never once per answer. The answers to the changes a pending
# re-pin waits for (`watch`, told by the assembly as the re-pin is made, and the ids those were made again as) are
# kept past that window until the assembly no longer waits for them, so no burst of later answers can push them out.
OWN_KEPT = 10_000
ANSWERS_KEPT = 500
CLOSE_WAIT = 10.0  # (seconds a second close, or an edit of the store's meta, waits for a close in progress)
WATCH_KEPT = 10_000  # (change ids watched for re-pins: asmdoc.WAITS_KEPT for each of asmdoc.MAX_REPINS)
CHANGE_ID_MAX = 200  # (characters of a change id kept in the answers)
_HEX64 = re.compile(rb"[0-9a-f]{64}")  # (a blob hash, as the engine's saved state holds it: `_collect_blobs`)
_LABEL = re.compile(r"([A-Za-z]+)(\d+)")


class Network(Protocol):
    """What the client needs of the network thread (net.Network). Calls are made with `DocClient.mu` held, so none
    may block: `send` queues the frame (or drops it while the document has no open socket)."""

    def attach(self, client: "DocClient") -> None:
        """Start connecting `client.doc_id` (to `client.server`), calling the client's hello, on_frame,
        on_disconnected and on_state as the connection goes."""

    def detach(self, doc_id: str, client: "DocClient | None" = None) -> None:
        """Stop: close the document's socket and forget it (with `client`, only if the socket is that client's)."""

    def send(self, doc_id: str, frame: bytes) -> None:
        """Send a frame on the document's socket; dropped when no socket is open."""

    def online(self, doc_id: str) -> bool:
        """Is the document's socket open?"""

    def reconnect(self, doc_id: str) -> None:
        """Close the socket and connect again at once (after a desync: the next hello asks for the whole
        document). Calls on_disconnected for the old socket as usual."""


NETWORK: list[Network | None] = [None]  # the app's network (net.Network), made by network() when first needed
_NET_MU = threading.Lock()


def set_network(net: Network | None) -> None:
    NETWORK[0] = net


def network() -> Network:
    """The app's network: one thread holding every cloud part's socket (net.py), started the first time."""
    with _NET_MU:
        if NETWORK[0] is None:
            from openswx.collab.net import Network as _Net
            n = _Net()
            n.start()
            NETWORK[0] = n
        return NETWORK[0]


def shutdown() -> None:
    """The app is ending: stop syncing every cloud part (their stores keep what waits) and stop the network."""
    for c in list(CLIENTS.values()):
        try:
            c.close()
        except Exception:  # noqa: BLE001 - exiting must go on
            log.exception("closing %s failed", c.doc_id)
    net = NETWORK[0]
    stop = getattr(net, "stop", None)
    if stop is not None:
        try:
            stop(2.0)
        except Exception:  # noqa: BLE001
            log.exception("stopping the network failed")


def changed() -> None:
    REVISION[0] += 1


def plain(d: dict) -> dict:
    """The document as it travels: JSON values only (tuples become lists)."""
    return json.loads(json.dumps(d, default=str))


def client_for(doc) -> "DocClient | None":
    c = getattr(doc, "_collab", None)
    return c if isinstance(c, DocClient) and not c.closed else None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _user_id() -> str:
    who = ids._signed_in()
    if who is None:
        raise DocumentError("not signed in to a collaboration server: run collab_sign_in first")
    return who[0]


def _key(path) -> str:
    return "/".join(str(p) for p in path) if isinstance(path, (list, tuple)) else str(path)


def _n(count: int) -> str:
    return f"{count} change{'' if count == 1 else 's'}"


def _next_free(name: str, taken: set[str]) -> str:
    m = re.fullmatch(r"(.*?)(\d+)", name)
    base, n = (m.group(1), int(m.group(2)) + 1) if m else (name, 2)
    while f"{base}{n}" in taken:
        n += 1
    return f"{base}{n}"


def _sketch_item_ids(doc: dict, fid) -> set:
    """The ids of the points, entities, relations and dimensions of sketch feature `fid` in `doc`."""
    for f in doc.get("features") or []:
        if isinstance(f, dict) and f.get("id") == fid:
            sk = (f.get("params") or {}).get("sketch") or {}
            out = set(sk.get("points") or {}) | set(sk.get("entities") or {})
            out |= {x.get("id") for x in (sk.get("relations") or []) + (sk.get("dimensions") or [])
                    if isinstance(x, dict)}
            return out
    return set()


def _feature_strings(features) -> dict[str, str]:
    return {f.get("id"): json.dumps(f, sort_keys=True, default=str) for f in features if isinstance(f, dict)}


def _change_id(v) -> bool:
    return isinstance(v, str) and 0 < len(v) <= CHANGE_ID_MAX


def _seq_ok(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _rolled_ids(ev: dict) -> list[str]:
    """The ids of the changes an event took back: its own change id, then those rolled back with it."""
    out = [ev.get("change_id")] + [r.get("change_id") for r in ev.get("rolled_back") or [] if isinstance(r, dict)]
    return list(dict.fromkeys(x for x in out if _change_id(x)))


class _Own:
    """The ids of this user's local changes to one document in this process (oldest first), and how many were dropped
    from the front (so a count taken before stays valid)."""

    def __init__(self):
        self.ids: list[str] = []
        self.base = 0


OWN: dict[tuple[str, str], _Own] = {}  # (host, document id) -> its _Own, kept across clients of this process
_OWN_MU = threading.Lock()


def own_since(host: str, doc_id: str, n) -> list[str]:
    """The ids of this user's local changes to document `doc_id` on `host` made in this process after the first `n` (a
    client's own_count then), whether a client of it is open or not."""
    if isinstance(n, bool) or not isinstance(n, int):
        return []
    with _OWN_MU:
        rec = OWN.get((host, doc_id))
        return list(rec.ids[max(0, n - rec.base):]) if rec is not None else []


def read_watch(meta) -> list[str]:
    """The change ids a store's meta says pending re-pins wait for (`watch`): change ids only, the last WATCH_KEPT."""
    v = meta.get("watch") if isinstance(meta, dict) else None
    return list(dict.fromkeys(x for x in v[-WATCH_KEPT:] if _change_id(x))) if isinstance(v, list) else []


def _keep_answers(keys: list, watch) -> set:
    """Of `keys` (oldest first), those kept: the newest ANSWERS_KEPT not in `watch`, and every one in it."""
    out, n = set(), 0
    for k in reversed(keys):
        if k in watch:
            out.add(k)
        elif n < ANSWERS_KEPT:
            out.add(k)
            n += 1
    return out


def read_answers(meta) -> tuple[dict[str, int], list[str], dict[str, str]]:
    """(accepted {change id: seq}, refused [change id], replaced {old id: new id}) from a store's meta: whatever is
    not of that shape is left out; of each, the last ANSWERS_KEPT are read, and those of the changes in `watch`."""
    m = meta if isinstance(meta, dict) else {}
    watch = set(read_watch(m))
    acc, ref, rep = m.get("accepted"), m.get("refused"), m.get("replaced")
    most = ANSWERS_KEPT + WATCH_KEPT
    accepted = {k: v for k, v in list(acc.items())[-most:] if _change_id(k) and _seq_ok(v)} \
        if isinstance(acc, dict) else {}
    refused = list(dict.fromkeys(x for x in ref[-most:] if _change_id(x))) if isinstance(ref, list) else []
    replaced = {k: v for k, v in list(rep.items())[-most:] if _change_id(k) and (v == "" or _change_id(v))} \
        if isinstance(rep, dict) else {}
    keep = _keep_answers(list(accepted), watch)
    accepted = {k: v for k, v in accepted.items() if k in keep}
    keep = _keep_answers(refused, watch)
    refused = [x for x in refused if x in keep]
    keep = _keep_answers(list(replaced), watch)
    replaced = {k: v for k, v in replaced.items() if k in keep}
    return accepted, refused, replaced



def client_class(kind: str) -> type["DocClient"]:
    """The client for a cloud document of `kind` ("part" or "assembly")."""
    if kind == "assembly":
        from openswx.collab.asmdoc import AsmClient
        return AsmClient
    if kind == "part":
        return DocClient
    raise DocumentError(f"openswx cannot open a cloud document of kind {kind!r}")


class DocClient:
    """One open cloud part: its engine, store and connection. Make one with `DocClient.open`.

    The part's own behaviour is in methods a client of another kind (asmdoc.AsmClient) overrides: `_format_now`,
    `_new_doc`, `_ready`, `_content`, `_show`, `_patch`, `_prime`, `_written`, `_written_vs`, `_reads`, `_renamed`,
    `_fix_labels`, `_item_word`, `_what`, `feature_target`, `lock_target`, `_report`, `backup_snapshot`, `view_only`,
    `_partly` and `apply_again`; `NOUN` names it in messages."""

    KIND = "part"
    NOUN = "part"  # (what the messages shown for it call it)
    FORMAT = FORMAT  # (the document format: what `_format_now` reads, and what upgrades move to)

    def __init__(self, server: str, doc_id: str, meta: dict, network: Network | None = None):
        self.server = server.rstrip("/")
        self.host = ids.host_of(self.server)
        self.doc_id = doc_id
        self.meta = dict(meta or {})
        self.network = network if network is not None else NETWORK[0]
        self.mu = threading.RLock()  # (every engine call; the client's state)
        self.cond = threading.Condition(self.mu)  # (answers to requests: locks)
        self._in_cond = threading.Condition()  # (frames waiting, while the part opens)
        self.engine: Engine | None = None
        self.loaded = False  # (the engine has the document: until then it is an empty stand-in for the welcome)
        self._stop_check = None  # (called while the document opens: raises to stop it, a cancelled job's does)
        self.store: DocStore | None = None
        self.store_note: str | None = None  # (why there is no offline queue, or what happened to it)
        self.blobs: B.Blobs | None = None  # (the part's blobs: in the store's folder, else a temporary one)
        self.transfer: tuple[str, str | None] | None = None  # ("uploading" / "downloading", why it waits)
        self.held_reason: str | None = None  # (the server refused a blob for good: changes are held, not sent)
        self._reblobbed: set[str] = set()  # (changes made again after missing_blob: never made again twice)
        self.doc: PartDocument | None = None
        self.inbox: collections.deque = collections.deque()  # (connection generation, frame)
        self.gen = 0  # goes up when a connection drops: frames of an older one are dropped
        # hooked commands between before and after (a count: one that let go of the lock in `session.unlocked()`
        # may have another run meanwhile, and that one's end must not let the applier in before the first's)
        self.busy = 0
        self.closed = False
        self._close_mu = threading.Lock()  # (close runs its body once, whichever thread comes first)
        self._close_done = threading.Event()  # (set when that body has run: the store is let go; `wait_closed`)
        self._closer: threading.Thread | None = None  # (the thread running it: it never waits for itself)
        self.shown = False  # the part has been seen in APP.documents (only then does leaving it close us)
        self.state, self.error = "connecting", None
        self.welcomed = False  # on this connection
        self._live_conn = False
        self.needs_reconnect = False  # a desync: the network must connect again (the next hello asks for all)
        self.read_only, self.read_only_reason = False, None
        self.role = self.meta.get("role")  # (the listing's until a welcome says: a viewer is view only offline too)
        self.format_version = None  # the document's format version, from the welcome (newer than ours: view only)
        self.upgrade_id: str | None = None  # (our upgrade of the part's format, waiting for its answer)
        self._upgrade_due = False  # (the last welcome offered an upgrade: made once the frames are handled)
        self._upgrade_tries = 0  # (upgrades refused stale since the last one accepted)
        self._upgrade_gave_up = False  # (refused for good, and said so: not offered again until the part is reopened)
        self._newer_drop = False  # (the part is now of a newer format: our waiting changes are given up, kept)
        # (live() and how many changes waited, as the frame that brought a newer format found them: the user's work
        # on the old format, kept as the copy instead of those changes rebased onto the migrated document)
        self._old_live: tuple[dict, int] | None = None
        self.project_id = self.meta.get("project_id")
        self.you: dict = {}
        self.peers: dict[str, dict] = {}
        self.locks: dict[str, dict] = {}
        self.broken: dict = {}
        self.conflicts: list[dict] = []
        self.notices: list[dict] = []
        self.recent: list[dict] = []
        self.versions: list[dict] = []
        self.requests: dict[str, dict | None] = {}
        self.report_due = False
        self.last_report = -1
        self.records_since = 0  # records appended and changes received since the last snapshot
        self._unsaved_at: float | None = None  # (monotonic time of the last engine change no snapshot holds yet)
        self._feature_json: dict[str, str] | None = None  # (each feature as JSON when the last command began)
        self._kept = False
        self.want: str | None = None  # (<user id>.<installation id>: the id this part moves to once its queue is empty)
        self.mint: ids.Installation | None = None  # (a kept client id still in use: new ids for this part come from it)
        self.foreign = False  # (the store's queue was made by another account: held, never sent)
        self._my_sketches: set = set()  # (sketches our pending changes wrote: checked for duplicate labels)
        self._reload_due = False
        self.diverged = False  # (the open part could not be shown as the engine has it: reloaded before any diff)
        self.backed_up_seq: int | None = None  # (backup.py)
        with _OWN_MU:  # (this user's changes to this document in this process: kept when it is opened again)
            self._own_rec = OWN.setdefault((self.host, doc_id), _Own())
        self.answers: tuple[dict, list, dict] = ({}, [], {})  # (read_answers: from the store's meta, then received)
        self._wmu = threading.RLock()  # (the store's meta writes, in the order their snapshots were taken, and close:
        #                                 taken after `mu` is let go and never with it held; nothing under it takes
        #                                 the command lock)
        self._wticket = self._wdone = 0  # (the snapshots taken, the last one written: an older one is never written)
        self._flush_due = False  # (a pump left answers to write: `pump` writes them once the command lock is let go)
        self._answers_dirty = False  # (answers not written to the store's meta yet: `_flush_answers`)
        self._answers_new: tuple[dict, list, dict] = ({}, [], {})  # (answers the open assemblies were not given yet)
        self.watch: dict[str, None] = {}  # (change ids pending re-pins wait for: their answers kept past the window)

    # ------------------------------------------------------------------------------------------- opening

    @classmethod
    def open(cls, server: str, doc_id: str, meta: dict, network: Network | None = None, timeout: float = 30.0,
             doc=None, content: dict | None = None, seq: int = 0, blobs: dict[str, bytes] | None = None,
             stop_check=None):
        """Open a cloud document and return the document that shows it (the caller puts it in APP.documents): a
        PartDocument, or for `meta["kind"]` "assembly" an AssemblyDocument (`client_class`).

        From its store when there is one (offline too: changes queue up); otherwise after the server's welcome
        (waiting at most `timeout` seconds, with the command lock let go). `content` and `doc`: a part just
        shared (collab_enable): the engine starts from `content` at `seq` (externalized, as it was sent), and
        `doc`, which shows it, stays; `blobs` (sha -> bytes) are the blobs `content` refers to. `stop_check()` is
        called while the server is waited for: what it raises ends the open, leaving nothing behind.

        One open of a document at a time: the caller holds its opening (commands_collab._claim), so a client found
        here is one whose tab was closed."""
        if cls is DocClient:
            cls = client_class((meta or {}).get("kind") or "part")
        old = CLIENTS.get(doc_id)
        if old is not None:  # (its store is let go before this one opens it; a share never lets go of the lock here)
            with S.unlocked() if content is None else contextlib.nullcontext():
                old.close()
        c = cls(server, doc_id, meta, network)
        c._stop_check = stop_check
        try:
            c._start(timeout, doc, content, seq, blobs or {})
        except BaseException:
            c._abort()
            raise
        c._stop_check = None
        return c.doc

    def _start(self, timeout: float, doc, content: dict | None, seq: int, blobs: dict[str, bytes]) -> None:
        inst = ids.installation(self.server)
        want = self.want = f"{_user_id()}.{inst.client_id}"
        self._open_store()
        self.blobs = B.Blobs(self.store.blob_folder if self.store is not None else None)
        if self.store is not None:  # (a hold outlives a restart: nothing is sent until the changes are given up)
            kept = self.store.read_meta() or {}
            held = kept.get("held_reason")
            self.held_reason = held if isinstance(held, str) and held else None
            self.answers = read_answers(kept)
            self.watch = dict.fromkeys(read_watch(kept))
        if content is not None:
            if doc is None:
                raise ValueError("content without the document that shows it")
            for sha, data in blobs.items():  # (on disk before the snapshot that refers to them)
                self.blobs.put(sha, data)
            content = self.blobs.externalize(content)  # (long strings, if the caller left any)
            self.engine = Engine(want, content, seq)
            self.loaded = True
            self._snapshot()  # (the initial snapshot: the store can take records from now on)
            self.doc = doc
        elif self.store is not None:
            self.engine = self._load_store(want)
            if self.held_reason is not None and (self.engine is None or not self.engine.has_pending):
                self.held_reason = None  # (given up just before a crash: the meta was not cleared yet)
                with self.mu:
                    self._write_hold()
        waiting = self.engine is None
        if waiting:
            if self.network is None:
                raise DocumentError(f"could not open the cloud {self.NOUN}: no connection to the collaboration server")
            self.engine = Engine(want, {}, 0)
        self._write_meta()
        CLIENTS[self.doc_id] = self
        S.add_command_hook(HOOK)
        if self.network is not None and not self.foreign:
            self.network.attach(self)
        if waiting:
            self._wait_welcome(timeout)
            self._snapshot()
        self._ready()
        if self.doc is None:
            self.doc = self._new_doc()
            self._fill(self.doc)
        self.doc._collab = self
        if isinstance(self.doc, PartDocument):
            self.doc.follows_files = False  # (share_part stores the shapes of a part that was open already)
        self.doc.dirty = False
        self.shown = self._shown_here()  # (covers collab_enable: the part was already open)
        APPLIER.start()
        changed()

    # ------------------------------------------------------------------------- what a kind of document overrides

    def _format_now(self) -> int:
        """The format version of this kind that this openswx reads and writes (sent in `hello`)."""
        return part_version()

    def _new_doc(self):
        """An empty document of this kind, which `_fill` then shows."""
        return PartDocument(self.meta.get("name") or "Part")

    def _ready(self) -> None:
        """The engine has the document (from the store or the welcome), before it is shown: what must be fetched
        first. A part needs nothing."""

    def _content(self) -> dict:
        """The open document as it travels: JSON values, long strings as blob references (each new blob on disk
        first: OSError)."""
        return plain(self.blobs.externalize(self.doc.to_dict(as_shared=True), full=True))

    def _show(self, target: dict) -> None:
        """Load `target` (the engine's live document, blobs in, this user's own view carried) into the open part,
        whole."""
        doc = self.doc
        if isinstance(target.get("rollback"), int):
            target["rollback"] = min(target["rollback"], len(target.get("features") or []))
        cfgs = target.get("configurations")
        if "active_config" in target and isinstance(cfgs, dict) and target["active_config"] not in cfgs:
            target.pop("active_config")
        doc.newer_format = migrate.newer(target, self.FORMAT)  # (a newer format: shown as it is, view only)
        doc.follows_files = False  # (before it is built: nothing a cloud part names is opened here)
        inserted.note_paths(doc)
        doc.load_dict(target)
        inserted.note_paths(doc)

    def _open_store(self) -> None:
        try:
            with store_gate(self.host, self.doc_id):  # (waits out a short read of this store by `states.from_store`)
                self.store = DocStore(self.host, self.doc_id)
        except StoreInUse:
            self.store = None
            self.store_note = (f"this {self.NOUN} is open in another openswx window: here it is online only (no "
                               "offline queue for this window)")
            log.info("store of %s in use elsewhere: online only", self.doc_id)

    def _load_store(self, want: str) -> Engine | None:
        try:
            loaded = self.store.load()
        except StoreCorrupt as exc:
            loaded = (exc.snapshot, exc.records)
            self._damaged(exc)
        if loaded is None:
            return None
        try:
            eng = Engine.load(*loaded)
        except StateVersionError as exc:  # (kept as it is: a newer openswx wrote it)
            raise DocumentError(f"this cloud {self.NOUN} was saved on this computer by a newer openswx; update openswx "
                                "to open it") from exc
        except RuntimeError as exc:  # (unreadable: never deleted; this window works without it)
            log.warning("store of %s unreadable: %s", self.doc_id, exc)
            self.store.close()
            self.store = None
            self.store_note = (f"the saved state of this {self.NOUN} could not be read (it was left as it is); here it "
                               "is online only")
            return None
        self.loaded = True
        if eng.client_id != want and not eng.has_pending:  # (nothing queued under the old id: use ours)
            eng = Engine(want, eng.confirmed(), eng.seq)
            self.engine = eng
            self._snapshot()
        elif eng.client_id != want:
            self._kept_id(eng)
        return eng

    def _damaged(self, exc: StoreCorrupt) -> None:
        self.store_note = (f"the saved changes of this {self.NOUN} were damaged: what could be read was kept, and the "
                           f"whole file was copied to {exc.copy}")
        log.warning("store of %s damaged; kept %s", self.doc_id, exc.copy)
        self._notice("damaged", f"The changes of this {self.NOUN} saved on this computer were damaged: what could be "
                                f"read was kept, and the whole file was copied to {exc.copy}",
                     None)  # (not a part: no Open)

    def _kept_id(self, eng: Engine) -> None:
        """The stored queue carries another client id. The same account's: it is used (new ids of this part come
        from it) until the queue is empty. Another account's: the changes are held, never sent; the part is read
        only here until they are given up (collab_discard_held, which keeps a copy)."""
        user, _, cid = eng.client_id.partition(".")
        if user != self.want.partition(".")[0]:
            self.foreign = True
            self.read_only = True
            self.store_note = (f"{eng.pending_count} changes saved on this computer by another account are held "
                               f"(never sent): give them up with collab_discard_held (a copy is kept) to edit this "
                               f"part")
            log.warning("store of %s holds another account's queue", self.doc_id)
            return
        try:
            self.mint = ids.kept(self.server, cid)
        except (ids.CounterLost, ValueError, OSError) as exc:
            log.warning("cannot mint from the kept id of %s: %s", self.doc_id, exc)

    def _write_meta(self) -> None:
        if self.store is None:
            return
        fields = {k: self.meta[k] for k in ("name", "project_id", "project_name", "role") if self.meta.get(k)}
        try:
            self.store.write_meta(client_id=self.engine.client_id, **fields)
        except OSError:
            log.exception("could not write the store meta of %s", self.doc_id)

    def _wait_welcome(self, timeout: float) -> None:
        """Hand frames to the engine here (the part is not shown yet) until the welcome, with APP.lock let go."""
        end = time.monotonic() + timeout
        with S.unlocked():
            while not self.welcomed:
                if self.closed:  # (stopped meanwhile: signed out, or the part closed)
                    raise DocumentError(f"could not open the cloud {self.NOUN}: it was stopped (signed out?)")
                if self._stop_check is not None:
                    self._stop_check()
                if self.state in FATAL:
                    raise DocumentError(f"could not open the cloud {self.NOUN}: {self.error or self.state}")
                left = end - time.monotonic()
                if left <= 0:
                    raise DocumentError(f"could not open the cloud {self.NOUN}: the server did not answer")
                try:
                    gen, frame = self.inbox.popleft()
                except IndexError:
                    with self._in_cond:
                        self._in_cond.wait(min(left, 0.1))
                    continue
                with self.mu:
                    out = self._receive_locked(frame) if gen == self.gen else None
                if out is not None:
                    self._after_receive(out)
            self._flush_answers()

    def _fill(self, doc=None) -> None:
        """Show the engine's live document in the open document (whole: `_show`), keeping this user's own keys:
        live() -> blobs in -> this user's view carried -> `_show`."""
        doc = self.doc if doc is None else doc
        with self.mu:
            live = self.engine.live()
        target = dict(self.blobs.internalize(live))  # (MissingBlob: nothing changed)
        # this user's own view is kept; next_id and counters are the server's, so they stay as `target` has them
        # (never the open document's, which can be stale); the journal is dropped (what built the part is no longer
        # known once others change it); the name is this user's own (name_taken renames it)
        target = protected.carry(protected.strip(target, protected.OWN + (("journal",),)), protected.view(doc),
                                 protected.OWN)
        target["name"] = doc.name
        self._show(target)
        doc.dirty = False
        self._feature_json = None

    def _abort(self) -> None:
        with self._close_mu:
            self.closed, closing = True, self._closer is not None
        if closing:  # (a sign-out is closing it: that close ends first, never beside this)
            self.wait_closed()
        try:
            self._abort_body()
        finally:
            self._close_done.set()  # (a later close has nothing to wait for)

    def _abort_body(self) -> None:
        if self.network is not None:
            try:
                self.network.detach(self.doc_id, self)
            except Exception:  # noqa: BLE001
                log.exception("detach failed")
        if self.store is not None:
            self.store.close()
            self.store = None
        if self.blobs is not None:
            self.blobs.close()
        if CLIENTS.get(self.doc_id) is self:
            del CLIENTS[self.doc_id]
        if not CLIENTS:
            S.remove_command_hook(HOOK)

    # --------------------------------------------------------------------------------- what the network calls

    def hello(self, token: str, app: str = "openswx") -> bytes:
        """The hello frame for a new connection (call on_disconnected for the old one first)."""
        if self._live_conn:
            self.on_disconnected()
        with self.mu:
            self.needs_reconnect = False
            self._live_conn = True
            if self.want and self.engine.client_id != self.want and not self.engine.has_pending and not self.foreign:
                self._switch_id()
            return self.engine.hello(token, self._format_now(), app)

    def _switch_id(self) -> None:
        """The queue made with a kept client id is empty: go on with this installation's id (call with mu held;
        the undo history goes, the document and seq stay)."""
        self.engine = Engine(self.want, self.engine.confirmed(), self.engine.seq)
        self.mint = None
        self._snapshot()
        self._write_meta()

    def on_frame(self, frame: bytes) -> None:
        """A frame from the server (network thread): soft frames are handled now, the rest queued for the
        applier."""
        if self.closed:
            return
        if self.welcomed and len(frame) <= DIRECT_MAX:
            try:
                m = decode_server(frame)
            except ValueError:
                m = None
            if m is not None and m.get("t") in DIRECT:
                with self.cond:
                    if self.welcomed:
                        self._other(m)
                        return
        self.inbox.append((self.gen, frame))
        with self._in_cond:
            self._in_cond.notify_all()
        APPLIER.poke()

    def on_disconnected(self) -> None:
        """The socket dropped (network thread). Frames of that connection not yet handled are dropped (the
        next hello catches up from the seq reached)."""
        with self.cond:
            self.gen += 1
            self.inbox.clear()
            self.welcomed = self._live_conn = False
            if self.state == "online":
                self.state = "offline"
            self.peers.clear()
            try:
                self.engine.disconnected()
            except EngineStopped:
                log.error("the sync engine of %s stopped", self.doc_id)
            self.cond.notify_all()
        changed()

    def on_state(self, state: str, message: str | None = None) -> None:
        """What the network says of the connection: connecting, offline, or one it stops in (FATAL): signed_out,
        gone (the document was deleted or is no longer yours: its store is removed), server_too_old, replaced,
        error. A connection report (connecting, offline) never replaces a state the client stopped in."""
        with self.cond:
            if state not in FATAL and (self.state in FATAL or self.state == "closed"):
                return
            self.state, self.error = state, message
            self.cond.notify_all()
        with self._in_cond:
            self._in_cond.notify_all()
        if state == "gone" and self.doc is not None:
            self._gone()
        changed()

    def on_transfer(self, kind: str | None, message: str | None = None) -> None:
        """What holds a frame on the network (network thread): "uploading" or "downloading" a blob that did not
        go (`message` says why; tried again with back-off), or None once it went."""
        with self.mu:
            self.transfer = (kind, message) if kind else None
        changed()

    def on_held(self, reason: str) -> None:
        """The server refused one of this part's blobs for good (network thread): nothing more of ours is sent until
        the changes are given up (collab_discard_held, which keeps a copy)."""
        reason = str(reason)
        if len(reason) > HELD_REASON_MAX:  # (the server's words, shown as they are: kept short)
            reason = reason[:HELD_REASON_MAX - 3] + "..."
        with self.mu:  # (on disk first; then the notice and the hold are seen together)
            first = self.held_reason is None
            self._write_hold(reason)
            if first:
                self._notice("held", f"The collaboration server refused an imported body of this {self.NOUN} "
                                     f"({reason}): your changes are kept on this computer and not sent; give them up "
                                     f"with collab_discard_held (a copy is kept)", None)
            self.held_reason = reason
        changed()

    def _write_hold(self, reason: str | None = None) -> None:
        """Keep the hold's reason (None: no hold) in the store's meta.json (call with mu held), so it outlives a
        restart."""
        if self.store is None:
            return
        try:
            self.store.write_meta(held_reason=reason)
        except OSError:
            log.exception("could not write the hold of %s", self.doc_id)

    def _gone(self) -> None:
        with self.mu:
            pending = self.engine.has_pending
            live = self.engine.live() if pending else None
            store, self.store = self.store, None
        if live is not None:
            live = self.blobs.internalize(live, strict=False)  # (before the store and its blobs go)
        path = None
        if live is not None:
            try:
                path = copies.keep(live, self.part_name())
            except OSError:
                log.exception("could not keep a copy of %s", self.doc_id)
        if store is not None:
            try:
                store.remove()
            except OSError:
                log.exception("could not remove the store of %s", self.doc_id)
            store.close()
        try:
            issues.forget(self.host, self.doc_id)  # (no longer yours: its issues go; copy files stay)
        except OSError:
            log.exception("could not remove the Sync issues of %s", self.doc_id)
        text = (f"This cloud {self.NOUN} was deleted or you no longer have access to it; it stays open as a local copy"
                + (f". Your unsent edits were kept: {path}" if path else ""))
        issue = self._issue(issues.KEPT_COPY, text, copy=path) if path else None
        self._notice("gone", text, path, issue)
        self.close()
        if self.doc is not None:
            self.doc.dirty = True  # (a local copy now, saved nowhere: closing it asks)

    # ------------------------------------------------------------------------------------------- the applier

    def pump(self, wait: float | None = None) -> bool:
        """Apply what arrived, now (the applier calls it; tests too). True when work is left for later (the
        command lock was busy, or a hooked command is running)."""
        if self.closed or self.doc is None:
            return False
        if not S.APP.lock.acquire(timeout=30 if wait is None else wait):
            return True
        gone = False
        try:
            if self.closed:
                return False
            if self.busy or getattr(S._TL, "preview", False):
                return True
            here = any(d is self.doc for d in list(S.APP.documents.values()))
            if not here:
                gone = self.shown
                return False
            self.shown = True
            self._pump_locked()
            return False
        finally:
            S.APP.lock.release()
            if self._flush_due:  # (the fsync of the answers is not the lock's to wait for)
                self._flush_due = False
                self._flush_answers()
            if gone:
                self.close()

    def _pump_locked(self) -> None:
        applied = rebuild = False
        while self.inbox:
            gen, frame = self.inbox.popleft()
            with self.mu:
                out = self._receive_locked(frame) if gen == self.gen else None
            if out is None:
                continue
            try:
                a, r = self._after_receive(out)
            except Exception:  # noqa: BLE001 - the engine moved on: never leave the open part behind it
                log.exception("applying a frame to %s failed; reloading it", self.doc_id)
                self._reload()
                a, r = True, None
            applied, rebuild = applied or a, (rebuild or r) if r is not None else False
        if self._reload_due:  # (the engine was loaded again from the store)
            self._reload_due = False
            self._reload()
            applied, rebuild = True, False
        if rebuild:
            try:
                self.doc.rebuild()
            except Exception:  # noqa: BLE001 - never leave a half-built part: the whole document again
                log.exception("rebuild of %s after a remote change failed; reloading it", self.doc_id)
                self._reload()
        if applied:
            self._feature_json = None
            self.doc.dirty = False
            S.APP.bump("collab_sync", {"document": self.doc.name, "seq": self.engine.seq}, True, "", "collab")
            changed()
        if self.records_since >= SNAPSHOT_EVERY:  # (keep the queue short, the snapshot not far behind)
            with self.mu:
                self._snapshot()
        self._flush_due = True  # (`pump` writes the answers after it lets go of the lock)
        self._report()

    def _receive_locked(self, frame: bytes) -> dict | None:
        """engine.receive (call with mu held): the snapshot after a rollback, state from the welcome and other
        messages, and the frames to send. Returns the outcome for _after_receive."""
        pre = None
        # (the engine handles each frame on its own, nothing is buffered for later, and a frame that moves the format
        # sets the key "version", which MessagePack holds as plain text: a frame without those bytes cannot)
        if self._old_live is None and not self._newer() and b"version" in frame:
            try:  # (it may bring a newer format: our waiting work as it is now, before it is rebased onto that)
                if self.engine.has_pending:
                    pre = (self.engine.live(), self.engine.pending_count)
            except EngineStopped:
                pre = None
        try:
            out = self.engine.receive(frame)
        except ValueError as exc:
            log.warning("a frame for %s was not a server message: %s", self.doc_id, exc)
            return None
        except EngineStopped:
            self._stopped()
            return None
        events = out["events"]
        if any(ev["kind"] in ROLLBACK_EVENTS for ev in events):
            for ev in events:  # (their blobs stay for the kept copy and the Sync issue made from `before`)
                if ev["kind"] in ROLLBACK_EVENTS and self.blobs is not None:
                    self.blobs.touch(B.refs(ev.get("before")))
            if not self._snapshot():  # (the engine contract: on disk before the user is told, or a copy kept)
                self._notice("disk", f"This {self.NOUN}'s changes could not be saved on this computer after a change "
                                     "was undone: if openswx closes now, the undone change may be sent again", None)
        welcomed = False
        for ev in events:
            kind = ev["kind"]
            if kind == "welcome":
                self.loaded = True
                self.welcomed, self.read_only = True, bool(ev["read_only"])
                self.state, self.error = "online", None
                self.report_due = True
                self._unsaved(0)
                self._upgrade_due, welcomed = bool(ev.get("upgradable")), True
            elif kind == "accepted":
                self.report_due = True
                self._unsaved(1)
                if _change_id(ev.get("change_id")) and _seq_ok(ev.get("seq")):
                    self._answered(accepted={ev["change_id"]: ev["seq"]})
                if self.upgrade_id is not None and ev.get("change_id") == self.upgrade_id:
                    self._upgraded()
            elif kind == "refused" and self.upgrade_id is not None and ev.get("change_id") == self.upgrade_id:
                ev["upgrade"] = True  # (not the user's change: _after_receive shows the part again, no issue)
                self.upgrade_id = None
            elif kind == "remote":
                self.report_due = True
                self._unsaved(1)
            elif kind == "desync":
                self.needs_reconnect = True
                log.warning("resynchronising %s: %s", self.doc_id, ev.get("reason"))
        if out["other"]:
            self._other(out["other"])
        for f in out["send"]:
            self._send(f, change=True)
        self._format_from(out["apply"])
        if pre is not None and self._newer() and self._old_live is None:
            self._old_live = pre
            if self.blobs is not None:
                self.blobs.touch(B.refs(pre[0]))  # (its blobs stay for the copy)
        if self._newer() and not self.foreign and self._old_live is not None and (
                welcomed or any(ev["kind"] == "refused" and ev.get("code") == "read_only" for ev in events)):
            self._newer_drop = True  # (made on the old format: never sent; given up with a kept copy)
        elif welcomed and self._newer() and self.engine.has_pending and not self.foreign:
            self._newer_drop = True
        if self._upgrade_due:
            self._upgrade_due = False
            self._upgrade()
        return out

    # ------------------------------------------------------------------------------------- the part's format

    def _newer(self) -> bool:
        fv = self.format_version
        return isinstance(fv, int) and not isinstance(fv, bool) and fv > self._format_now()

    def _format_from(self, ops: list[dict]) -> None:
        """Someone else upgraded the part (their change sets its top-level version): newer than ours, it is view
        only here from now on, before the server closes our connection to say so (call with mu held)."""
        for op in ops:
            if op.get("op") == "set" and op.get("path") == ["version"]:
                v = op.get("value")
                if isinstance(v, int) and not isinstance(v, bool):
                    self.format_version = v
                    if v > self._format_now():
                        self._reload_due = True  # (shown as it is, view only: _fill)

    def _upgrade(self) -> None:
        """The welcome offered to move the part to our newer format (we are an editor or the owner): migrate the
        engine's document (exchange/migrate.py) and send it as the upgrade, once nothing of ours waits for an answer
        (call with mu held; CPU only: the frame is queued, never waited for). Not while the part is held."""
        cur = self._format_now()
        fv = self.format_version
        if (self.foreign or self.held_reason is not None or self.role not in ("editor", "owner")
                or not isinstance(fv, int) or isinstance(fv, bool) or fv >= cur
                or self._upgrade_gave_up):
            return
        try:
            if not self.engine.can_upgrade:
                return
            live = self.engine.live()
            new = migrate.migrate(self.blobs.internalize(live, strict=False), self.FORMAT)
            new = plain(self.blobs.externalize(new))
            new = protected.carry(protected.strip(new), live)  # (each user's own keys: the engine never writes them)
            change_id = uuid.uuid4().hex
            self._snapshot()  # (a part opened from the server has none yet: its record needs one before it)
            made = self.engine.upgrade(new, cur, change_id, f"update to {self.NOUN} format {cur}")
        except EngineStopped:
            self._stopped()
            return
        except (ValueError, OSError, RecursionError, KeyError, TypeError) as exc:  # (FormatError is a ValueError)
            log.warning("could not upgrade %s to part format %s: %s", self.doc_id, cur, exc)
            self._upgrade_gave_up = True  # (it would fail the same way at every welcome: said once)
            self._notice("upgrade_failed", f"This {self.NOUN} could not be updated to the {self.NOUN} format of this "
                                           f"openswx ({exc}); it stays view only", None)
            return
        self.upgrade_id = change_id
        self._record(made)
        self._reload_due = True  # (the open part shows the migrated document)

    def _upgraded(self) -> None:
        """Our upgrade is durable: the part is of our format and editable (call with mu held)."""
        self.upgrade_id, self._upgrade_tries, self._upgrade_gave_up = None, 0, False
        self.read_only = bool(self.engine.read_only)
        self.format_version, self.read_only_reason = self._format_now(), None
        self._notice("upgraded", f"This {self.NOUN} was updated to the {self.NOUN} format of this openswx (format "
                                 f"{self.format_version}) and you can edit it; anyone on an older openswx can only "
                                 f"view it until they update", None)

    def _upgrade_refused(self, ev: dict) -> None:
        """Our upgrade was refused: stale (someone changed the part first) asks for the next welcome at once, which
        offers it again, UPGRADE_TRIES times in a row; after that, or refused for any other reason, it is said once
        and the part stays view only: no welcome offers it again until the part is opened again (a new client)."""
        why = ev.get("message") or ev.get("code")
        if ev.get("code") == "stale":
            if self._upgrade_tries < UPGRADE_TRIES and self.network is not None:
                self._upgrade_tries += 1
                try:
                    self.network.reconnect(self.doc_id)
                except Exception:  # noqa: BLE001
                    log.exception("reconnect of %s failed", self.doc_id)
                return
            self._upgrade_gave_up = True
            self._notice("upgrade_failed", f"This {self.NOUN} could not be updated to the {self.NOUN} format of this "
                                           f"openswx (others kept changing it: {why}); it stays view only until you "
                                           f"open it again", None)
            return
        self._upgrade_gave_up = True
        self._notice("upgrade_failed", f"The server refused to update this {self.NOUN} to the {self.NOUN} format of "
                                       f"this openswx ({why}); it stays view only", None)

    def _give_up_newer(self) -> None:
        """The part is of a newer format now (someone upgraded it): our waiting changes were made on the old one
        and can never be sent. Those still waiting are given up (the snapshot first); the copy kept is the part as
        it was before the frame that brought the new format (`_old_live`: the old format, as the user made it, its
        version marker kept), not the changes rebased onto the migrated document, which a migration that moved what
        they wrote would make meaningless. A Sync issue points at it. APP.lock held."""
        with self.mu:
            old, self._old_live = self._old_live, None
            res = self.engine.discard_pending() if self.engine.has_pending else None
            if old is None and res is None:
                return
            n = old[1] if old is not None else len(res[1])
            work = old[0] if old is not None else res[0]
            work = self.blobs.internalize(work, strict=False)  # (before the snapshot may remove its blobs)
            if res is not None:
                self._snapshot()
                self._answered(refused=_rolled_ids({"rolled_back": res[1]}))
        path = None
        try:
            path = copies.keep(work, self.part_name())
        except OSError:
            log.exception("could not keep a copy of %s", self.doc_id)
        self._reload()
        text = (f"{_n(n)} of yours could not be sent: someone updated this {self.NOUN} with a newer openswx, so this "
                f"openswx can only view it" + (f"; a copy of your edits was kept: {path}" if path else ""))
        issue = self._issue(issues.KEPT_COPY, text, copy=path) if path else None
        self._notice("discarded", text, path, issue)
        S.APP.bump("collab_sync", {"document": self.doc.name, "seq": self.engine.seq}, True, "", "collab")

    def _after_receive(self, out: dict) -> tuple[bool, bool | None]:
        """Apply an outcome to the open part (APP.lock held) and show its events. Returns (anything applied,
        rebuild needed: True / False, or None when the part was reloaded whole)."""
        events = out["events"]
        ops = out["apply"]
        applied, rebuild = False, False
        whole = False
        ups = [ev for ev in events if ev.get("upgrade")]
        if ups:  # (our upgrade, refused: the part shown again whole, as this version reads it; no issue)
            events = [ev for ev in events if not ev.get("upgrade")]
            ops, whole = [], True
            for ev in ups:
                self._upgrade_refused(ev)
        taken = next((ev for ev in events if ev["kind"] == "name_taken"), None)
        lost = next((ev for ev in events if ev["kind"] == "refused" and ev.get("code") == "missing_blob"
                     and ev.get("change_id") not in self._reblobbed), None)
        if lost is not None and self.doc is not None and self._lost_blob(lost):
            events = [ev for ev in events if ev is not lost]
            ops = []  # (the open part already shows `before`, which was made again)
        if self.doc is not None and ops:
            if taken is not None:
                applied, rebuild = True, self._name_taken(taken, ops)
            else:
                applied, rebuild = True, self._patch(ops)
        if self.doc is not None:
            touched = set()
            if any(ev["kind"] in ("remote", "accepted") for ev in events):
                touched = self._touched(ops) | self._my_sketches
            for ev in events:
                kind = ev["kind"]
                if kind == "refused" and ev.get("code") == "read_only" and self._newer_drop:
                    continue  # (the part became newer: _give_up_newer keeps the old-format work instead)
                if kind in ("refused", "too_old"):
                    self._refused(ev)
                elif kind == "remote":
                    self._remote(ev)
                elif kind == "reverted":
                    with self.cond:
                        self.requests[ev["request_id"]] = ev
                        self.cond.notify_all()
            if touched and self._fix_labels(touched):
                applied, rebuild = True, True
            with self.mu:
                if not self.engine.has_pending:
                    self._my_sketches.clear()
            if self._newer_drop:
                self._newer_drop = False
                try:
                    self._give_up_newer()
                except Exception:  # noqa: BLE001 - the changes stay held (Sync issues): never lost
                    log.exception("could not give up the changes of %s made on the old format", self.doc_id)
                applied, rebuild = True, None
            if whole:
                self._reload()
                applied, rebuild = True, None
        if any(ev["kind"] == "desync" for ev in events) and self.network is not None:
            try:
                self.network.reconnect(self.doc_id)
            except Exception:  # noqa: BLE001
                log.exception("reconnect of %s failed", self.doc_id)
        if events or out["other"]:
            changed()
        return applied, rebuild

    def _patch(self, ops: list[dict]) -> bool | None:
        """Patch the open part; True when a rebuild is due, None when it was reloaded whole instead."""
        try:
            first = patch.apply_ops(self.doc, self.blobs.internalize(ops))
        except (patch.PatchError, B.MissingBlob) as exc:
            log.warning("operations did not fit %s (%s); reloading it", self.doc_id, exc)
            self._reload()
            return None
        return first is not None

    def _reload(self) -> bool:
        """Show the engine's live document whole (operations that did not fit, a rebuild that failed). When that
        fails the part is `diverged`: it may not show what the engine has, so it is never diffed (a diff of it
        would revert the changes it lacks) until a reload works."""
        try:
            self._fill(self.doc)
        except Exception:  # noqa: BLE001
            log.exception("could not reload %s from the sync engine", self.doc_id)
            self.diverged = True
            return False
        self.diverged = False
        return True

    def _catch_up(self) -> bool:
        """Before a command: a diverged part is reloaded from the engine. False when it is still diverged."""
        return not self.diverged or self._reload()

    def _touched(self, ops: list[dict]) -> set[str]:
        out = set()
        for op in ops:
            path = op.get("path") or op.get("list") or []
            if path[:1] == ["features"]:
                if len(path) > 1:
                    out.add(path[1])
                elif op.get("op") == "insert":
                    out.add((op.get("item") or {}).get("id"))
                elif op.get("op") in ("set",) and isinstance(op.get("value"), list):
                    out.update(f.get("id") for f in op["value"] if isinstance(f, dict))
        return out

    # ------------------------------------------------------------------------------------------- events

    def _refused(self, ev: dict) -> None:
        now = _now_ms()
        rolled = ev.get("rolled_back") or []
        path = None
        if ev["kind"] == "too_old" or copies.worth_keeping(rolled, now):
            try:
                path = copies.keep(self.blobs.internalize(ev["before"], strict=False), self.part_name())
            except OSError:
                log.exception("could not keep a copy of %s", self.doc_id)
        text = self._refusal_text(ev)
        if path is not None:
            text += f". A copy of your edits was kept: {path}"
        who = sorted({self._name_of(c.get("by")) for c in ev.get("conflicts") or []})
        issue = self._refused_issue(ev, text, who, path)
        with self.mu:
            self._answered(refused=_rolled_ids(ev))
            self.conflicts.append({"time": time.time(), "change_id": ev.get("change_id"), "code": ev.get("code") or
                                   ev["kind"], "message": ev.get("message", ""), "text": text,
                                   "commands": [r.get("command") for r in rolled],
                                   "conflicts": ev.get("conflicts") or [], "copy": str(path) if path else None,
                                   "issue": issue})
            self.conflicts = self.conflicts[-50:]
        self._notice(ev["kind"], text, path, issue)

    def _refused_issue(self, ev: dict, text: str, who, path, apply: bool = True) -> str | None:
        """Every rollback of a refused change is a Sync issue (issues.py), with what Apply again and Open need: the
        engine's live() right after the refusal (the base) and the event's `before` (yours). apply=False: the issue
        offers no Apply again. Its id, or None when it could not be written (logged: the rollback stands either
        way)."""
        try:
            with self.mu:
                base = self.engine.live()
        except (RuntimeError, RecursionError):  # (EngineStopped is a RuntimeError)
            log.exception("could not read the document of %s for its Sync issue", self.doc_id)
            return None
        return self._issue(issues.REFUSED, text, who=who, copy=path, base=base, yours=ev["before"], apply=apply)

    def _issue(self, kind: str, why: str, **kw) -> str | None:
        try:
            return issues.add(self.host, kind, self.doc_id, self.part_name(), why, **kw)["id"]
        except (OSError, ValueError, TypeError):
            log.exception("could not record a Sync issue for %s", self.doc_id)
            return None

    def _refusal_text(self, ev: dict) -> str:
        if ev["kind"] == "too_old":
            return "Your change was made on a version too old for the server to judge; your change was undone"
        conflicts = ev.get("conflicts") or []
        if conflicts:
            who = " and ".join(sorted({self._name_of(c.get("by")) for c in conflicts}))
            what = ", ".join(dict.fromkeys(self._what(c.get("path") or [], ev.get("before")) for c in conflicts))
            if all(c.get("kind") == "locked" for c in conflicts):
                return f"{who} is editing {what}; your change was undone"
            return f"{who} changed {what} first; your change was undone"
        return f"The server refused your change ({ev.get('message') or ev.get('code')}); your change was undone"

    def _name_of(self, client_id) -> str:
        p = self.peers.get(client_id)
        if p and p.get("name"):
            return str(p["name"])
        for lock in self.locks.values():
            if lock.get("client_id") == client_id and lock.get("name"):
                return str(lock["name"])
        if client_id and client_id == self.you.get("client_id"):
            return "You (in another window)"
        for r in reversed(self.recent):  # (someone who has left since: the name their changes carried)
            if client_id and r.get("client_id") == client_id and r.get("author_name"):
                return str(r["author_name"])
        return "Someone"

    def _what(self, path: list, before: dict | None) -> str:
        if path[:1] == ["features"]:
            if len(path) < 2:
                return "the feature tree"
            for f in list(self.doc.features if self.doc else []) + list((before or {}).get("features") or []):
                if f.get("id") == path[1]:
                    return str(f.get("name") or path[1])
            return str(path[1])
        return f"the part's {path[0]}" if path else "the part"

    def _remote(self, ev: dict) -> None:
        with self.mu:
            self.recent.append({k: ev.get(k) for k in ("seq", "client_id", "author_name", "command", "undo_of",
                                                       "reverts")} | {"time": time.time()})
            self.recent = self.recent[-50:]
            p = self.peers.get(ev.get("client_id"))
            if p is not None:
                p.pop("draft", None)  # (the protocol: a peer's change clears its draft)

    def _name_taken(self, ev: dict, rollback_ops: list[dict]) -> bool | None:
        """A rolled-back change would have repeated a name (`list`: features; an assembly's components and mates
        too): make it again with the next free name, as an ordinary local change (no toast). The open part shows
        `before` (the engine's live before the frame); it is patched to `before` with the rename. Falls back to the
        rollback when that cannot be done.

        An undo (or redo) that brings back an item another client made (a foreign id) is never made again: as a
        plain change that id is not ours to create, so the server could refuse it and the undo would be lost
        unseen. It stays rolled back and a Sync issue names the item."""
        before = ev["before"]
        list_name = ev.get("list") or "features"
        restored = None
        try:
            with self.mu:
                live = self.engine.live()
            restored = self._restored_foreign(ev, list_name, live)
            renamed = None if restored is not None else self._renamed(before, list_name, ev["name"], live)
        except (ValueError, RuntimeError, RecursionError):  # (EngineStopped is a RuntimeError)
            log.exception("could not find a free name for %s's change", self.doc_id)
            renamed = None
        if restored is not None:
            word = self._item_word(list_name)
            where, item = restored
            text = (f"Your undo could not be applied because the name {ev['name']} is now taken by another {word}; it "
                    f"would have brought back the {self._item_word(where)} {item.get('name') or item['id']}, so "
                    f"nothing was brought back")
            # (no Apply again: it would bring back another client's item as a plain change, which only an undo may)
            with self.mu:
                self._answered(refused=_rolled_ids(ev))
            self._notice("refused", text, None, self._refused_issue(ev, text, [], None, apply=False))
            return self._patch(rollback_ops)
        if renamed is not None:
            rolled = ev.get("rolled_back") or []
            offline = any(r.get("offline") for r in rolled) or not self.online
            at = min((int(r.get("at_ms") or 0) for r in rolled), default=_now_ms()) or _now_ms()
            command = (rolled[-1].get("command") if rolled else None) or "rename"
            reads = self._reads(renamed, self._written_vs(renamed, live))
            change_id = uuid.uuid4().hex
            try:
                with self.mu:
                    made = self.engine.local_change(renamed, reads, change_id, command, offline, at)
                    if made is not None:
                        self._record(made)
                        self._own(change_id)
                        self._answered(replaced=dict.fromkeys(_rolled_ids(ev), change_id))
                if made is not None:
                    ops = self._ops_between(before, renamed)
                    return self._patch(ops)
            except (ValueError, OSError, RuntimeError, RecursionError):  # (EngineStopped is a RuntimeError)
                log.exception("could not make %s's change again under a free name", self.doc_id)
        text = f"{ev['name']} is taken; your change was undone"
        with self.mu:
            self._answered(refused=_rolled_ids(ev))
        self._notice("refused", text, None, self._refused_issue(ev, text, [], None))
        return self._patch(rollback_ops)

    def _item_word(self, list_name: str) -> str:
        """What the messages call an item of `list_name`."""
        return "feature"

    KEYED = ("features",)  # (the keyed lists whose items a remake could bring back: an assembly's are more)

    def _restored_foreign(self, ev: dict, list_name: str, live: dict) -> tuple[str, dict] | None:
        """(list, item) of an item that the rolled-back changes brought back although another client made it, or
        None. Only an undo or a redo (the engine's own commands) can bring one back, so one must be among the
        rolled-back changes, in any place (the refused one, or one rolled back with it). The item: in one of the
        KEYED lists of `before` (live() before the rollback), not in `live` (after it), its id not starting with
        ours: remade from `before` as a plain change, it would be a new item with an id that is not ours. The item
        named in the clash comes first when it is one."""
        rolled = ev.get("rolled_back") or []
        if not any(isinstance(r, dict) and r.get("command") in ("undo", "redo") for r in rolled):
            return None
        before = ev.get("before") if isinstance(ev.get("before"), dict) else {}
        prefix = self.engine.client_id + "."
        found = []
        for name in self.KEYED:
            items = live.get(name)
            here = {x.get("id") for x in items if isinstance(x, dict)} if isinstance(items, list) else set()
            items = before.get(name)
            for x in items if isinstance(items, list) else ():
                if (isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"] not in here
                        and not x["id"].startswith(prefix)):
                    found.append((name, x))
        found.sort(key=lambda f: not (f[0] == list_name and f[1].get("name") == ev.get("name")))
        return found[0] if found else None

    def _lost_blob(self, ev: dict) -> bool:
        """`missing_blob`: the server lacks a blob the change refers to (it should not happen: blobs go before their
        change). The engine has rolled the change back (with those that depend on it); it is made again at once
        from `before` (what the open part still shows), as one new change, and the network asks the server again
        which blobs it lacks, so they are uploaded before it goes. No toast. False when it cannot be made again."""
        before = ev["before"]
        rolled = ev.get("rolled_back") or []
        offline = any(r.get("offline") for r in rolled) or not self.online
        at = min((int(r.get("at_ms") or 0) for r in rolled), default=_now_ms()) or _now_ms()
        command = (rolled[-1].get("command") if rolled else None) or "resend"
        with self.mu:
            live = self.engine.live()
        written = self._written_vs(before, live)
        forget = getattr(self.network, "forget_blobs", None)
        if forget is not None:
            forget(self.doc_id)
        log.warning("the server lacked a blob of %s; sending the change again", self.doc_id)
        change_id = uuid.uuid4().hex
        try:
            with self.mu:
                made = self.engine.local_change(before, self._reads(before, written), change_id,
                                                command[:200], offline, at)
                if made is not None:
                    self._reblobbed.add(change_id)  # (a second missing_blob for it is an ordinary refusal)
                    self._record(made)
                    self._own(change_id)
                    self._answered(replaced=dict.fromkeys(_rolled_ids(ev), change_id))
                else:  # (nothing to make again: those changes are gone, never answered)
                    self._answered(replaced=dict.fromkeys(_rolled_ids(ev), ""))
        except (ValueError, OSError, EngineStopped, RecursionError):
            log.exception("could not make %s's change again after missing_blob", self.doc_id)
            return False
        return True

    def _renamed(self, before: dict, list_name: str, name: str, live: dict) -> dict | None:
        """`before` with our item of `list_name` named `name` given the next free name (references to it in what our
        changes wrote follow), or None when there is none. A part has only `features`."""
        if list_name != "features":
            return None
        d = copy.deepcopy(before)
        feats = d.get("features") or []
        theirs = {f.get("id"): f for f in live.get("features") or []}
        mine = [f for f in feats if f.get("name") == name and (theirs.get(f.get("id")) or {}).get("name") != name]
        if not mine:
            prefix = self.engine.client_id + "."
            mine = [f for f in feats if f.get("name") == name and str(f.get("id", "")).startswith(prefix)]
        if not mine:
            return None
        changed = [f for f in feats if theirs.get(f.get("id")) != f]  # (what the rolled-back changes wrote)
        new = _next_free(name, {f.get("name") for f in feats} | {f.get("name") for f in theirs.values()})
        mine[-1]["name"] = new
        folders = d.get("folders") if d.get("folders") != live.get("folders") else []  # (ours only if we wrote them)
        rename_refs(changed, folders, name, new, mine[-1].get("type"))
        return d

    def _ops_between(self, a: dict, b: dict) -> list[dict]:
        """The engine's operations that turn `a` into `b` (from a scratch engine on `b`)."""
        tmp = Engine(self.engine.client_id, b, 0)
        if tmp.local_change(a, [], "between-1", "between", False, 0) is None:
            return []
        return tmp.undo("between-2", False, 0)[0]

    def _fix_labels(self, fids: set[str]) -> bool:
        """Two items of one sketch with one label (two people drew in it at once): the client whose item is still
        pending (not in the confirmed document) relabels it, as an ordinary local change; the one confirmed first
        never acts, so the two sides never both relabel and chase each other. A dimension's references in
        expressions follow it, in what our pending changes wrote."""
        prefix = self.engine.client_id + "."
        renamed: list[tuple[str, str, str]] = []  # (sketch name, old label, new label) of dimensions
        touched = False
        confirmed: dict | None = None
        for f in self.doc.features:
            if f.get("id") not in fids or f.get("type") != "sketch":
                continue
            sk = (f.get("params") or {}).get("sketch")
            if not isinstance(sk, dict):
                continue
            items = []  # (label, id, the dict holding the label, is a dimension)
            for pid, p in (sk.get("points") or {}).items():
                if isinstance(p, dict):
                    items.append((p.get("label", pid), pid, p, False))
            for eid, e in (sk.get("entities") or {}).items():
                if isinstance(e, dict):
                    items.append((e.get("label", eid), eid, e, False))
            for r in sk.get("relations") or []:
                if isinstance(r, dict):
                    items.append((r.get("label", r.get("id")), r.get("id"), r, False))
            for dm in sk.get("dimensions") or []:
                if isinstance(dm, dict):
                    items.append((dm.get("label", dm.get("id")), dm.get("id"), dm, True))
            groups: dict[str, list] = collections.defaultdict(list)
            for it in items:
                groups[it[0]].append(it)
            tops = {True: 0, False: 0}
            for lab, _id, _h, is_dim in items:
                m = _LABEL.fullmatch(lab) if isinstance(lab, str) else None
                if m:
                    tops[is_dim] = max(tops[is_dim], int(m.group(2)))
            for lab, group in groups.items():
                if len(group) < 2 or not isinstance(lab, str):
                    continue
                own = [g for g in group if str(g[1]).startswith(prefix)]
                if not own:
                    continue
                if confirmed is None:
                    try:
                        with self.mu:
                            confirmed = self.engine.confirmed()
                    except (RuntimeError, RecursionError):  # (EngineStopped: loaded again; relabelled later)
                        log.exception("could not read the confirmed document of %s", self.doc_id)
                        return False
                held = _sketch_item_ids(confirmed, f.get("id"))
                own = [g for g in own if g[1] not in held]  # (only an item still pending)
                if len(own) == len(group):
                    own = sorted(own, key=lambda g: str(g[1]))[1:]
                if not own:
                    continue
                if not touched:
                    self._prime()  # (before the edit: the relabel is what differs)
                m = _LABEL.fullmatch(lab)
                stem = m.group(1) if m else lab.rstrip("0123456789") or "X"
                for _lab, _id, holder, is_dim in own:
                    tops[is_dim] += 1
                    holder["label"] = f"{stem}{tops[is_dim]}"
                    touched = True
                    if is_dim:
                        renamed.append((f.get("name"), lab, holder["label"]))
        if not touched:
            return False
        if renamed:
            confirmed = confirmed or {}
            theirs = {f2.get("id"): f2 for f2 in confirmed.get("features") or []}
            for sketch, old, new in renamed:
                for f in self.doc.features:  # (features our pending changes wrote: theirs keep their own D<n>)
                    if isinstance(f.get("params"), dict) and plain(self.blobs.externalize(f)) != theirs.get(f.get("id")):
                        rename_dimension_refs(f["params"], sketch, old, new)
                for attr in ("variables", "configurations", "tolerances", "design_table"):
                    v = getattr(self.doc, attr, None)
                    if isinstance(v, (dict, list)) and plain({"v": v})["v"] != confirmed.get(attr):
                        rename_dimension_refs(v, sketch, old, new)
        try:
            self._local("relabel")
        except (DocumentError, RuntimeError, RecursionError):
            log.exception("could not send the relabelled sketch of %s", self.doc_id)
        return True

    # ------------------------------------------------------------------------------------------ local changes

    @property
    def online(self) -> bool:
        net = self.network
        return net is not None and self.welcomed and not self.closed and bool(net.online(self.doc_id))

    connected = online

    def _shown_here(self) -> bool:
        return self.doc is not None and any(d is self.doc for d in list(S.APP.documents.values()))

    def _prime(self) -> None:
        """Each feature as JSON before a command (once after each remote change): what it wrote is what differs
        after it."""
        if self._feature_json is None:
            self._feature_json = _feature_strings(self.blobs.externalize(self.doc.features))

    def _written(self, after: dict) -> tuple[set, dict]:
        """What the command wrote (the ids of the features whose JSON changed since `_prime`), and each feature's JSON
        now (the next command's `_prime`)."""
        now = _feature_strings(after.get("features") or [])
        old = self._feature_json or {}
        return {fid for fid, s in now.items() if old.get(fid) != s}, now

    def _written_vs(self, after: dict, base: dict) -> set:
        """What `after` wrote over `base` (both as they travel), in `_written`'s terms: feature ids."""
        base_feats = base.get("features") or []
        return {f.get("id") for f in after.get("features") or [] if f not in base_feats}

    def _reads(self, after: dict, written: set[str]) -> list[list[str]]:
        """For each feature written, the features it relies on without writing them: what it consumes and the
        features its params name (PartDocument.rename's keys)."""
        feats = after.get("features") or []
        by_name = {f.get("name"): f.get("id") for f in feats if isinstance(f, dict)}
        out: dict[str, list[str]] = {}
        for f in feats:
            if not isinstance(f, dict) or f.get("id") not in written or not isinstance(f.get("params"), dict):
                continue
            names = feature_refs(f)
            try:
                names += consumed_sketches(f)
            except (KeyError, TypeError, AttributeError):
                pass
            for n in names:
                fid = by_name.get(n) if isinstance(n, str) else None
                if fid and fid not in written:
                    out.setdefault(fid, ["features", fid])
        return list(out.values())[:MAX_READS]

    def _local(self, command: str) -> None:
        """Record what the last command did to the open part as one change (APP.lock held)."""
        doc = self.doc
        if self.diverged:  # (the part lacks what the engine has: a diff would revert it; never diff it)
            if self._reload():
                raise DocumentError(f"the cloud {self.NOUN} {doc.name} was out of date; it was brought up to date and "
                                    f"this change was undone: make it again")
            raise DocumentError(f"the cloud {self.NOUN} {doc.name} could not be brought up to date with the "
                                f"collaboration server, so this change was not sent; close and open the "
                                f"{self.NOUN} again")
        try:  # (each new blob on disk before the record that refers to it)
            after = self._content()
        except OSError as exc:
            self._reload()
            raise DocumentError(f"this change to the cloud {self.NOUN} {doc.name} could not be written to disk "
                                f"({exc}); it was undone") from exc
        written, strings = self._written(after)
        if self.foreign:
            with self.mu:
                live = self.engine.live()
            if not protected.same(after, live):
                self._reload()
                raise DocumentError(f"this cloud {self.NOUN} holds changes saved on this computer by another account: "
                                    "give them up first (collab_discard_held; a copy is kept)")
            return
        reads = self._reads(after, written)
        offline = not self.online
        change_id = uuid.uuid4().hex
        with self.mu:
            try:
                made = self.engine.local_change(after, reads, change_id, command[:200], offline, _now_ms())
            except (ValueError, RecursionError) as exc:
                err = exc
            except EngineStopped as exc:
                self._stopped()
                err = exc
            else:
                err = None
                self._feature_json = strings
                if made is not None:
                    self._record(made)
                    self._own(change_id)
                    self._my_sketches |= {f.get("id") for f in after.get("features") or []
                                          if f.get("id") in written and f.get("type") == "sketch"}
        if err is not None:
            self._reload()
            raise DocumentError(f"this change to the cloud {self.NOUN} {doc.name} cannot be sent to the collaboration "
                                f"server ({err}); it was undone") from err
        doc.dirty = False  # (kept by the server and the store: nothing to save, nothing to recover)
        changed()

    # ------------------------------------------------------------------------- this user's changes and answers

    @property
    def own_changes(self) -> list[str]:
        """The ids of this user's local changes to this document made in this process, oldest first (the last
        OWN_KEPT; the same list for a client of the document opened again)."""
        return self._own_rec.ids

    def _own(self, change_id: str) -> None:
        """A local change of this user's was made (call with mu held): its id goes to own_changes."""
        rec = self._own_rec
        with _OWN_MU:
            rec.ids.append(change_id)
            extra = len(rec.ids) - OWN_KEPT
            if extra > 0:
                del rec.ids[:extra]
                rec.base += extra

    def own_count(self) -> int:
        """How many local changes of this user's to this document were made in this process (what `own_since` counts
        from)."""
        rec = self._own_rec
        with _OWN_MU:
            return rec.base + len(rec.ids)

    def own_since(self, n: int) -> list[str]:
        """The ids of this user's local changes to this document made after the first `n` (own_count then)."""
        return own_since(self.host, self.doc_id, n)

    def _answered(self, accepted: dict | None = None, refused=(), replaced: dict | None = None) -> None:
        """Answers to changes of ours (call with mu held): kept (the last ANSWERS_KEPT of each), to be written to the
        store's meta and handed to the open assemblies at the end of the batch of frames (`_flush_answers`). No I/O."""
        acc, ref, rep = self.answers
        nacc, nref, nrep = self._answers_new
        got = False
        for k, v in (accepted or {}).items():
            acc.pop(k, None)
            acc[k] = nacc[k] = v
            got = True
        for k in refused:
            if _change_id(k) and k not in ref:
                ref.append(k)
                nref.append(k)
                got = True
        for k, v in (replaced or {}).items():
            if _change_id(k):
                rep.pop(k, None)
                rep[k] = nrep[k] = v
                got = True
                if k in self.watch and v:  # (made again: its new id is waited for in its place)
                    self.watch[v] = None
        if not got:
            return
        self._trim_answers()
        self._answers_dirty = True

    def _trim_answers(self) -> None:
        """Keep the newest ANSWERS_KEPT answers of each kind, and every answer to a watched change (mu held)."""
        acc, ref, rep = self.answers
        excess = len(self.watch) - WATCH_KEPT
        if excess > 0:
            for k in list(self.watch)[:excess]:
                del self.watch[k]
        for d in (acc, rep):
            if len(d) > ANSWERS_KEPT:
                keep = _keep_answers(list(d), self.watch)
                for k in [k for k in d if k not in keep]:
                    del d[k]
        if len(ref) > ANSWERS_KEPT:
            keep = _keep_answers(ref, self.watch)
            ref[:] = [x for x in ref if x in keep]

    def watch_changes(self, change_ids) -> list[str]:
        """A pending re-pin waits for `change_ids` (APP.lock held, from the assembly): their answers, and those of the
        ids they were made again as (now or later: `_answered`), are kept past the window (in the store's meta at once,
        for a restart) until `unwatch_changes`. Returns the ids now watched for them."""
        out: list[str] = []
        with self.mu:
            rep = self.answers[2]
            for k in change_ids:
                for _ in range(16):  # (made again, perhaps more than once: a bounded walk)
                    if not _change_id(k):
                        break
                    self.watch.pop(k, None)
                    self.watch[k] = None
                    out.append(k)
                    if k not in rep:
                        break
                    k = rep[k]
            self._trim_answers()
            self._answers_dirty = True
        self._flush_answers(notify=False)
        return out

    def unwatch_changes(self, change_ids, keep=frozenset()) -> None:
        """No pending re-pin waits for `change_ids` any more, nor for the ids they were made again as unless in `keep`
        (still waited for): their answers go back to the window (written with the next batch of answers; no I/O)."""
        with self.mu:
            rep, n = self.answers[2], len(self.watch)
            for k in change_ids:
                for _ in range(16):  # (made again, perhaps more than once: a bounded walk)
                    if k in keep:
                        break
                    self.watch.pop(k, None)
                    if k not in rep:
                        break
                    k = rep[k]
            if len(self.watch) != n:
                self._trim_answers()
                self._answers_dirty = True

    def _flush_answers(self, notify: bool = True) -> None:
        """Write the answers received since the last flush to the store's meta (one write for the whole batch, with mu
        let go), then (notify) hand them to the open assemblies whose pending re-pins wait on this document
        (`part_answered`: queued for the applier, so any thread and lock may call this). Called at the end of each
        pump, of the wait for the welcome, of a command that gave changes up, and at close."""
        with self.mu:
            snap = ticket = None
            if self._answers_dirty:
                acc, ref, rep = self.answers
                snap = {"accepted": dict(acc), "refused": list(ref), "replaced": dict(rep) or None,
                        "watch": list(self.watch) or None}
                self._answers_dirty = False
                self._wticket += 1
                ticket = self._wticket
            new = None
            if notify and any(self._answers_new):
                new, self._answers_new = self._answers_new, ({}, [], {})
        with self._wmu:  # (also with nothing to write: what another thread is writing is on disk when this returns)
            store = self.store  # (None once close has run: a flush after it writes nothing, into no new client's store)
            if snap is not None and store is not None and ticket > self._wdone:  # (a newer snapshot is there already)
                self._wdone = ticket
                try:
                    store.write_meta(**snap)
                except OSError:
                    log.exception("could not write the answers of %s", self.doc_id)
        if new is None:
            return
        for c in list(CLIENTS.values()):
            hook = getattr(c, "part_answered", None)
            if c is not self and hook is not None:
                try:
                    hook(self.doc_id, new)
                except Exception:  # noqa: BLE001 - an answer is never lost to another client's failure
                    log.exception("could not hand the answers of %s to %s", self.doc_id, c.doc_id)

    def answers_now(self) -> tuple[dict, list, dict]:
        """A copy of the answers (accepted, refused, replaced), for `judge`."""
        with self.mu:
            acc, ref, rep = self.answers
            return dict(acc), list(ref), dict(rep)

    def _record(self, made) -> None:
        """A record on disk (fsync), then its frame on the network (call with mu held)."""
        frame, record = made[-2], made[-1]
        try:
            self._append(record)
        except OSError as exc:  # (never send what is not on disk: a snapshot covers it, else online only)
            log.error("could not write a change of %s to disk: %s", self.doc_id, exc)
            try:
                self.store.snapshot(self.engine.save())
                self.records_since, self._unsaved_at = 0, None
            except OSError as exc2:
                log.error("could not write the snapshot of %s either: %s", self.doc_id, exc2)
                self.store.close()
                self.store = None
                self.store_note = f"the changes of this {self.NOUN} could not be written to disk ({exc2}): online only"
                self._notice("disk", f"Changes to this {self.NOUN} could not be written to disk: it is online only "
                                     "now, and changes not yet sent are lost if openswx closes before they reach the "
                                     "server", None)
        if frame is not None:
            self._send(frame, change=True)
        if not self._kept:
            try:
                inst = ids.installation(self.server)
                if inst.fresh and self.engine.client_id.endswith("." + inst.client_id):
                    inst.keep()  # (changes are queued under this run's fresh id: keep it for the next run)
            except OSError as exc:  # (the next run cannot go on with this id: its queue is still sent)
                log.warning("could not keep the client id of %s: %s", self.doc_id, exc)
            self._kept = True

    def _append(self, record: bytes) -> None:
        if self.store is None:
            return
        self.store.append(record)
        self._unsaved(1)
        if self.records_since >= SNAPSHOT_EVERY and not self.busy:
            self._snapshot()

    def _unsaved(self, n: int) -> None:
        """The engine changed (a record appended, a change received): the snapshot is behind it."""
        self.records_since += n
        self._unsaved_at = time.monotonic()

    def _snapshot(self) -> bool:
        """Write the snapshot (call with mu held). True when it is on disk (or there is no store, or no document yet:
        the empty stand-in is never written, or the next open would show an empty document)."""
        if self.store is None or self.engine is None or not self.loaded:
            return True
        try:
            state = self.engine.save()
            self.store.snapshot(state)
        except OSError:
            log.exception("could not write the snapshot of %s", self.doc_id)
            if self._unsaved_at is not None:
                self._unsaved_at = time.monotonic()  # (the idle snapshot tries again later, not at once)
            return False
        self.records_since, self._unsaved_at = 0, None
        self._collect_blobs(state)
        return True

    def _collect_blobs(self, state: bytes) -> None:
        """Remove the store's blob files nothing refers to any more (call with mu held, right after the snapshot
        `state` was written: the queue is empty then). What refers to a blob: the engine's state (the confirmed
        and live documents, the changes waiting, the undo history) and the saved versions of the part's Sync
        issues. Any 64 hex digits in them count, which errs on keeping; so do blobs written here moments ago
        (blobs.GC_GRACE: a change or a frame about to refer to them). Never raises: a file left is only space.
        The scan relies on engine.save() holding the hashes as plain text (uncompressed MessagePack): were it ever
        compressed, every blob would look unreferenced, and test_collab_upgrade's
        test_blob_files_nothing_refers_to_are_removed_when_the_snapshot_is_written fails."""
        if self.blobs is None or self.store is None:
            return
        try:
            keep = {m.decode("ascii") for m in _HEX64.findall(state)}
            keep |= issues.blob_refs(self.host, self.doc_id)
            gone = self.blobs.collect(keep)
        except Exception:  # noqa: BLE001 - an issue that cannot be read: nothing is removed this time
            log.warning("could not clean up the blob files of %s", self.doc_id, exc_info=True)
            return
        if gone:
            log.info("removed %d blob files of %s nothing refers to", gone, self.doc_id)

    def idle_snapshot(self) -> bool:
        """The applier, every second: a part quiet for SNAPSHOT_IDLE seconds whose snapshot is behind writes it,
        taking APP.lock briefly (never waiting for it: a command holds it, and the next second will do).
        True when it wrote one."""
        at = self._unsaved_at
        if at is None or self.closed or self.busy or time.monotonic() - at < SNAPSHOT_IDLE:
            return False
        if not S.APP.lock.acquire(timeout=0.05):
            return False
        try:
            if self.closed or self.busy or self._unsaved_at is None:
                return False
            with self.mu:
                return self._snapshot()
        finally:
            S.APP.lock.release()

    def _send(self, frame: bytes, change: bool = False) -> None:
        if change and self.held_reason is not None:
            return  # (held: the server refused a blob; the engine resends after collab_discard_held)
        if self.network is not None:
            try:
                self.network.send(self.doc_id, frame)
            except Exception:  # noqa: BLE001 - the network notices a broken socket and reconnects
                log.exception("could not queue a frame for %s", self.doc_id)

    def _after_command(self, command: str, ok: bool) -> None:
        if self.closed or not self._shown_here():
            return
        if ok:
            self._local(command)
            return
        with self.mu:  # (a failed command that left something changed: back to what the engine has)
            live = self.engine.live()
        try:
            cur = self._content()
        except OSError:
            self._reload()
            return
        if not protected.same(cur, live):
            self._reload()

    def undo_redo(self, which: str) -> dict:
        """Undo or redo this user's own change through the engine (APP.lock held, from the undo command)."""
        offline = not self.online
        with self.mu:
            fn = self.engine.undo if which == "undo" else self.engine.redo
            change_id = uuid.uuid4().hex
            try:
                res = fn(change_id, offline, _now_ms())
            except (ValueError, RecursionError) as exc:
                raise DocumentError(f"cannot {which} in this cloud {self.NOUN}: {exc}") from exc
            except EngineStopped as exc:
                self._stopped()
                raise DocumentError(f"cannot {which} in this cloud {self.NOUN}: the sync engine stopped and was loaded "
                                    f"again") from exc
            if res is None:
                changed()
                raise DocumentError(f"nothing of yours to undo in this cloud {self.NOUN}" if which == "undo" else
                                    f"nothing to redo in this cloud {self.NOUN}")
            ops = res[0]
            self._record(res)
            self._own(change_id)  # (an undo in context is part of the state a re-pin takes too)
        if self._patch(ops):
            try:
                self.doc.rebuild()
            except Exception:  # noqa: BLE001
                log.exception("rebuild of %s after %s failed; reloading it", self.doc_id, which)
                self._reload()
        self._feature_json = None
        self.doc.dirty = False
        changed()
        return {**self.doc.summary(), "undone" if which == "undo" else "redone": True,
                "pending": self.engine.pending_count}

    def discard_pending(self, why: str | None = None, *, only_held: bool = False) -> dict:
        """Give up every change waiting for the server (held while read-only, or never answered): the snapshot
        first, then a kept copy of the part with them, then the part as the server has it (APP.lock held). `why`:
        what the notice and the Sync issue say happened (else "N held changes given up"). only_held: only when
        they are held (the Sync issues list's Dismiss), looked at in the same hold of `mu` that gives them up, so
        a welcome that ends the hold in between cannot have changes given up that would have been sent; else
        nothing is done and the answer has held: False."""
        with self.mu:
            if only_held and issues._held_client(self) is None:
                return {"discarded": 0, "copy": None, "issue": None, "held": False}
            res = self.engine.discard_pending()
            if res is None:
                if self.held_reason is not None:
                    self.held_reason = None
                    self._write_hold()
                changed()
                return {"discarded": 0, "copy": None, "issue": None}
            before, rolled = res
            before = self.blobs.internalize(before, strict=False)  # (before the snapshot may remove its blobs)
            self._snapshot()
            self._answered(refused=_rolled_ids({"rolled_back": rolled}))
            if self.held_reason is not None:
                self.held_reason = None
                self._write_hold()
            foreign, self.foreign = self.foreign, False
            if foreign:  # (another account's queue given up: this account's id from now on)
                self.read_only = False
                self.store_note = None
                self._switch_id()
        path = None
        try:
            path = copies.keep(before, self.part_name())
        except OSError:
            log.exception("could not keep a copy of %s", self.doc_id)
        self._reload()
        if foreign and self.network is not None:
            self.network.attach(self)
        self._flush_answers()
        n = len(rolled)
        text = ((why or f"{n} held change{'s' if n != 1 else ''} given up")
                + (f"; a copy of your edits was kept: {path}" if path else ""))
        issue = self._issue(issues.KEPT_COPY, text, copy=path) if path else None
        self._notice("discarded", text, path, issue)
        S.APP.bump("collab_sync", {"document": self.doc.name, "seq": self.engine.seq}, True, "", "collab")
        return {"discarded": n, "copy": str(path) if path else None, "issue": issue}

    VIEW_KEYS = ("rollback", "active_config", "display_state")  # (each person's own: Apply again leaves them)

    def apply_again(self, base: dict, yours: dict) -> dict:
        """A refused change made again on top of the part as it is now (the Sync issues list's Apply again; APP.lock
        held): the operations from `base` (the engine's document right after the refusal) to `yours` (the part as
        you had it), applied to the open part as one new local change, which the engine judges as any other (and
        undo takes back in one step). When they no longer fit (what they edit is gone), DocumentError and nothing
        is applied. Returns {applied, changed (False: the part had your edit already), pending}."""
        from openswx_collab_core import diff
        doc = self.doc
        if self.closed or not self._shown_here():
            raise DocumentError(f"this cloud {self.NOUN} is not open here")
        with self.mu:
            held = issues._held_client(self)
        if self.read_only or held:
            raise DocumentError(f"{doc.name} is view only for you now ({held or 'read only'}): your edit cannot be "
                                f"applied again")
        if not self._catch_up():
            raise DocumentError(f"{doc.name} could not be brought up to date with the collaboration server, so your "
                                f"edit was not applied again; close and open the {self.NOUN} again")
        try:
            ops = [op for op in diff(base, yours) if (op.get("path") or op.get("list") or [""])[0] not in self.VIEW_KEYS]
        except ValueError as exc:
            raise DocumentError(f"the versions saved with this issue cannot be compared ({exc})") from exc
        with self.mu:
            before = self.engine.pending_count
        if ops:
            self._prime()
            try:
                ops = self.blobs.internalize(ops)
            except B.MissingBlob as exc:
                log.info("Apply again on %s lacks an imported body: %s", self.doc_id, exc)
                raise DocumentError("your edit cannot be applied again: an imported body it uses is no longer on "
                                    "this computer. Nothing was applied; the issue stays, and Open shows your "
                                    "version as far as it can") from exc
            try:
                self._apply_again_ops(ops)
            except patch.PatchError as exc:
                log.info("Apply again on %s does not fit: %s", self.doc_id, exc)
                raise DocumentError(f"your edit cannot be applied again: what it changed is no longer in {doc.name} "
                                    f"as it was (someone deleted or replaced it since). Nothing was applied; the "
                                    f"issue stays, and Open shows your version") from exc
            self._local("apply again")  # (one change, judged by the engine; undone with the document on failure)
        with self.mu:
            after = self.engine.pending_count
        return {"applied": True, "changed": after > before, "pending": after}

    def _apply_again_ops(self, ops: list[dict]) -> None:
        """Apply Apply again's operations (blobs in) to the open document and show it: patch.PatchError when one
        does not fit (nothing changed then); DocumentError when it cannot be shown with them (the engine's
        document shown again)."""
        doc = self.doc
        if patch.apply_ops(doc, ops) is not None:
            try:
                doc.rebuild()
            except Exception as exc:  # noqa: BLE001 - never leave a half-built part: the engine's document again
                log.exception("rebuild of %s after Apply again failed", self.doc_id)
                self._reload()
                raise DocumentError(f"your edit could not be applied again: {doc.name} did not rebuild with it "
                                    f"({type(exc).__name__}). Nothing was applied") from exc

    def _stopped(self) -> None:
        """The engine stopped after an internal error: load it again from the store, show its document."""
        log.error("the sync engine of %s stopped; loading it again", self.doc_id)
        loaded = None
        if self.store is not None:
            try:
                loaded = self.store.load()
            except StoreCorrupt as exc:
                loaded = (exc.snapshot, exc.records)
                self._damaged(exc)
            except OSError as exc:
                log.error("could not read the store of %s: %s", self.doc_id, exc)
        if loaded is None:
            self.state, self.error = "error", "the sync engine stopped"
            return
        try:
            self.engine = Engine.load(*loaded)
        except (RuntimeError, ValueError, RecursionError) as exc:  # (StateVersionError and EngineStopped too)
            log.error("could not load the sync engine of %s again: %s", self.doc_id, exc)
            self.state, self.error = "error", "the sync engine stopped"
            return
        self._reload_due = True
        self.gen += 1
        self.inbox.clear()
        self.welcomed = False
        self.needs_reconnect = True
        if self.network is not None:
            threading.Thread(target=self.network.reconnect, args=(self.doc_id,), daemon=True).start()

    def _report(self) -> None:
        """rebuild.report after a rebuild of a server state (no change of ours pending)."""
        if not self.report_due or not self.online or self.read_only:
            return
        with self.mu:
            if self.engine.has_pending:
                return
            seq = self.engine.seq
        self.report_due = False
        if seq <= self.last_report:
            return
        by_name = {f.get("name"): f.get("id") for f in self.doc.features}
        errors = {}
        for name, st in (getattr(self.doc, "state", {}) or {}).items():
            fid = by_name.get(name)
            if isinstance(st, dict) and st.get("error") and isinstance(fid, str) and len(fid) <= 200:
                errors[fid] = str(st["error"])[:500]
                if len(errors) >= 500:
                    break
        try:
            frame = encode_client({"t": "rebuild.report", "seq": seq, "errors": errors})
        except ValueError:
            log.exception("could not encode the rebuild report of %s", self.doc_id)
            return
        with self.mu:
            self._send(frame)
        self.last_report = seq

    # ------------------------------------------------------------------------- messages the engine passes on

    def _other(self, m: dict) -> None:
        """A message the engine does not own (call with mu held)."""
        t = m.get("t")
        if t == "welcome":
            self.role = m.get("role")
            if isinstance(self.role, str) and self.meta.get("role") != self.role:  # (the closed part's state: peek)
                self.meta["role"] = self.role
                self._write_meta()
            self.read_only_reason = m.get("read_only_reason")
            self.format_version = m.get("format_version")
            self.you = m.get("you") or {}
            self.project_id = m.get("project_id") or self.project_id
            me = self.you.get("client_id")
            self.peers = {p["client_id"]: dict(p) for p in m.get("peers") or [] if p.get("client_id") != me}
            self.locks = {_key(lk.get("path")): lk for lk in m.get("locks") or []}
            self.broken = dict(m.get("broken") or {})
        elif t == "peer.joined":
            p = m.get("peer") or {}
            if p.get("client_id") and p.get("client_id") != self.you.get("client_id"):
                self.peers[p["client_id"]] = dict(p)
        elif t == "peer.left":
            self.peers.pop(m.get("client_id"), None)
        elif t == "peer.list":
            me = self.you.get("client_id")
            self.peers = {p["client_id"]: dict(p) for p in m.get("peers") or [] if p.get("client_id") != me}
        elif t in ("presence", "draft"):
            self._peer_data(t, m.get("client_id"), m.get("data"))
        elif t == "presence.batch":
            for cid, data in (m.get("presence") or {}).items():
                self._peer_data("presence", cid, data)
            for cid, data in (m.get("drafts") or {}).items():
                self._peer_data("draft", cid, data)
        elif t == "lock.changed":
            for lk in m.get("locks") or []:
                self.locks[_key(lk.get("path"))] = lk
            for path in m.get("released") or []:
                self.locks.pop(_key(path), None)
        elif t == "lock.result":
            rid = m.get("request_id")
            if rid in self.requests:
                self.requests[rid] = m
        elif t == "rebuild.status":
            self.broken = dict(m.get("broken") or {})
        elif t == "version.created":
            self.versions.append({k: m.get(k) for k in ("id", "name", "seq")})
        elif t == "error":
            self.error = f"{m.get('code')}: {m.get('message', '')}"
            rid = m.get("request_id")
            if rid in self.requests:
                self.requests[rid] = m
        self.cond.notify_all()
        changed()

    def _peer_data(self, kind: str, client_id, data) -> None:
        p = self.peers.get(client_id)
        if p is None:
            return
        if data is None:
            p.pop(kind, None)
        else:
            p[kind] = data

    # ----------------------------------------------------------------------- presence, drafts, locks (Task 8)

    def presence(self, data: dict) -> bool:
        return self._soft({"t": "presence", "data": data})

    def draft(self, data: dict | None) -> bool:
        return self._soft({"t": "draft", "data": data})

    def _soft(self, msg: dict) -> bool:
        if not self.online:
            return False
        try:
            frame = encode_client(msg)
        except ValueError as exc:
            raise DocumentError(f"cannot send that {msg['t']}: {exc}") from exc
        with self.mu:
            self._send(frame)
        return True

    def feature_target(self, name: str) -> list[str]:
        """A lock path for a feature name or id ('structure': the feature list itself)."""
        if name == "structure":
            return ["features"]
        for f in self.doc.features:
            if name in (f.get("name"), f.get("id")):
                return ["features", f["id"]]
        raise DocumentError(f"no feature named {name!r} (or 'structure' for the feature tree)")

    def lock(self, paths: list[list[str]], timeout: float = 10.0) -> dict:
        if not self.online:
            raise DocumentError("locking needs the collaboration server, which is not reachable now")
        rid = uuid.uuid4().hex[:16]
        frame = encode_client({"t": "lock.acquire", "request_id": rid, "paths": paths})
        end = time.monotonic() + timeout
        with self.cond:
            self.requests[rid] = None
            self._send(frame)
        try:
            with S.unlocked(), self.cond:
                while self.requests.get(rid) is None and self.online and time.monotonic() < end:
                    self.cond.wait(min(0.2, max(0.0, end - time.monotonic())))
                res = self.requests.get(rid)
        finally:
            with self.cond:
                self.requests.pop(rid, None)
        if res is None:
            raise DocumentError("the collaboration server did not answer the lock request; try again")
        if res.get("t") == "error":
            raise DocumentError(f"the collaboration server refused the lock: {res.get('message', '')}")
        return {"granted": list(res.get("granted") or []), "denied": list(res.get("denied") or [])}

    def unlock(self, paths: list[list[str]]) -> None:
        self._soft({"t": "lock.release", "paths": paths})

    def lock_target(self, path) -> str:
        """What a lock covers, as a person reads it: a feature's name, 'structure' for the feature list itself."""
        parts = path.split("/") if isinstance(path, str) else list(path or [])
        if parts == ["features"]:
            return "structure"
        if len(parts) >= 2 and parts[0] == "features":
            for f in list(self.doc.features if self.doc is not None else []):
                if f.get("id") == parts[1]:
                    return str(f.get("name") or parts[1])
            return str(parts[1])
        return "/".join(str(x) for x in parts)

    def revert(self, seq: int, timeout: float = 20.0) -> dict:
        """Revert anyone's change from history (change.revert): the server applies its stored inverse as a new
        change and answers change.revert.result, which the engine applies (the applier shows it). Waits for the
        answer with the command lock let go. Returns {ok, seq}; a refusal raises DocumentError with the reason."""
        if not self.online:
            raise DocumentError("reverting a change needs the collaboration server, which is not reachable now")
        if self.read_only:
            raise DocumentError(f"this cloud {self.NOUN} is read-only for you")
        rid = uuid.uuid4().hex[:16]
        frame = encode_client({"t": "change.revert", "request_id": rid, "seq": int(seq)})
        end = time.monotonic() + timeout
        with self.cond:
            self.requests[rid] = None
            self._send(frame)
        try:
            with S.unlocked(), self.cond:
                while self.requests.get(rid) is None and self.online and time.monotonic() < end:
                    self.cond.wait(min(0.2, max(0.0, end - time.monotonic())))
                res = self.requests.get(rid)
        finally:
            with self.cond:
                self.requests.pop(rid, None)
        if res is None:
            raise DocumentError("the collaboration server did not answer the revert; look at the history before "
                                "trying again")
        if res.get("t") == "error" or not res.get("ok"):
            raise DocumentError(f"cannot revert change {seq}: {res.get('message') or res.get('code') or 'refused'}")
        return {"ok": True, "seq": self.seq}

    # ---------------------------------------------------------------------------------------- the rest

    def settled(self) -> bool:
        """Online, nothing of ours waiting for an answer, nothing received waiting to be applied."""
        with self.mu:
            return self.online and not self.engine.has_pending and not self.inbox

    def part_name(self) -> str:
        return (self.doc.name if self.doc is not None else None) or self.meta.get("name") or "Part"

    @property
    def document_id(self) -> str:
        return self.doc_id

    @property
    def seq(self) -> int | None:
        with self.mu:
            return self.engine.seq if self.engine is not None and self.loaded else None

    @property
    def cloud_name(self) -> str:
        return self.meta.get("name") or self.part_name()

    def _notice(self, kind: str, text: str, path, issue: str | None = None) -> None:
        with self.mu:
            self.notices.append({"id": next(_NOTICE_IDS), "time": time.time(), "kind": kind, "text": text,
                                 "copy": str(path) if path else None, "issue": issue})
            self.notices = self.notices[-50:]
        changed()

    def original_content(self) -> dict:
        """The part as the server confirmed it, in file form (blobs back in): what Save a copy of a part of a newer
        format writes, never this version's reading of it. Its "name" is the part's name here (as every copy saved
        from openswx has it): a key every format version reads alike, so nothing of the newer version is lost."""
        with self.mu:
            confirmed = self.engine.confirmed()
        return {**inserted.detached(self.blobs.internalize(confirmed, strict=False)), "name": self.part_name()}

    def backup_snapshot(self) -> tuple[int, dict] | None:
        with self.mu:
            if self.engine is None or not self.welcomed:
                return None
            seq, confirmed = self.engine.seq, self.engine.confirmed()
        return seq, {**inserted.detached(self.blobs.internalize(confirmed, strict=False)), "name": self.part_name()}

    def view_only(self) -> dict | None:
        """Why this part can only be looked at here ({"reason", "message"}: session.view_only), or None. In order:
        the role is viewer (the welcome's, or the listing's until one comes); the part's format is newer than this
        openswx (the welcome's format_version, or the content's own version); changes held from another account;
        the server says read_only for another reason (its reason is the message)."""
        with self.mu:
            words = S.VIEW_ONLY_WORDS
            if self.role == "viewer":
                return {"reason": "viewer", "message": words["viewer"]}
            fv = self.format_version
            newer = isinstance(fv, int) and not isinstance(fv, bool) and fv > self._format_now()
            if newer or getattr(self.doc, "newer_format", None):
                return {"reason": "newer_format", "message": words["newer_format"]}
            if self.foreign:
                return {"reason": "held", "message": words["held"]}
            if self.read_only:
                why = str(self.read_only_reason or f"the collaboration server lets you only look at this {self.NOUN}")
                return {"reason": "read_only", "message": f"View only: {why.rstrip('.')}."}
            return None

    def _partly(self) -> bool:
        """Whether something the document shows is not on this computer (an assembly's states: asmdoc)."""
        return False

    def sync_status(self) -> dict:
        """The part's sync state (syncstate.py): {"sync_state" (the words), "sync_issues", "pending", "online"}."""
        with self.mu:
            pending = self.engine.pending_count if self.engine is not None else 0
            online = self.online
            issues = syncstate.issue_count(self.server, self.doc_id, client=self)
            words = syncstate.word(out_of_date=self.diverged, issues=issues, view_only=self.view_only() is not None,
                                   online=online, pending=pending, partly=self._partly())
            return {"sync_state": words, "sync_issues": issues, "pending": pending, "online": online}

    def status(self) -> dict:
        with self.mu:
            eng = self.engine
            sync = self.sync_status()
            pending, online = sync["pending"], sync["online"]
            seq = self.seq
            held = pending if self.read_only or self.held_reason else 0
            view_only = self.view_only()
            try:  # (the engine's: an entry whose inverse still applies, whatever came in since)
                can_undo = bool(eng is not None and eng.can_undo) and view_only is None
                can_redo = bool(eng is not None and eng.can_redo) and view_only is None
            except EngineStopped:
                can_undo = can_redo = False
            if self.closed:
                summary = "Closed"
            elif self.held_reason is not None:
                summary = f"Held: {_n(pending)} not sent (the server refused an imported body)"
            elif self.read_only and held:
                summary = f"Read only: {_n(held)} held"
            elif self.read_only:
                summary = "Read only"
            elif self.transfer is not None and self.transfer[0] == "downloading":
                summary = "Downloading imported bodies"
            elif self.transfer is not None and pending:
                summary = f"Uploading imported bodies: {_n(pending)} waiting"
            elif not online and pending:
                summary = f"Offline: {_n(pending)} waiting"
            elif not online:
                summary = "Offline"
            elif pending:
                summary = f"Sending {_n(pending)}"
            else:
                summary = "Up to date"
            me = self.you.get("client_id")
            return {
                "document_id": self.doc_id, "kind": self.KIND, "document": self.part_name(),
                "cloud_name": self.cloud_name,
                "project_id": self.project_id, "server": self.server, "state": self.state, "error": self.error,
                "online": online, "connected": online, "seq": seq, "role": self.role, "read_only": self.read_only,
                "read_only_reason": self.read_only_reason, "view_only": view_only, "you": dict(self.you),
                "pending": pending, "held": held,
                "summary": summary, "up_to_date": online and not pending and not self.inbox,
                "sync_state": sync["sync_state"], "sync_issues": sync["sync_issues"], "out_of_date": self.diverged,
                "offline_store": self.store is not None, "store_note": self.store_note,
                "held_reason": self.held_reason,
                "transfer": self.transfer[0] if self.transfer else None,
                "transfer_error": self.transfer[1] if self.transfer else None,
                "can_undo": can_undo, "can_redo": can_redo,
                "peers": [{**p, "you": p.get("client_id") == me} for p in self.peers.values()],
                "locks": {k: {**v, "mine": v.get("client_id") == me, "target": self.lock_target(k)}
                          for k, v in self.locks.items()},
                "broken": dict(self.broken),
                "conflicts": list(self.conflicts), "notices": list(self.notices), "recent": list(self.recent[-20:]),
                "versions": list(self.versions),
            }

    def close(self) -> None:
        """Stop syncing. The open part stays, as a local copy; the store keeps what waits for the server. A part of a
        newer format stays view only as that local copy (session.view_only), keeping the content as the server had
        it for Save a copy (this version's reading of it is never written under the newer version). That content is a
        full copy of the part, held in memory while the part stays open: the server may be out of reach by the time
        a copy is saved. If it cannot be read now (an imported body not readable), Save a copy tries again then."""
        with self._close_mu:
            if self.closed:  # (a second caller waits for the first to have let the store go: `wait_closed`)
                first = False
            else:
                first, self.closed, self._closer = True, True, threading.current_thread()
        if not first:
            self.wait_closed()
            return
        try:
            self._close()
        finally:
            self._close_done.set()

    def wait_closed(self, timeout: float = CLOSE_WAIT) -> bool:
        """Wait (at most `timeout` seconds) for a close in progress on another thread to have let the store go, so a
        new client, or an edit of the store's meta, can take it. True at once when no close has begun, on the closing
        thread itself, or after an open that failed (`_abort`). Nothing in close takes the command lock, so a caller
        holding it never deadlocks; the timeout bounds the wait anyway (then the store may still be held)."""
        with self._close_mu:
            if not self.closed or self._closer is threading.current_thread():
                return True
        return self._close_done.wait(timeout)

    def _close(self) -> None:
        doc = self.doc
        newer = self._newer() or getattr(doc, "newer_format", None)
        if doc is not None and getattr(doc, "_collab", None) is self and newer:
            try:
                doc.newer_source = self.original_content()
            except Exception:  # noqa: BLE001 - not readable now: Save a copy tries again, else refuses (never guesses)
                log.exception("could not keep the content of %s", self.doc_id)
                doc.newer_source = None
            doc.view_only = {"reason": "newer_format", "message": S.VIEW_ONLY_WORDS["newer_format"]}
        if self.network is not None:
            try:
                self.network.detach(self.doc_id, self)
            except Exception:  # noqa: BLE001
                log.exception("detach of %s failed", self.doc_id)
        with self._wmu:  # (no flush writes between the last snapshot and the store going: it may be a new client's)
            with self.mu:  # (a flush took its snapshot and waits for `_wmu`: it will find no store, so write a newer one)
                if self._wticket > self._wdone:
                    self._answers_dirty = True
            self._flush_answers()  # (on disk before the store goes; an open assembly is told, as after a pump)
            with self.cond:
                if self.store is not None:
                    self._snapshot()
                    self.store.close()
                    self.store = None
                self.state = "closed"
                self.cond.notify_all()
        if self.blobs is not None:
            self.blobs.close()  # (a temporary folder goes; the store's stays)
        if self.doc is not None and getattr(self.doc, "_collab", None) is self:
            if isinstance(self.doc, PartDocument):
                self.doc.follow_files_again()
            self.doc._collab = None
        if CLIENTS.get(self.doc_id) is self:
            del CLIENTS[self.doc_id]
        if not CLIENTS:
            S.remove_command_hook(HOOK)
        for other in list(CLIENTS.values()):  # (an open assembly whose components follow this part lets them go)
            told = getattr(other, "part_closed", None)
            if told is not None:
                try:
                    told(self.doc_id)
                except Exception:  # noqa: BLE001 - the others are told anyway
                    log.exception("could not tell %s that %s was closed", other.doc_id, self.doc_id)
        changed()


class Hook:
    """Turns each outermost mutating command into one change per cloud part it changed (session.COMMAND_HOOKS),
    and sends undo / redo on a cloud part to the engine. Never waits for the server."""

    SKIP = {"undo", "redo"}

    def before(self, name: str, arguments):
        if name in self.SKIP or name.startswith("collab_"):
            return None
        cs = [c for c in list(CLIENTS.values()) if not c.closed and c._shown_here()]
        counted: list = []  # (the clients this call added to `busy`: taken back if it fails, so none stays busy)
        try:
            for c in cs:
                c.busy += 1
                counted.append(c)
                try:
                    c._catch_up()  # (a diverged part: brought up to date before the command edits it)
                    c._prime()
                except Exception:  # noqa: BLE001 - reads then name every feature: a change still goes out
                    log.exception("could not note the features of %s", c.doc_id)
                    c._feature_json = {}
            if not cs:
                return None
            mint = None  # (the active part still uses a kept client id: the ids this command makes carry it)
            active = client_for(S.APP.documents.get(S.APP.active)) if S.APP.active else None
            if active is not None and active.mint is not None and active in cs:
                mint = ids.minting(active.engine.client_id.partition(".")[0], active.mint)
                mint.__enter__()
        except BaseException:
            for c in counted:
                c.busy = max(0, c.busy - 1)
            APPLIER.poke()
            raise
        return cs, name, mint

    def after(self, token, ok: bool) -> None:
        if token is None:
            return
        cs, name, mint = token
        first: Exception | None = None
        try:
            if mint is not None:
                mint.__exit__(None, None, None)
        finally:  # (every client's command is recorded and its `busy` taken back, whatever the minting did)
            for c in cs:
                try:
                    c._after_command(name, ok)
                except DocumentError as exc:
                    first = first or exc
                except Exception as exc:  # noqa: BLE001 - never leave an edit on screen that is not on its way
                    log.exception("could not record a change to %s", c.doc_id)
                    first = first or DocumentError(f"the change could not be recorded for the collaboration server "
                                                   f"({type(exc).__name__}: {exc})")
                finally:
                    c.busy = max(0, c.busy - 1)
            APPLIER.poke()
        if first is not None and ok:
            raise first

    def redirect(self, name: str, doc):
        c = client_for(doc)
        if c is None or name not in self.SKIP:
            return None
        return c.undo_redo(name)


HOOK = Hook()


class _Applier:
    """One thread for every cloud part: woken when frames arrive or a command ends."""

    def __init__(self):
        self.wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._mu = threading.Lock()

    def start(self) -> None:
        with self._mu:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="openswx-collab-applier", daemon=True)
                self._thread.start()

    def poke(self) -> None:
        self.wake.set()

    def _run(self) -> None:
        again = False
        while True:
            self.wake.wait(0.05 if again else 1.0)
            self.wake.clear()
            again = False
            for c in list(CLIENTS.values()):
                try:
                    again = c.pump(wait=0.2) or again
                    if not again:
                        c.idle_snapshot()
                except Exception:  # noqa: BLE001 - keep applying for the other parts
                    log.exception("the applier failed on %s", c.doc_id)


APPLIER = _Applier()


OWNED: dict[str, set[tuple[str, str]]] = {}  # owner (a browser page's id) -> {(cloud document id, lock path key)}
_OWNED_MU = threading.Lock()


def own(owner: str, document_id: str, paths) -> None:
    with _OWNED_MU:
        OWNED.setdefault(owner, set()).update((document_id, _key(p)) for p in paths)


def disown(owner: str, document_id: str, paths) -> None:
    with _OWNED_MU:
        held = OWNED.get(owner)
        if held is not None:
            held.difference_update((document_id, _key(p)) for p in paths)
            if not held:
                del OWNED[owner]


def release_owner(owner: str) -> int:
    """Free every lock `owner` still holds (its page closed or crashed). Returns how many."""
    with _OWNED_MU:
        held = OWNED.pop(owner, set())
    for document_id, key in held:
        c = CLIENTS.get(document_id)
        if c is not None and not c.closed:
            c.unlock([key.split("/")])
    return len(held)


def status() -> dict:
    """Everything a screen needs about collaboration, without taking the command lock."""
    return {"revision": REVISION[0], "documents": [c.status() for c in list(CLIENTS.values())]}
