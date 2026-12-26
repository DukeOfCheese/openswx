"""What a feature builder gets to work on: copies of the shapes built before it.

The kernel changes shapes it is given: booleans and repairs widen the tolerances of the faces, edges and vertices
they work on, by hundreds of millimetres where two surfaces nearly coincide, and repairs move the curves of edges on
their faces. The document keeps the bodies of the features before (Undo, Delete, Suppress and edits build on them
again), so a builder never gets those themselves."""
from __future__ import annotations

from openswx.core import naming
from openswx.core.geom import own_copy

from ._base import Ctx

HELD = ("surfaces", "tools", "curves", "hollow")  # the parts of a build state, beside the body, that hold shapes


def named_copy(body):
    """A copy of a body, its faces named as the original's are."""
    if body is None:
        return None
    out, labels = own_copy(body), naming.labels_of(body)
    if labels:
        names = ((b, labels.get(hash(a))) for a, b in zip(body.faces(), out.faces()))
        naming.register(out, {hash(b): nm for b, nm in names if nm is not None})
    return out


class _Lent(dict):
    """A dictionary of shapes that hands out copies, each made when it is first asked for."""

    def __init__(self, held: dict):
        super().__init__(held)
        self._twins: dict = {}

    def __getitem__(self, k):
        if k not in self._twins:
            self._twins[k] = own_copy(super().__getitem__(k))
        return self._twins[k]

    def __setitem__(self, k, v) -> None:
        super().__setitem__(k, v)
        self._twins[k] = v  # (the builder's own)

    def __delitem__(self, k) -> None:
        super().__delitem__(k)
        self._twins.pop(k, None)

    def __iter__(self):  # (defined, so that dict(lent) goes through __getitem__)
        return super().__iter__()

    def get(self, k, default=None):
        return self[k] if k in self else default

    def pop(self, k, *default):
        if k not in self:
            return super().pop(k, *default)
        v = self[k]
        del self[k]
        return v

    def setdefault(self, k, default=None):
        if k not in self:
            self[k] = default
        return self[k]

    def update(self, *a, **kw) -> None:
        for k, v in dict(*a, **kw).items():
            self[k] = v

    def values(self):
        return [self[k] for k in self]

    def items(self):
        return [(k, self[k]) for k in self]

    def held(self) -> dict:
        """What was there before, itself, and what the builder put in."""
        return dict(super().items())


def build(ctx: Ctx, ftype: str, params: dict, name: str):
    """Run a feature's builder on the build state. What the state held before stays exactly as it was, and is still what
    it holds where the builder made nothing new. Returns the body the builder started from (a copy of ctx.body, or
    None): the new body can share faces with that one, not with the one kept."""
    from . import BUILDERS
    body = ctx.body
    mine = ctx.body = named_copy(body)
    for k in HELD:
        setattr(ctx, k, _Lent(getattr(ctx, k)))
    try:
        BUILDERS[ftype](ctx, params, name)
    finally:
        if ctx.body is mine:
            ctx.body = body
        for k in HELD:
            v = getattr(ctx, k)
            if isinstance(v, _Lent):
                setattr(ctx, k, v.held())
    return mine
