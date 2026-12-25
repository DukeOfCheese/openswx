"""The UI tests load the page under the Content-Security-Policy users get: no code made from text (eval).

Two things to know when writing one:

- Playwright's own wait_for_function evaluates its expression inside the page on every frame, which that policy
  refuses. The one below asks from outside instead; it is used in the same way.
- What a test calls through page.evaluate() may use eval while that call runs, whatever the policy says. A test
  that something works for users has to click and type (page.mouse, page.keyboard, locators).
"""
import os
import time

os.environ.pop("OPENSWX_UI_EVAL", None)  # (one left set in a developer's shell would allow it again)

try:
    from playwright import sync_api
except ImportError:  # (the tests that need it skip themselves)
    sync_api = None

GONE = ("Execution context was destroyed", "Cannot find context", "navigat")  # (the page is loading: ask the new one)


def wait_for_function(self, expression, *, arg=None, timeout=30000, polling=25):
    """Waits until the expression, or what the function given returns for arg, is true in the page."""
    end = time.monotonic() + timeout / 1000
    while True:
        try:
            got = self.evaluate_handle(expression, arg)
            if got.evaluate("(v) => !!v"):  # (true as JavaScript sees it: an empty list is)
                return
        except sync_api.Error as exc:
            if not any(g in str(exc) for g in GONE):
                raise
        if time.monotonic() > end:
            raise sync_api.TimeoutError(f"Timeout {timeout}ms exceeded waiting for {expression}")
        self.wait_for_timeout(polling)


if sync_api is not None:
    sync_api.Page.wait_for_function = wait_for_function
