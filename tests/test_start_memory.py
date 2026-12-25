"""openswx limits the maths threads before numpy loads: each one sets memory aside, on 16 about 1 GB in all."""

import os
import subprocess
import sys

import pytest

NAMES = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS")
SHOW = "import sys, openswx, os; print('numpy' in sys.modules, *(os.environ.get(n, '-') for n in %r))" % (NAMES,)


@pytest.mark.parametrize("given, expected", [
    ({}, [str(min(4, os.cpu_count() or 4)), "-"]),
    ({"OPENBLAS_NUM_THREADS": "7"}, ["7", "-"]),  # (the user's own number stays)
    ({"OMP_NUM_THREADS": "3"}, ["-", "3"]),
])
def test_the_maths_threads_are_limited_before_numpy_loads(given, expected):
    env = {k: v for k, v in os.environ.items() if k not in NAMES} | given
    out = subprocess.run([sys.executable, "-c", SHOW], env=env, capture_output=True, text=True, timeout=60, check=True)
    assert out.stdout.split() == ["False", *expected]
