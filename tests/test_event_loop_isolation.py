"""
Heavy background work never runs on the server's event loop.

Production symptom (2026-12-01): `/health` timed out after 15 s whenever the
job-room fast lane re-aligned every user's matches (25 s after each start and
every 30 minutes) — the work ran on the loop that answers every request. A
LinkedIn sign-in check appeared to "freeze the app" because it overlapped.
"""

import asyncio
import pathlib
import re
import time

ROOT = pathlib.Path(__file__).parent.parent


async def test_the_server_loop_keeps_answering_during_isolated_work():
    from app.services.isolated import run_isolated

    async def busy(db):
        end = time.time() + 1.5
        n = 0
        while time.time() < end:      # CPU-bound, like re-scoring every job
            n += 1
        return n

    worker = asyncio.create_task(run_isolated(busy))
    worst = 0.0
    while not worker.done():
        t = time.time()
        await asyncio.sleep(0.05)
        worst = max(worst, time.time() - t)
    assert await worker > 0
    assert worst < 0.5, f"the event loop stalled for {worst:.2f}s"


def test_background_loops_do_not_run_heavy_work_inline():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    loop_fns = re.findall(r"async def (_\w+_loop)\(\):(.*?)(?=\nasync def |\ndef |\n@app\.)", src, re.S)
    assert loop_fns
    for name, body in loop_fns:
        for heavy in ("await finder.align_jobs_to_user", "await wc.run(", "await _li_browser."):
            assert heavy not in body, f"{name} runs {heavy!r} on the server loop"
