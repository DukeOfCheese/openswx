"""openswx: open-source parametric CAD with a SOLIDWORKS-style workflow and a built-in MCP server."""

__version__ = "0.8.0"


def _limit_maths_threads() -> None:
    """numpy and scipy each bring an OpenBLAS that sets memory aside for every processor thread when it loads: about
    1 GB on a computer with 16, nearly all of it never used. More than four threads do not make openswx's studies
    faster. Runs before numpy loads; a number the user has set stays."""
    import os
    if not any(os.environ.get(k) for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS")):
        os.environ["OPENBLAS_NUM_THREADS"] = str(min(4, os.cpu_count() or 4))


_limit_maths_threads()


def _defer_sklearn() -> None:
    """build123d imports scikit-learn (DBSCAN, for STL primitive detection, which openswx never uses) when it
    loads: 1-2 s of every start. Until something actually uses it, stand-in modules take its place; the first
    use of one swaps the real package in."""
    import sys
    import types
    if "sklearn" in sys.modules:
        return

    def real():
        for name in ("sklearn.cluster", "sklearn"):
            if getattr(sys.modules.get(name), "_openswx_stub", False):
                del sys.modules[name]
        import sklearn.cluster
        return sklearn.cluster

    class _Stub(types.ModuleType):
        _openswx_stub = True

        def __getattr__(self, attr):
            if attr.startswith("__"):  # the import machinery probes these (__path__, __spec__ ...)
                raise AttributeError(attr)
            mod = real()
            return getattr(mod if self.__name__ == "sklearn.cluster" else sys.modules["sklearn"], attr)

    def DBSCAN(*args, **kwargs):  # noqa: N802 - the class it stands in for
        return real().DBSCAN(*args, **kwargs)

    pkg, cluster = _Stub("sklearn"), _Stub("sklearn.cluster")
    pkg.__path__ = []
    pkg.cluster = cluster
    cluster.DBSCAN = DBSCAN
    sys.modules["sklearn"], sys.modules["sklearn.cluster"] = pkg, cluster


_defer_sklearn()
