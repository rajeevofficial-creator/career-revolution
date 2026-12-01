"""
Run heavy background work off the server's event loop.

The server answers every request on one event loop. Work that is CPU-bound
(re-scoring ~8,500 jobs per user) or that drives a browser must not run on it:
measured 2026-12-01, the job-room fast lane re-aligned every user's matches on
the loop 25 s after each start and every 30 minutes, and for that whole time the
app answered nothing — `/health` itself timed out after 15 s, and a LinkedIn
sign-in check appeared to "freeze the app".

`run_isolated(work)` gives `work(db)` its own event loop (Proactor on Windows,
which Playwright needs), its own thread and its own DB session, and awaits it
without blocking the server.
"""

import asyncio
import sys


async def run_isolated(work):
    from app.models.database import SessionLocal

    def _target():
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        db = SessionLocal()
        try:
            return loop.run_until_complete(work(db))
        finally:
            db.close()
            loop.close()

    return await asyncio.to_thread(_target)
