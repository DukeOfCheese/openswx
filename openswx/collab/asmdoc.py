"""The client of one cloud assembly on protocol 2: `DocClient` (doc.py) with the assembly's own hooks.

A cloud assembly's content holds, for each component, a `ref` (the state of a part or subassembly it is pinned to)
instead of a copy of the part. Opening one:

1. its own content comes from the store or the welcome, as for a part (doc.py);
2. with the command lock let go, the pinned tree of `live()` is resolved (resolve.py): every state it pins, read
   from the state cache (states.py) or fetched into it, never under the lock (`status()["loading"]` while it runs);
3. under the lock, `_fill` shows it: the content with each component's state filled in (`asmform.fill`), loaded
   without solving (positions as given), each distinct state's document made once and kept across loads.

Remote changes are shown as given: the open assembly is loaded again from `live()` (states from memory or the
cache, never the network), positions as they came, nothing solved, no pattern instance made again, so the next diff
sends nothing back. Only a local command solves, and its change carries what that solve moved.

Edit Part in context on a component (commands/assembly.py, commands_collab.edit_cloud_in_context) opens its part's cloud
document; every component pinned to the same state follows the open part (its local `link`, never written: the
cloud form has none) until it is re-pinned. Returning re-pins them, as one change, to the state the server gave this
user's last part change made in context; while those changes wait for their answer, a pending re-pin (`repins`, kept
in the store's meta) is made once the part's client reports them accepted (`part_answered`, then the applier), or
when the assembly opens again: never under the network, never moving a pin back.

A state that cannot be had is a placeholder ("no_access": 404 or past a limit; "not_here": not on this computer).
The tree's expansion is bounded too (`MAX_EXPANDED`): states are shared, so a few hundred of them can describe an
assembly of astronomically many instances; past the bound the rest are placeholders.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any

from openswx import session as S
from openswx.collab import asmform
from openswx.collab import doc as D
from openswx.collab import resolve as R
from openswx.collab import states as ST
from openswx.collab import updates
from openswx.core.assembly import FORMAT as ASM_FORMAT
from openswx.core.assembly import AssemblyDocument
from openswx.core.document import DocumentError
from openswx.exchange import migrate
from openswx.system import jobs, shares

log = logging.getLogger("openswx.collab")

LISTS = ("components", "mates", "features")  # the keyed lists of an assembly
# Components shown in the whole expanded tree (an instance inside a subassembly counts once per instance of that
# subassembly). Each is a transformed copy of a body in the view, the mass properties and the BOM; a hundred thousand
# is beyond what anyone assembles by hand (a large machine is tens of thousands) and still loads in seconds, while
# shared states would otherwise let 16 levels of 10 components describe 10**16 of them.
MAX_EXPANDED = 100_000
SEED_TYPES = ("linear", "circular", "mirror")  # assembly features whose `seeds` name components
MAX_REPINS = 100  # pending re-pins kept per assembly (the oldest goes first)
# components the pending re-pins of an assembly name in all (no more than it can show: the oldest re-pins go first)
MAX_REPIN_COMPONENTS = MAX_EXPANDED
ID_MAX = 200  # characters of a component id in a pending re-pin
# changes a pending re-pin still waits for: the newest. Answers come in the order the changes were made, so those
# before them are answered first; a refused one rolls back the ones that depend on it with it, and those are waited for.
# The part is told to keep their answers (`watch_changes`: past its window of doc.ANSWERS_KEPT, in its meta too), so no
# burst of later answers, with the assembly open or closed, leaves a re-pin waiting for an answer no longer kept.
WAITS_KEPT = 100
# fetches of one state a frame waits for per connection (a network failure or a 5xx, with the network's back-off
# between them); then the frame goes on with a "not_here" placeholder, and the next welcome (`_refetch`) tries again
STATE_TRIES = 5

_TRIMMED: set[str] = set()  # servers whose state cache was trimmed since this process started
_TRIM_MU = threading.Lock()


def fetch_for(server: str, cache: ST.StateCache):
    """How the client fetches a state it lacks (tests put a fake here)."""
    return R.http_fetch(server, cache)


# ------------------------------------------------------------------------------------------- the expansion bound


def _size(part, memo: dict) -> int:
    """Components in the expanded tree below a filled state (placeholders not counted); shared states once."""
    comps = part.get("components") if isinstance(part, dict) else None
    if not isinstance(comps, list):
        return 0
    key = id(part)
    if key not in memo:
        memo[key] = sum(1 + _size(c.get("part"), memo) for c in comps
                        if isinstance(c, dict) and "~placeholder" not in c)
    return memo[key]


def bound_expansion(content: dict, limit: int | None = None) -> dict:
    """`content` (filled by `asmform.fill`) with at most `limit` (MAX_EXPANDED) components in its expanded tree: in
    order, components that fit are kept; a subassembly that does not fit is kept as far as it fits (a copy: the
    states are shared); the rest become "no_access" placeholders. The same object when it fits."""
    limit = MAX_EXPANDED if limit is None else limit
    memo: dict = {}
    if _size(content, memo) <= limit:
        return content
    return _cut(content, limit, memo, asmform.placeholder_part())[0]


def _cut(cont: dict, budget: int, memo: dict, placeholder: dict) -> tuple[dict, int]:
    out, used = [], 0
    for c in cont.get("components") or []:
        if not isinstance(c, dict) or "~placeholder" in c:
            out.append(c)
            continue
        below = _size(c.get("part"), memo)
        if used + 1 + below <= budget:
            out.append(c)
            used += 1 + below
        elif used < budget and below:  # (a subassembly: as much of it as fits)
            sub, n = _cut(c["part"], budget - used - 1, memo, placeholder)
            out.append({**c, "part": sub})
            used += 1 + n
        else:
            out.append({**c, "part": dict(placeholder), "~placeholder": "no_access"})  # (each its own object)
    return {**cont, "components": out}, used


def read_repins(v) -> list[dict]:
    """The pending re-pins in a store's meta (hostile input: written by this program, but read back after a restart):
    each {"components": [component ids], "document", "from_seq", "waits": [change ids not answered yet], "seq"?: the
    highest seq the server gave those already accepted, "refused"?: true}, rebuilt from those fields; an entry of
    another shape is left out, and at most the last MAX_REPINS, naming at most MAX_REPIN_COMPONENTS, are kept (the
    limits `add_repin` keeps to)."""
    if not isinstance(v, list):
        return []
    out = []
    for rp in v[-MAX_REPINS:]:
        if not isinstance(rp, dict):
            continue
        comps, doc, seq, waits = rp.get("components"), rp.get("document"), rp.get("from_seq"), rp.get("waits")
        got, refused = rp.get("seq"), rp.get("refused", False)
        if not (isinstance(comps, list) and 0 < len(comps) <= MAX_REPIN_COMPONENTS
                and all(isinstance(x, str) and 0 < len(x) <= ID_MAX for x in comps)):
            continue
        if not (isinstance(doc, str) and asmform.valid_ref({"document": doc, "seq": 0}) and D._seq_ok(seq)):
            continue
        if not (isinstance(waits, list) and len(waits) <= WAITS_KEPT and all(D._change_id(x) for x in waits)):
            continue
        if not (got is None or D._seq_ok(got)) or not isinstance(refused, bool) or not waits and got is None:
            continue
        out.append({"components": list(dict.fromkeys(comps)), "document": doc, "from_seq": seq,
                    "waits": list(dict.fromkeys(waits)), **({"seq": got} if got is not None else {}),
                    **({"refused": True} if refused else {})})
    return _within(out)


def _within(repins: list[dict]) -> list[dict]:
    """The newest of `repins` that fit MAX_REPINS and MAX_REPIN_COMPONENTS (the oldest go first)."""
    out, n = [], 0
    for rp in reversed(repins[-MAX_REPINS:]):
        n += len(rp["components"])
        if n > MAX_REPIN_COMPONENTS:
            break
        out.append(rp)
    return out[::-1]


def merge_repin(repins: list[dict], new: dict) -> list[dict]:
    """`repins` with `new` added: merged into the one of the same part and pin (its components and waits joined, the
    later state wins), which then goes last (the newest is kept the longest); else `new` goes last. Within the limits
    (`_within`). Neither `repins` nor its entries are changed."""
    same = next((x for x in repins if x["document"] == new["document"] and x["from_seq"] == new["from_seq"]), None)
    if same is None:
        return _within([*repins, new])
    merged = dict(same)
    merged["components"] = list(dict.fromkeys(same["components"] + new["components"]))[:MAX_REPIN_COMPONENTS]
    merged["waits"] = list(dict.fromkeys(same["waits"] + new["waits"]))[-WAITS_KEPT:]
    if new.get("seq") is not None and (same.get("seq") is None or new["seq"] > same["seq"]):
        merged["seq"] = new["seq"]
    if new.get("refused"):
        merged["refused"] = True
    return _within([x for x in repins if x is not same] + [merged])


def _new_repin(rp: dict) -> dict:
    """A re-pin as `add_repin` takes it, rebuilt from its four fields and bounded."""
    return {"components": list(dict.fromkeys(rp["components"]))[:MAX_REPIN_COMPONENTS], "document": rp["document"],
            "from_seq": rp["from_seq"], "waits": list(dict.fromkeys(rp["waits"]))[-WAITS_KEPT:]}  # (the newest)


def add_repin_to_store(host: str, assembly: str, rp: dict) -> bool:
    """A re-pin ({components, document, from_seq, waits}) added to the pending re-pins in the store of assembly
    `assembly`, which is not open here (merge_repin: it is made when the assembly opens again). False, and nothing
    written, when `rp` is not a re-pin `read_repins` would keep, or the store cannot be taken (open in another window)
    or has no meta, or cannot be written; never raises for a damaged store. A close of the assembly in progress on
    another thread is waited for first (doc.DocClient.wait_closed)."""
    try:
        new = _new_repin(rp)
    except (KeyError, TypeError):
        return False
    if not read_repins([new]):
        return False
    closing = D.CLIENTS.get(assembly)
    if closing is not None and closing.closed:  # (its close, on another thread, has not let the store go yet)
        closing.wait_closed()
    from openswx.collab.store import DocStore
    return DocStore.edit_meta_of(host, assembly, lambda meta: {
        "repins": merge_repin(read_repins(meta.get("repins")), new)})


def fold(rp: dict, answers: tuple[dict, list, dict]) -> bool:
    """Take `answers` (doc.read_answers: accepted, refused, replaced) into the pending re-pin `rp`, in place: an
    accepted change leaves its waits (its seq kept when higher), a change made again is waited for under its new id,
    a refused one marks the re-pin refused, and one rolled back with nothing left to make again (a missing_blob
    re-send: replaced by "") leaves its waits without a seq. Answers come in the order the
    changes were made, so a wait older than one answered was answered too: when its answer is no longer kept (the part
    keeps doc.ANSWERS_KEPT), it leaves the waits as well (never waited for forever). A change made again is sent after
    the others, so its new id goes to the end of the waits (where a later fold keeps it until its own answer) and is
    never taken as answered that way. True when `rp` changed."""
    accepted, refused, replaced = answers
    gone = set(refused)
    keep: list[tuple[int, str, bool]] = []  # (position, id waited for, made again)
    last = -1  # (the position of the newest wait answered)
    changed = False
    for i, w in enumerate(rp["waits"]):
        now = w
        for _ in range(16):  # (made again, perhaps more than once: a bounded walk, never a loop)
            if now not in replaced:
                break
            now = replaced[now]
        if now in gone:
            rp["refused"] = changed = True
            last = i
        elif now == "":  # (made again after missing_blob with nothing left to make: answered, refused by no one)
            changed = True
            last = i
        elif now in accepted:
            if rp.get("seq") is None or accepted[now] > rp["seq"]:
                rp["seq"] = accepted[now]
            changed = True
            last = i
        else:
            keep.append((i, now, now != w))
            changed = changed or now != w
    left = [now for i, now, again in keep if not again and i > last] + [now for _, now, again in keep if again]
    changed = changed or len(left) != len(keep)
    rp["waits"] = list(dict.fromkeys(left))[-WAITS_KEPT:]
    return changed


def judge(rp: dict, answers: tuple[dict, list, dict]) -> tuple[str, int | None, int]:
    """What `answers` say of the pending re-pin `rp` (left as it is): ("refused", None, 0); ("waiting", None, how many
    changes still wait for their answer); or ("accepted", the seq to pin to, 0), the seq None when every change was
    answered and none made a state (nothing left to re-pin)."""
    probe = {"waits": list(rp["waits"]), **{k: rp[k] for k in ("seq", "refused") if k in rp}}
    fold(probe, answers)
    if probe.get("refused"):
        return "refused", None, 0
    if probe["waits"]:
        return "waiting", None, len(probe["waits"])
    return "accepted", probe.get("seq"), 0


def _last_seq(msg: dict):
    """The highest `seq` of the changes in `msg` (a welcome's catch-up), or None."""
    seqs = [c.get("seq") for c in msg.get("changes") or [] if isinstance(c, dict)]
    seqs = [x for x in seqs if isinstance(x, int) and not isinstance(x, bool)]
    return max(seqs) if seqs else None


def _item_strings(d: dict) -> dict[tuple[str, str], str]:
    """Each component, mate and assembly feature as JSON, by (list, id)."""
    out = {}
    for name in LISTS:
        items = d.get(name)
        for x in items if isinstance(items, list) else ():
            if isinstance(x, dict) and isinstance(x.get("id"), str):
                out[(name, x["id"])] = json.dumps(x, sort_keys=True, default=str)
    return out


class AsmClient(D.DocClient):
    """One open cloud assembly. Made by `DocClient.open` for a document whose kind is "assembly"."""

    KIND = "assembly"
    NOUN = "assembly"
    KEYED = LISTS
    FORMAT = ASM_FORMAT

    def __init__(self, server: str, doc_id: str, meta: dict, network=None):
        super().__init__(server, doc_id, meta, network)
        self.cache = ST.cache_for(self.host)
        self.resolved: R.Resolved | None = None  # (the last resolve; its `states`: those of the tree as shown)
        self.loading: dict | None = None  # {"done", "total"} while the tree is resolved
        self.tree: list[list] | None = None  # every [document, seq] of the tree shown (kept in the cache)
        self.deleted: set[str] = set()  # documents deleted but pinned: shown from the cache, marked
        self.not_here: set = set()  # (document, seq) of the states shown as "not_here" placeholders
        self.newer_parts = False  # a part shown (anywhere in the tree) was made with a newer openswx
        self.gone: dict[tuple, str] = {}  # (document, seq) the server said 404 for while a frame was fetched for
        self._fresh: R.Resolved | None = None  # a resolve made off the lock, adopted by the next `_show`
        self._refetch_mu = threading.Lock()
        self._refetch_again = False  # a welcome came while a refetch ran: run it once more afterwards
        self._refetch_thread: threading.Thread | None = None
        self._refetching = False  # a thread is fetching the states a reconnect found missing
        self.references: dict | None = None  # the last update check: {"time", "rows"} (updates.py)
        self._pins: frozenset | None = None  # (component id, pin) as last shown or recorded (`_pins_moved`)
        # (network thread) component id -> (seq of the frame, (document, seq)): the pin a frame fetched for sets,
        # used for the field-by-field pins of the frames after it until the engine has applied it
        self._net_pins: dict[str, tuple[int, tuple]] = {}
        # (network thread) (document, seq) -> fetches of it a frame waited for on this connection (STATE_TRIES)
        self._state_tries: dict[tuple, int] = {}
        self.repins: list[dict] = []  # pending re-pins (read_repins), oldest first; kept in the store's meta
        self._repins_due = False  # (a part answered, a state came, or the assembly opened: the applier makes them)
        self._repin_thread: threading.Thread | None = None  # (fetches a re-pin's state off the lock, for the applier)
        self._repin_tried: set = set()  # (states that thread fetched once: not again until the next welcome)
        self._repin_gone: set = set()  # (states of re-pins the server answered 404 for: the re-pin is dropped)
        self._answers_mu = threading.Lock()
        # (answers part clients handed over, joined per part, only those the re-pins wait for: `_take_answers`)
        self._answers_in: dict[str, tuple[dict, list, dict]] = {}
        self._watched: dict[str, set] = {}  # (part -> the change ids its part client was told the re-pins wait for)
        self._follow_due = False  # (a part the components follow was closed: the applier points them away from it)

    # ------------------------------------------------------------------------------------------- opening

    def _format_now(self) -> int:
        return migrate.CURRENT[self.FORMAT]

    def _new_doc(self) -> AssemblyDocument:
        return AssemblyDocument(self.meta.get("name") or "Assembly")

    def _ready(self) -> None:
        """Resolve the pinned tree of `live()` with the command lock let go (inside another command it cannot be:
        then only what is on this computer is shown)."""
        updates.load_kept(self)  # (the last update check, for offline: a check after the welcome replaces it)
        updates.CHECKER.add(self)
        if self.store is not None:
            self.repins = read_repins((self.store.read_meta() or {}).get("repins"))
            self._repins_due = bool(self.repins)  # (made by the first pump once the assembly is shown)
            self._watched = self._waited()
        with self.mu:
            live = self.engine.live()
        with S.unlocked():
            if S.lock_held():
                log.warning("opening %s inside another command: its parts come from this computer only", self.doc_id)
                return
            self._first_trim()
            self._resolve(asmform.refs_of(live))
            if self.repins:
                self._fetch_repin_states([k for _, k in self._ready_repins()])

    def _first_trim(self) -> None:
        """The first assembly of a server opened in this process trims its state cache to the setting, keeping what
        the assemblies on this computer use."""
        with _TRIM_MU:
            if self.host in _TRIMMED:
                return
            _TRIMMED.add(self.host)
        try:
            ST.trim_to_setting(self.cache)
        except (OSError, ValueError):
            log.warning("could not trim the state cache of %s", self.host, exc_info=True)

    def _resolve(self, refs: list, adopt: bool = True) -> R.Resolved | None:
        """Resolve the tree under `refs` into the cache (never under the command lock: resolve refuses). A resolve
        that adds more than resolve.TRIM_AFTER trims the cache to the setting, keeping kept_states and this tree.
        `adopt=False`: the result is returned, not made the shown one, and the tree is not written (a thread other
        than the applier's: the applier shows and records it). `loading` shows the progress either way."""
        self.loading = {"done": 0, "total": len(refs)}
        D.changed()

        def progress(done: int, total: int) -> None:
            if self._stop_check is not None:  # (while it opens: a cancelled job stops it between two levels)
                self._stop_check()
            self.loading = {"done": done, "total": total}
            D.changed()

        try:
            fetch = fetch_for(self.server, self.cache)
            if not adopt:
                inner = fetch

                def fetch(doc: str, seq: int):  # (a thread of ours that is not the applier's stops at close)
                    if self.closed:
                        raise ST.Offline("the assembly was closed")
                    return inner(doc, seq)

            res = R.resolve(refs, self.cache, fetch, keep_deleted=frozenset(self.deleted), on_progress=progress)
        except jobs.Cancelled:
            raise
        except Exception:  # noqa: BLE001 - what the cache has is shown; the rest are placeholders
            log.exception("could not resolve the parts of %s", self.doc_id)
            res = None
        finally:
            self.loading = None
            D.changed()
        if res is not None and adopt:
            self.resolved = res
            self._set_tree([list(k) for k in res.states] + [list(k) for k in res.missing])
        return res

    def _set_tree(self, pairs: list) -> None:
        """Keep the tree (every [document, seq]) where states.kept_states reads it: here and in the store's meta."""
        tree = sorted({(d, s) for d, s in pairs if isinstance(d, str) and isinstance(s, int)})
        tree = [list(k) for k in tree]
        if tree == self.tree:
            return
        self.tree = tree
        self.meta["tree"] = tree
        if self.store is not None:
            try:
                self.store.write_meta(tree=tree)
            except OSError:
                log.exception("could not write the tree of %s", self.doc_id)

    def _write_meta(self) -> None:
        super()._write_meta()
        if self.store is not None:
            try:
                self.store.write_meta(kind=self.KIND, **({"tree": self.tree} if self.tree is not None else {}))
            except OSError:
                log.exception("could not write the store meta of %s", self.doc_id)

    # ------------------------------------------------------------------------------------------- showing

    def _content(self) -> dict:
        return D.plain(self.blobs.externalize(self.doc.to_dict(cloud=True), full=True))

    def _show(self, target: dict) -> None:
        """Load `target` with each component's pinned state filled in, positions as given (no solve), the mate
        status evaluated at them. States come from memory or the cache (never the network: this runs under the
        lock); each distinct state's document is made once and reused by the next load while its state is pinned."""
        doc = self.doc
        fresh, self._fresh = self._fresh, None
        if fresh is not None:  # (resolved off the lock after a reconnect)
            self.resolved = fresh
        known = self.resolved.states if self.resolved is not None else {}
        missing = {**self.gone, **(self.resolved.missing if self.resolved is not None else {})}
        used: dict = {}
        asked: list = []

        def state(d: str, s: int):
            key = (d, s)
            asked.append(key)
            got = known.get(key)
            if got is None:
                got = self.cache.get(d, s)
            if got is not None:
                used[key] = got
            return got

        not_here: set = set()

        def why(d: str, s: int) -> str:
            reason = missing.get((d, s), "not_here")
            if reason == "not_here":
                not_here.add((d, s))
            return reason

        filled = bound_expansion(asmform.fill(target, state, why))
        if self.deleted:
            filled = {**filled, "components": [
                {**c, "~deleted": True} if isinstance(c, dict) and "~placeholder" not in c
                and isinstance(c.get("ref"), dict) and c["ref"].get("document") in self.deleted else c
                for c in filled.get("components") or []]}
        doc.newer_format = migrate.newer(target, self.FORMAT)  # (a newer format: shown as it is, view only)
        self._load(doc, filled)
        if self.resolved is None:
            self.resolved = R.Resolved()
        self.resolved.states = used  # (only the states the tree shows stay in memory)
        self.not_here = not_here
        self.newer_parts = doc.has_newer_parts()  # (once per load, not at every status)
        self._set_tree(asked)
        self._pins_moved()
        self.follow()

    # ------------------------------------------------------------------------------- states a frame pins

    def prefetch_states(self, msg: dict) -> None:
        """Network thread, never under `APP.lock`, before a server message reaches the applier: fetch the states that
        its changes pin, whole or field by field (and what they pin), that are not in the cache, so the applier shows
        them from the cache. Only changes are looked at (a `change`, and the catch-up `changes` of a welcome): a
        welcome's whole `content` goes to the applier at once, and the open or reconnect resolves its tree off the
        lock, with progress (`_ready`, `_refetch`). A 404 is remembered (a "no_access" placeholder, not an error); an
        unreachable server raises `TransferError(final=False)` (the network tries again and tells the user it is
        downloading), at most STATE_TRIES fetches of a state per connection: then, as at once for an answer that can
        never be used, the frame goes on and the state is a "not_here" placeholder until the next welcome."""
        from openswx.collab.blobs import TransferError
        kind = msg.get("t") if isinstance(msg, dict) else None
        if kind == "welcome":
            changes = msg.get("changes")
            if not isinstance(changes, list) or not changes:
                return
            msg = {"changes": changes}
        elif kind not in ("change", "change.revert.result", None):  # (a revert's ops: the reverting client's own)
            return
        now: dict[str, asmform.Ref] | None = None
        live_seq = 0

        def current(cid: str):  # (the pin a component has before this frame)
            nonlocal now, live_seq
            if now is None:
                with self.mu:
                    live = self.engine.live() if self.engine is not None else {}
                    live_seq = self.engine.seq if self.engine is not None else 0
                comps = live.get("components") if isinstance(live, dict) else None
                now = {}
                for c in comps if isinstance(comps, list) else ():
                    if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("ref"), dict):
                        now[c["id"]] = (c["ref"].get("document"), c["ref"].get("seq"))
            seen = self._net_pins.get(cid)
            if seen is not None and seen[0] > live_seq:  # (set by a frame fetched for but not shown yet)
                return seen[1]
            return now.get(cid)

        after: dict = {}
        found = dict.fromkeys([*asmform.refs_in(msg), *asmform.field_pins(msg, current, after)])
        frame_seq = _last_seq(msg) if kind == "welcome" or kind is None else msg.get("seq")
        if isinstance(frame_seq, int) and not isinstance(frame_seq, bool):
            with self.mu:
                shown = self.engine.seq if self.engine is not None else 0
            for cid in [k for k, v in self._net_pins.items() if v[0] <= shown]:
                del self._net_pins[cid]  # (shown by now: the component's own pin is used)
            for cid, pin in after.items():
                if cid in self._net_pins or len(self._net_pins) < asmform.MAX_STATES:
                    self._net_pins[cid] = (frame_seq, pin)
        tries = self._state_tries
        refs = [r for r in list(found)[:asmform.MAX_STATES]
                if not self.cache.has(*r) and tries.get(r, 0) < STATE_TRIES]
        if not refs:
            return
        fetch = fetch_for(self.server, self.cache)
        sure: set = set()  # (what the server answered 404 for: the nesting and count cut-offs are not 404s)

        def watched(doc: str, seq: int):
            if tries.get((doc, seq), 0) >= STATE_TRIES:  # (a state below one fetched: tried enough on this connection)
                raise ST.Offline("tried enough on this connection")
            try:
                return fetch(doc, seq)
            except ST.Gone:
                sure.add((doc, seq))
                raise

        res = R.resolve(refs, self.cache, watched, keep_deleted=frozenset(self.deleted))
        for key, why in res.missing.items():
            if why == "no_access" and key in sure and len(self.gone) < asmform.MAX_STATES:
                self.gone[key] = why
        for key in res.states:
            tries.pop(key, None)  # (kept now: its count goes, leaving room for others)
        again = False
        for key, why in res.missing.items():
            if why != "not_here" or tries.get(key, 0) >= STATE_TRIES:
                continue
            if key not in tries and len(tries) >= asmform.MAX_STATES:
                continue  # (no room to count it: given up, as after its last try; never tried again without bound)
            tries[key] = STATE_TRIES if key in res.unusable else tries.get(key, 0) + 1
            again = again or tries[key] < STATE_TRIES
        if again:
            raise TransferError("could not download a part this assembly uses")
        if any(why == "not_here" for why in res.missing.values()):
            log.warning("could not download a part %s uses: shown as not on this computer", self.doc_id)

    def hello(self, token: str, app: str = "openswx") -> bytes:
        """A new connection (network thread): the states a frame waited for are tried again on it."""
        self._state_tries = {}
        return super().hello(token, app)

    def _after_receive(self, out: dict) -> tuple[bool, bool | None]:
        result = super()._after_receive(out)
        if self.repins and any(ev.get("kind") == "welcome" for ev in out["events"]):
            self._repin_tried.clear()  # (back online: a state that could not be fetched is tried again)
            with self._answers_mu:
                self._repin_gone.clear()
            self._repins_due = True
        if self.not_here and not self.closed and any(ev.get("kind") == "welcome" for ev in out["events"]):
            with self._refetch_mu:
                if self._refetching:
                    self._refetch_again = True  # (the connection is back again: once more afterwards)
                else:
                    self._refetching = True  # (the connection is back: fetch what was missing, then show it)
                    self._refetch_thread = threading.Thread(target=self._refetch, name="openswx-collab-states",
                                                            daemon=True)
                    self._refetch_thread.start()
        return result

    def _refetch(self) -> None:
        """Off the command lock: resolve the tree of `live()` again, fetching what is still missing, and hand the
        result to the applier (nothing shown or recorded from here) when a state that was "not here" came."""
        while not self.closed:
            try:
                with self.mu:
                    live = self.engine.live()
                res = self._resolve(asmform.refs_of(live), adopt=False)
                if self.closed:
                    break  # (closed meanwhile: nothing of this thread's touches the client or the globals)
                if res is not None and any(k in res.states for k in list(self.not_here)):
                    self._fresh = res
                    self._reload_due = True
                    D.APPLIER.poke()
            except Exception:  # noqa: BLE001 - the placeholders stay; the next reconnect tries again
                log.exception("could not fetch the missing parts of %s", self.doc_id)
            with self._refetch_mu:
                if not (self._refetch_again and self.not_here and not self.closed):
                    break
                self._refetch_again = False
        with self._refetch_mu:
            self._refetch_again = self._refetching = False

    def close(self) -> None:
        """Stop syncing (doc.py), and let the thread that fetches missing states go: it stops fetching and is waited
        for a little (a bounded join: it never blocks the close for long). The update checker forgets the assembly
        (a check of it that is running is waited for, as briefly)."""
        super().close()
        updates.CHECKER.remove(self)
        for t in (self._refetch_thread, self._repin_thread):
            if t is not None and t is not threading.current_thread():
                t.join(2.0)

    def _abort(self) -> None:
        super()._abort()
        updates.CHECKER.remove(self)  # (a welcome while opening may have asked for a check)

    @staticmethod
    def _load(doc: AssemblyDocument, filled: dict) -> None:
        """`doc.load_dict(filled, solve=False)`, giving each component pinned to a state shown before the document
        made for it then (a part: its state never changes; a subassembly: when its filled content is the same), so
        a load builds only the states it did not show yet (load_dict's `docs`: updates.reusable_docs)."""
        shares.note_parts(filled)
        doc.load_dict(filled, solve=False, docs=updates.reusable_docs(doc, filled), cloud=True)

    def _patch(self, ops: list[dict]) -> bool:
        """A remote change, an undo or a rollback: show `live()` whole, as given (never solved). No rebuild."""
        self._reload()
        return False

    # ---------------------------------------------------------------------------------------- local changes

    def _prime(self) -> None:
        if self._feature_json is None:
            self._feature_json = _item_strings(D.plain(self.blobs.externalize(self.doc.to_dict(cloud=True))))

    def _written(self, after: dict) -> tuple[set, dict]:
        """("components" | "mates" | "features", id) of every item whose JSON changed since `_prime`."""
        now = _item_strings(after)
        old = self._feature_json or {}
        return {k for k, s in now.items() if old.get(k) != s}, now

    def _written_vs(self, after: dict, base: dict) -> set:
        a, b = _item_strings(after), _item_strings(base)
        return {k for k, s in a.items() if b.get(k) != s}

    def _reads(self, after: dict, written: set) -> list[list[str]]:
        """The components a written item relies on without writing them: those a written mate names, a written
        pattern's or mirror's seeds, and a written instance's seed."""
        ids = {c.get("name"): c.get("id") for c in after.get("components") or [] if isinstance(c, dict)}
        out: dict[str, list[str]] = {}

        def need(name) -> None:
            cid = ids.get(name) if isinstance(name, str) else None
            if isinstance(cid, str) and ("components", cid) not in written:
                out.setdefault(cid, ["components", cid])

        for m in after.get("mates") or []:
            if isinstance(m, dict) and ("mates", m.get("id")) in written:
                for k in ("a", "b", "a2", "b2"):
                    if isinstance(m.get(k), dict):
                        need(m[k].get("component"))
        for f in after.get("features") or []:
            if isinstance(f, dict) and ("features", f.get("id")) in written and f.get("type") in SEED_TYPES:
                for seed in f.get("seeds") if isinstance(f.get("seeds"), list) else ():
                    need(seed)
        for c in after.get("components") or []:
            if isinstance(c, dict) and ("components", c.get("id")) in written and isinstance(c.get("derived"), dict):
                need(c["derived"].get("seed"))
        return list(out.values())[:D.MAX_READS]

    def _renamed(self, before: dict, list_name: str, name: str, live: dict) -> dict | None:
        if list_name not in LISTS:
            return None
        d = copy.deepcopy(before)
        items = [x for x in d.get(list_name) or [] if isinstance(x, dict)]
        theirs = {x.get("id"): x for x in live.get(list_name) or [] if isinstance(x, dict)}
        mine = [x for x in items if x.get("name") == name and (theirs.get(x.get("id")) or {}).get("name") != name]
        if not mine:
            prefix = self.engine.client_id + "."
            mine = [x for x in items if x.get("name") == name and str(x.get("id", "")).startswith(prefix)]
        if not mine:
            return None
        new = D._next_free(name, {x.get("name") for x in items} | {x.get("name") for x in theirs.values()})
        mine[-1]["name"] = new
        if list_name == "components":
            asmform.rename_component(d, live, name, new)
        elif list_name == "mates":
            asmform.rename_mate(d, live, name, new)
        else:  # (an assembly feature: the instances our changes made name it)
            for c in asmform.ours(d.get("components"), live.get("components")):
                der = c.get("derived")
                if isinstance(der, dict) and der.get("feature") == name:
                    der["feature"] = new
        return d

    def _fix_labels(self, fids: set[str]) -> bool:
        return False  # (sketch labels: parts only)

    # ---------------------------------------------------------------------------------- the update check

    def _other(self, m: dict) -> None:
        """doc.py's, then an update check after every welcome (on open and after a reconnect) and at once on
        `reference.update` (a document a component uses got a named version). The check runs on the checker's
        thread, never here."""
        super()._other(m)
        if m.get("t") in ("welcome", "reference.update") and not self.closed:
            updates.poke(self, throttle=m.get("t") == "reference.update")

    def update_marks(self) -> dict[str, str]:
        """Component id -> "version" | "edits": the components whose document moved on (the summary's markers)."""
        return updates.marks(self)

    def cloud_banner(self) -> dict | None:
        """The update banner (updates.banner), or None."""
        return updates.banner(self)

    def _item_word(self, list_name: str) -> str:
        return {"components": "component", "mates": "mate"}.get(list_name, "assembly feature")

    def _apply_again_ops(self, ops: list[dict]) -> None:
        """Apply Again's operations applied to the assembly's cloud form (`asmform.apply_ops`: PatchError when one
        does not fit) and shown (`_show`: states from memory or the cache, never the network)."""
        target = asmform.apply_ops(self.doc.to_dict(cloud=True), ops)
        try:
            self._show(target)
        except Exception as exc:  # noqa: BLE001 - never leave a half-loaded assembly: the engine's document again
            log.exception("showing %s after Apply again failed", self.doc_id)
            self._reload()
            raise DocumentError(f"your edit could not be applied again: {self.doc.name} could not be shown with it "
                                f"({type(exc).__name__}). Nothing was applied") from exc

    def _report(self) -> None:
        """Assemblies have no rebuild report."""

    # ---------------------------------------------------------------------------------- names and targets

    def _items(self, list_name: str) -> list:
        """(id, name) of the open assembly's components, mates or assembly features (parked ones too)."""
        doc = self.doc
        if doc is None:
            return []
        if list_name == "components":
            return [(c.id, c.name) for c in doc._all_components()]
        items = doc._all_mates() if list_name == "mates" else doc.features
        return [(x.get("id"), x.get("name")) for x in items if isinstance(x, dict)]

    def _what(self, path: list, before: dict | None) -> str:
        if path[:1] and path[0] in LISTS:
            if len(path) < 2:
                return {"components": "the components", "mates": "the mates", "features": "the assembly features"}[
                    path[0]]
            for iid, name in self._items(path[0]):
                if iid == path[1]:
                    return str(name or iid)
            for x in (before or {}).get(path[0]) or []:
                if isinstance(x, dict) and x.get("id") == path[1]:
                    return str(x.get("name") or path[1])
            return str(path[1])
        return f"the assembly's {path[0]}" if path else "the assembly"

    def feature_target(self, name: str) -> list[str]:
        """A lock path for a component, mate or assembly feature name or id ('structure': the components list)."""
        if name == "structure":
            return ["components"]
        for list_name in LISTS:
            for iid, n in self._items(list_name):
                if isinstance(iid, str) and name in (n, iid):
                    return [list_name, iid]
        raise DocumentError(f"no component, mate or assembly feature named {name!r} (or 'structure' for the "
                            f"components)")

    def lock_target(self, path) -> str:
        parts = path.split("/") if isinstance(path, str) else list(path or [])
        if parts == ["components"]:
            return "structure"
        if len(parts) >= 2 and parts[0] in LISTS:
            for iid, name in self._items(parts[0]):
                if iid == parts[1]:
                    return str(name or parts[1])
            return str(parts[1])
        return "/".join(str(x) for x in parts)

    # ---------------------------------------------------------------------------------------- the rest

    def backup_snapshot(self):
        return None  # (an assembly's backup would hold no parts: its parts' own backups do)

    def view_only(self) -> dict | None:
        """The part's reasons in the part's order (a viewer's banner says "assembly"), then a part (anywhere in the
        tree) made with a newer openswx ("newer_parts")."""
        vo = super().view_only()
        words = S.VIEW_ONLY_WORDS
        if vo is not None:
            return {**vo, "message": words["viewer_assembly"]} if vo["reason"] == "viewer" else vo
        if self.newer_parts:
            return {"reason": "newer_parts", "message": words["newer_parts"]}
        return None

    def _partly(self) -> bool:
        return bool(self.not_here)

    def _local(self, command: str) -> None:
        super()._local(command)
        if self.doc is not None:
            self.newer_parts = self.doc.has_newer_parts()  # (what the command inserted)
        self._pins_moved()

    def _pins_moved(self) -> None:
        """After a load or a local change: when a component's pin moved (an undo of an update, a remote re-pin, an
        insert), the last update check's rows are about the old pins, so the assembly is checked again (throttled:
        at most one check every updates.MIN_GAP seconds)."""
        doc = self.doc
        pins = frozenset((c.id, c.state_key) for c in doc._all_components()) if doc is not None else frozenset()
        old, self._pins = self._pins, pins
        if old is not None and pins != old and self.references is not None and not self.closed:
            updates.poke(self, throttle=True)

    def status(self) -> dict:
        return {**super().status(), "loading": self.loading}

    # ------------------------------------------------------------------------- Edit Part in context: re-pins

    def _open_part(self, document: str) -> tuple[str, Any] | None:
        """(its tab name, its document) of cloud part `document` when it is open here (the components follow it)."""
        pc = D.CLIENTS.get(document)
        if pc is None or pc.closed or pc.KIND != "part" or pc.doc is None or pc.host != self.host:
            return None
        doc = pc.doc
        name = next((n for n, d in list(S.APP.documents.items()) if d is doc), None)
        return (name, doc) if name is not None else None

    def _followed(self) -> dict[str, tuple[str, int]]:
        """Component id -> (document, seq) of the components that follow an open part: those of Edit Part in context
        on this assembly (APP.context, held by this assembly's document id), then those of the pending re-pins."""
        want: dict[str, tuple[str, int]] = {}
        ctx = S.APP.context
        cl = ctx.get("cloud") if isinstance(ctx, dict) else None
        if isinstance(cl, dict) and cl.get("assembly") == self.doc_id and cl.get("host") == self.host:
            for i in cl.get("components") or []:
                want[i] = (cl.get("document"), cl.get("from_seq"))
        for rp in list(self.repins):
            for i in rp["components"]:
                want.setdefault(i, (rp["document"], rp["from_seq"]))
        return want

    def part_closed(self, document: str) -> None:
        """A cloud part client of this process was closed (any thread, any lock): when components follow it, the
        applier points them away from it (`follow`, in the next pump)."""
        if self.closed or document not in {d for d, _ in self._followed().values()}:
            return
        self._follow_due = True
        D.APPLIER.poke()

    def follow(self) -> None:
        """Point the components that follow an open part at it (their local `link`: shown live, never written), the
        others at nothing (each shows its pinned state). A component re-pinned away from the state it was edited at
        stops following. A component follows the part's document itself (`Component.follows`): never another
        document that has its tab name. APP.lock held."""
        doc = self.doc
        if doc is None:
            return
        want = self._followed()
        parts: dict[str, tuple[str, Any] | None] = {}
        moved = False
        for c in doc._all_components():
            key = want.get(c.id)
            link = follows = None
            if key is not None and c.state_key == key:
                if key[0] not in parts:
                    parts[key[0]] = self._open_part(key[0])
                if parts[key[0]] is not None:
                    link, follows = parts[key[0]]
            if c.link != link or c.follows is not follows:
                c.link, c.follows, moved = link, follows, True
        if moved:
            doc.live_docs = S.APP.documents
            doc.revision += 1
            doc.__dict__.pop("_ent_cache", None)
            doc.__dict__.pop("_cut_cache", None)

    def pending_repin_ids(self) -> frozenset:
        """The ids of the components a pending re-pin will move (still at the state they were edited at)."""
        doc = self.doc
        if doc is None or not self.repins:
            return frozenset()
        want = {i: (rp["document"], rp["from_seq"]) for rp in reversed(self.repins) for i in rp["components"]}
        return frozenset(c.id for c in doc._all_components() if c.id in want and c.state_key == want[c.id])

    def part_answered(self, document: str, answers: tuple[dict, list, dict]) -> None:
        """A part client of this process received answers to changes of ours (at the end of a batch of frames, or as
        it closes; any thread, any lock): they are queued for the applier, which takes them into the pending re-pins
        of that part under the command lock (`_take_answers`: kept in the store's meta, so they never depend on the
        part keeping them) and makes them."""
        repins = list(self.repins)
        if self.closed or not any(rp["document"] == document for rp in repins):
            return
        acc, ref, rep = answers
        with self._answers_mu:
            q = self._answers_in.setdefault(document, ({}, [], {}))
            # only the answers the re-pins wait for (and the ids those were made again as): never more than they wait
            # for, so none of them is pushed out however many answers come before the applier takes them
            want = {w for rp in repins if rp["document"] == document for w in rp["waits"]} | set(q[2].values())
            for _ in range(16):  # (made again, perhaps more than once: a bounded walk)
                more = {v for k, v in rep.items() if k in want and v and v not in want}
                if not more:
                    break
                want |= more
            q[0].update((k, v) for k, v in acc.items() if k in want)
            had = set(q[1])
            q[1].extend(x for x in dict.fromkeys(ref) if x in want and x not in had)
            q[2].update((k, v) for k, v in rep.items() if k in want)
        self._repins_due = True
        D.APPLIER.poke()

    def _take_answers(self) -> None:
        """The answers part clients handed over (part_answered) taken into the pending re-pins (APP.lock held)."""
        with self._answers_mu:
            got, self._answers_in = self._answers_in, {}
        changed = False
        for document, answers in got.items():
            for rp in self.repins:
                if rp["document"] == document:
                    changed = fold(rp, answers) or changed
        if changed:
            self._write_repins()

    def _pump_locked(self) -> None:
        super()._pump_locked()
        ctx = S.APP.context
        cl = ctx.get("cloud") if isinstance(ctx, dict) else None
        if isinstance(cl, dict) and cl.get("assembly") == self.doc_id and not self.closed:
            from openswx.collab import commands_collab as cc
            try:  # (its part no longer open here, closed in any way: the session ends as a return)
                cc.settle_cloud_context()
            except Exception:  # noqa: BLE001 - the next pump or command tries again
                log.exception("could not end Edit Part in context on %s", self.doc_id)
        if self._follow_due and not self.closed:
            self._follow_due = False
            self.follow()
        if self._repins_due and not self.closed and self.repins and self.doc is not None:
            self._repins_due = False
            try:
                got = self.make_repins(fetch=False)
            except Exception:  # noqa: BLE001 - the re-pins stay pending: the next answer or opening tries again
                log.exception("could not make the pending re-pins of %s", self.doc_id)
                return
            if got["made"] or got["dropped"]:
                S.APP.bump("collab_sync", {"document": self.doc.name, "seq": self.engine.seq}, True, "", "collab")
                D.changed()

    def _waited(self) -> dict[str, set]:
        """part -> the change ids the pending re-pins wait for."""
        out: dict[str, set] = {}
        for rp in self.repins:
            out.setdefault(rp["document"], set()).update(rp["waits"])
        return out

    def _part_client(self, document: str):
        pc = D.CLIENTS.get(document)
        return pc if pc is not None and not pc.closed and pc.host == self.host else None

    def _write_repins(self) -> None:
        if self.store is not None:
            try:
                self.store.write_meta(repins=list(self.repins) or None)
            except OSError:
                log.exception("could not write the pending re-pins of %s", self.doc_id)
                return
        # (kept here now: the part need not keep the answers of the changes no longer waited for. A part not open here
        # has them taken out of its meta's `watch` (one locked write; if its store is in use, they stay, bounded by
        # doc.WATCH_KEPT))
        now = self._waited()
        for document, ids in self._watched.items():
            left = ids - now.get(document, set())
            if not left:
                continue
            pc = self._part_client(document)
            if pc is not None:
                pc.unwatch_changes(left, keep=now.get(document, set()))
            else:
                self._unwatch_in_store(document, left, now.get(document, set()))
        self._watched = now

    def _unwatch_in_store(self, document: str, left: set, keep: set) -> None:
        """Take the change ids `left` (and those they were made again as, unless in `keep`) out of the `watch` of the
        meta of part `document`, which is not open here (what `unwatch_changes` does for an open one)."""
        from openswx.collab.store import DocStore

        def edit(meta: dict) -> dict:
            rep = D.read_answers(meta)[2]
            gone = set()
            for k in left:
                for _ in range(16):  # (made again, perhaps more than once: a bounded walk)
                    if k in keep:
                        break
                    gone.add(k)
                    if k not in rep:
                        break
                    k = rep[k]
            return {"watch": [x for x in D.read_watch(meta) if x not in gone] or None}

        DocStore.edit_meta_of(self.host, document, edit)

    def _answers(self, document: str) -> tuple[dict, list, dict]:
        """The answers to this user's changes of part `document`: its open client's, else its store's meta."""
        from openswx.collab.store import DocStore
        pc = D.CLIENTS.get(document)
        if pc is not None and not pc.closed and pc.host == self.host:
            return pc.answers_now()
        return D.read_answers(DocStore.read_meta_of(self.host, document))

    def _ready_repins(self) -> list[tuple[dict, tuple[str, int]]]:
        """(re-pin, (document, seq)) of the pending re-pins whose changes are all accepted and newer than the pin."""
        out = []
        for rp in self.repins:
            verdict, seq, _ = judge(rp, self._answers(rp["document"]))
            if verdict == "accepted" and seq is not None and seq > rp["from_seq"]:
                out.append((rp, (rp["document"], seq)))
        return out

    def _state_here(self, key: tuple[str, int]) -> bool:
        """Whether state `key` is in the cache, put there from the part's engine (open here; its store too, but never
        under the command lock) when that is at that seq (no network)."""
        from openswx.collab import blobs as B
        if self.cache.has(*key):
            return True
        stored = ST.from_open_client(self.host, key[0])
        if stored is None and not S.lock_held():
            stored = ST.from_store(self.host, key[0])
        if stored is None or stored[0] != key[1]:
            return False
        sink: dict[str, bytes] = {}
        try:
            self.cache.put(key[0], key[1], B.externalize(stored[1], sink), sink)
        except (OSError, ValueError):
            log.warning("could not keep the state %s of %s", key[1], key[0], exc_info=True)
            return False
        return True

    def _fetch_repin_states(self, keys: list) -> None:
        """Fetch the states `keys` lacks into the cache (never under the command lock: resolve refuses). One the
        server answers 404 for (the part deleted, or access to it lost) is noted in `_repin_gone`: make_repins drops
        its re-pin."""
        keys = [k for k in dict.fromkeys(keys) if not self._state_here(k)]
        if not keys or S.lock_held():
            return
        fetch = fetch_for(self.server, self.cache)
        sure: set = set()  # (what the server answered 404 for: never a failure to reach it)

        def watched(doc: str, seq: int):
            try:
                return fetch(doc, seq)
            except ST.Gone:
                sure.add((doc, seq))
                raise
        try:
            res = R.resolve(keys, self.cache, watched, keep_deleted=frozenset(self.deleted))
        except Exception:  # noqa: BLE001 - the re-pin waits: the next welcome or command tries again
            log.warning("could not fetch the states of the re-pins of %s", self.doc_id, exc_info=True)
            return
        gone = {k for k in keys if res.missing.get(k) == "no_access" and k in sure}
        if gone:
            with self._answers_mu:
                self._repin_gone |= gone

    def _fetch_later(self, keys: list) -> None:
        """The applier cannot wait for the network: a thread fetches `keys` (each once until the next welcome), then
        hands the re-pins back to the applier."""
        keys = [k for k in keys if k not in self._repin_tried]
        t = self._repin_thread
        if not keys or self.closed or (t is not None and t.is_alive()):
            return
        self._repin_tried.update(keys)

        def run() -> None:
            if self.closed:
                return
            self._fetch_repin_states(keys)
            if not self.closed:
                self._repins_due = True
                D.APPLIER.poke()
        self._repin_thread = threading.Thread(target=run, name="openswx-collab-repins", daemon=True)
        self._repin_thread.start()

    def add_repin(self, rp: dict, fetch: bool = True, make: bool = True) -> dict:
        """A re-pin after Edit Part in context (APP.lock held): merged into a pending one of the same part and pin
        (its components and waits joined: the later state wins), kept in the store's meta, then made when it can be
        (make_repins; make=False: by the applier, as soon as it can, or when the assembly opens again). Returns
        make_repins's answer (make=False: nothing made yet)."""
        new = _new_repin(rp)
        pc = self._part_client(new["document"])
        if pc is not None:  # (their answers kept by the part until they are taken in here: never pushed out)
            self._watched.setdefault(new["document"], set()).update(pc.watch_changes(new["waits"]))
        fold(new, self._answers(new["document"]))  # (what is answered already: its seq, or refused; at most WAITS_KEPT)
        self.repins = merge_repin(self.repins, new)
        self._write_repins()
        try:
            if not make:
                self._repins_due = True
                D.APPLIER.poke()
                return {"made": [], "dropped": [], "waiting": []}
            return self.make_repins(fetch=fetch, document=rp["document"], command="return_to_assembly")
        finally:
            self.follow()

    def make_repins(self, fetch: bool, document: str | None = None, command: str = "edit in context") -> dict:
        """Make every pending re-pin (of part `document`, else all) whose changes are all accepted, as one change:
        its components still pinned to the state they were edited at go to the seq of the last of those changes
        (removed ones, and ones someone re-pinned meanwhile, are left out; a pin never moves back). One with a refused
        change is dropped (the refusal is the part's Sync issue). The state comes from the cache or the part's engine;
        else, with `fetch` (a command that can let go of the lock), it is fetched with the lock let go and remote
        frames held (`busy`); else a thread fetches it for the applier. One whose state the server answered 404 for
        is dropped (why "no_access") and said in a notice. APP.lock held. Returns {made: [{document, components, seq}],
        dropped: [{document, components, why}], waiting: [{document, components, waits}]}."""
        out: dict[str, list] = {"made": [], "dropped": [], "waiting": []}
        doc = self.doc
        if self.closed or doc is None or not self.repins:
            return out
        self._take_answers()
        names = {c.id: c.name for c in doc._all_components()}

        def shown(rp: dict) -> list[str]:
            return [names[i] for i in rp["components"] if i in names]
        gone: list[dict] = []
        ready: list[tuple[dict, tuple[str, int]]] = []
        folded = False
        for rp in self.repins:
            if document is not None and rp["document"] != document:
                continue
            answers = self._answers(rp["document"])
            folded = fold(rp, answers) or folded  # (kept: the part keeps its answers for a while only)
            verdict, seq, left = judge(rp, answers)
            if verdict == "refused" or verdict == "accepted" and (seq is None or seq <= rp["from_seq"]):
                gone.append(rp)
                out["dropped"].append({"document": rp["document"], "components": shown(rp),
                                       "why": "refused" if verdict == "refused" else "older"})
            elif verdict == "waiting":
                out["waiting"].append({"document": rp["document"], "components": shown(rp), "waits": left})
            elif not self._repin_targets(rp):  # (removed, or re-pinned by someone: no state is needed to drop it)
                gone.append(rp)
                out["dropped"].append({"document": rp["document"], "components": shown(rp), "why": "removed"})
            else:
                ready.append((rp, (rp["document"], seq)))
        if gone or folded:
            self.repins = [rp for rp in self.repins if all(rp is not g for g in gone)]
            self._write_repins()
            gone = []
        missing = [k for _, k in ready if not self._state_here(k)]
        if missing and fetch and S.can_unlock():
            with updates._held(self), S.unlocked():
                self._fetch_repin_states(missing)
            if self.closed or not self._shown_here():
                return out
        elif missing:
            self._fetch_later(missing)
        todo = []
        with self._answers_mu:
            no_access = set(self._repin_gone)
        for rp, key in ready:
            if self.cache.has(*key):
                todo.append((rp, key))
            elif key in no_access:  # (the server answered 404 for it: it can never be had)
                gone.append(rp)
                lost = shown(rp)
                out["dropped"].append({"document": rp["document"], "components": lost, "why": "no_access"})
                self._notice("repin", f"{', '.join(lost) or 'Components'} could not be re-pinned to your edits of "
                             f"their part: the server no longer has that state for you (the part was deleted, or "
                             f"your access to it ended).", None)
            else:
                out["waiting"].append({"document": rp["document"], "components": shown(rp), "waits": 0})
        if todo and self.view_only() is not None:  # (view only now: they wait until this user may edit again)
            out["waiting"] += [{"document": rp["document"], "components": shown(rp), "waits": 0} for rp, _ in todo]
            todo = []
        if todo:
            self._make(todo, out, gone, command)
        if gone:
            self.repins = [rp for rp in self.repins if all(rp is not g for g in gone)]
            self._write_repins()
        self.follow()
        return out

    def repin_pending(self, document: str, from_seq: int, components) -> bool:
        """Whether a pending re-pin still waits to move one of `components` from (document, from_seq)."""
        ids = set(components or ())
        return any(rp["document"] == document and rp["from_seq"] == from_seq and ids & set(rp["components"])
                   for rp in self.repins)

    def _repin_targets(self, rp: dict) -> list:
        """The components a re-pin moves: those it names still pinned to the state they were edited at (a pattern or
        mirror instance follows its seed)."""
        ids, at = set(rp["components"]), (rp["document"], rp["from_seq"])
        return [c for c in self.doc._all_components() if c.id in ids and c.state_key == at and not c.derived]

    def _make(self, todo: list, out: dict, gone: list, command: str) -> None:
        """The re-pins `todo` ([(re-pin, (document, seq))]) made as one change (APP.lock held)."""
        from openswx.collab import commands_collab as cc
        doc = self.doc
        if not self._catch_up():
            for rp, _ in todo:
                out["waiting"].append({"document": rp["document"], "components": [], "waits": 0})
            return
        self._feature_json = None
        self._prime()
        made: list[dict] = []
        done: list[dict] = []
        try:
            for rp, (d, seq) in todo:
                if all(rp is not x for x in self.repins) or judge(rp, self._answers(d)) != ("accepted", seq, 0):
                    continue  # (changed while the lock was let go: the next look makes it)
                targets = self._repin_targets(rp)
                done.append(rp)
                if not targets:
                    out["dropped"].append({"document": d, "components": [], "why": "removed"})
                    continue
                got = {"document_id": d, "seq": seq, "content": self.cache.get(d, seq)}
                if got["content"] is None:
                    raise DocumentError(f"the state {seq} of a part was removed from this computer meanwhile")
                names = doc.pin_components(targets, cc._state_part(got, self.cache), {"document": d, "seq": seq})
                made.append({"document": d, "components": names, "seq": seq})
            if made:
                self._local(command)
        except BaseException:
            self._reload()  # (nothing half-made stays on screen; the re-pins stay pending)
            raise
        out["made"] += made
        gone += done
        if made:
            self._set_tree([*(self.tree or []), *[[m["document"], m["seq"]] for m in made]])
