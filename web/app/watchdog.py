"""Restarts a web worker that has stopped serving.

Most pages run in a pool of worker threads (40 per worker process). If
those all get stuck, the worker accepts connections but never answers, and
Docker can't tell: its health check just times out, and it doesn't restart
unhealthy containers. That's what used to happen with the playback
deadlock (see recorder_client.open_file), and needed a manual restart.

This checks every CHECK_EVERY seconds that a trivial job still gets a
thread. If it hasn't for STUCK_AFTER seconds, the worker logs why and exits;
uvicorn starts a fresh one in its place (with WEB_WORKERS=1 the container
exits and Docker's restart policy brings it back). Recording is unaffected.

It only reacts to the thread pool being stuck, never to Postgres, Redis or
a recorder being down (those make pages fail quickly, not hang), so it
can't cause a restart loop during an outage.
"""

import asyncio
import os
import sys
import threading
import time
import traceback

import anyio

CHECK_EVERY = int(os.environ.get("WATCHDOG_INTERVAL", "15"))
STUCK_AFTER = int(os.environ.get("WATCHDOG_TIMEOUT", "180"))
EXIT_CODE   = 70  # anything but uvicorn's 3 ("failed to start", which stops it for good)


def _dump_threads() -> None:
    frames = sys._current_frames()
    for t in threading.enumerate():
        f = frames.get(t.ident)
        if f is not None:
            print(f"--- thread {t.name}\n" + "".join(traceback.format_stack(f, limit=12)),
                  file=sys.stderr)


async def run() -> None:
    last_ok = time.monotonic()
    pending = None
    while True:
        await asyncio.sleep(CHECK_EVERY)
        if pending is None or pending.done():
            pending = asyncio.ensure_future(anyio.to_thread.run_sync(lambda: None))
        try:
            await asyncio.wait_for(asyncio.shield(pending), timeout=1)
            last_ok = time.monotonic()
        except asyncio.TimeoutError:
            stuck = time.monotonic() - last_ok
            if stuck >= STUCK_AFTER:
                print(f"[WATCHDOG] No worker thread free for {stuck:.0f}s: this worker is "
                      "stuck. Restarting it. Where the threads were:", file=sys.stderr)
                _dump_threads()
                sys.stderr.flush()
                sys.stdout.flush()
                os._exit(EXIT_CODE)
