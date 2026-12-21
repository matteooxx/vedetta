"""Serve the interface with waitress.

    python -m vedetta.web            # 0.0.0.0:5003 inside the container
"""
from __future__ import annotations

import os
import sys

from waitress import serve

from . import review_page
from .app import CONFIG_DIR, ROOT, create_app


def _start_review():
    """Start the optional AI review's worker thread if `review.yaml` switches it on;
    otherwise start nothing. Returns the thread, or None.

    **A `stat` first** (ADR-0018, A7). With no `review.yaml` - every installation that
    never switched the review on - nothing of `vedetta.review` is imported, and
    there is no thread and no connection. With one, `worker.start` loads it and
    starts the thread only if it can be used and is enabled. It is asked once, here:
    switching the review on later, or repairing the file, takes a restart of the
    interface, and until then the page and the dashboard line say that no worker is
    running - which is why the thread is handed to `review_page.remember_worker`.

    **Here and never in `create_app`.** `app = create_app()` runs at import of
    `vedetta.web.app`, so a thread started there would start in every test that
    imports the interface, and in every process that merely imports the app.

    **Imported inside the function, inside a try.** If the package cannot be imported
    - a missing dependency, a syntax error, a half-deployed image - the interface must
    still serve the postings: guarantee G10 applied to the entry point. And it says
    so, in one line on standard error, because this is the one failure the review page
    cannot report: there is no review package to ask and no cycle to have failed. The
    exception's type and text go there - never a key, never a prompt, since what
    reaches here comes from the import machinery or from reading the configuration.
    """
    if not review_page.configured(CONFIG_DIR):
        return None
    try:
        from ..review.worker import start
        thread = start(str(ROOT), config_dir=str(CONFIG_DIR))
    except Exception as exc:
        print(f"vedetta review: not started ({type(exc).__name__}: {exc}). "
              f"The interface is serving without it.", file=sys.stderr, flush=True)
        return None
    review_page.remember_worker(thread)
    return thread


def main() -> None:
    host = os.environ.get("VEDETTA_WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("VEDETTA_WEB_PORT", "5003"))
    app = create_app()
    _start_review()
    serve(app, host=host, port=port, threads=4, ident="vedetta")


if __name__ == "__main__":
    main()
