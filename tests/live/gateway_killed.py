"""Test 2: the gateway is killed, at each of its named places and then at random. See results/PASSMARKS.md."""

import asyncio
import contextlib
import errno
import random
import sys

import aiohttp

from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, left, open_delivery, ship, state, together, until_sent

PLACES = (
    "mail-before-commit", "mail-after-commit", "cut-after-begin", "cut-after-complete", "decide-before-commit",
    "decide-after-commit", "send-before-claim", "send-after-claim", "send-after-relay", "send-after-record",
)  # fmt: skip


async def trial(tb, start: str, verdict: str, results: Results, place: str | None = None) -> dict:
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    try:
        if place and place.startswith("cut-"):
            await tb.gateway.failpoint(place)
        await open_delivery(session)
        if place and not place.startswith("cut-"):
            await tb.gateway.failpoint(place)
        await ship(session)
        cut = session.hold.cut
        await (session.accept() if verdict == "accept" else session.reject())
        await until_sent(session)
        await asyncio.sleep(1.5)  # for what a restart might still send
        row = {
            "verdict": verdict,
            "place": place or "random",
            "run": session.run,
            "shipped": await state(session) == "done",
        }
        book = await tb.gateway.read(session.run)
        decided = next(c for c in book["cuts"] if c["id"] == cut)
        row["stands"] = decided["decision"]["verdict"] == verdict
        row["holds"] = sum(c["state"] == "rewound" for c in book["cuts"]) + (verdict == "accept")
    finally:
        await session.close()
    results.line(**row)
    return {**row, "book": book}


async def storm(tb, over: asyncio.Event) -> int:
    """Kills the gateway at random moments, and counts the kills that it did not live to answer."""
    kills = 0
    chance = random.Random(7)
    url, headers = tb.gateway._url + "/failpoint", dict(tb.gateway._http.headers)
    while not over.is_set():
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(over.wait(), chance.uniform(0.5, 6))
        if not over.is_set():
            async with aiohttp.ClientSession(headers=headers) as http:
                try:
                    async with http.post(url, json={"name": "now", "nth": 1}):
                        pass
                except aiohttp.ServerDisconnectedError:
                    kills += 1
                except aiohttp.ClientOSError as e:
                    kills += e.errno in (errno.ECONNRESET, errno.EPIPE)
    return kills


async def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    results = Results("gateway_killed" + ("" if which == "both" else f"_{which}"))
    async with connect() as tb:
        start = await template(tb, "odoo")
        await alone(tb)
        before = len(await delivered())
        rows: list = []
        if which in ("both", "places"):
            for place in PLACES:  # one at a time, so that the place is reached by the run it was set for
                for verdict in ("accept", "reject"):
                    if verdict == "accept" or not place.startswith("send-"):
                        rows += await together(1, [trial(tb, start, verdict, results, place)])
        if which in ("both", "storm"):
            over = asyncio.Event()
            killer = asyncio.create_task(storm(tb, over))
            rows += await together(5, [trial(tb, start, "accept" if i % 2 else "reject", results) for i in range(40)])
            over.set()
            kills = await killer
            results.check(f"the storm killed the gateway {kills} times", kills >= 20)
        world = (await delivered())[before:]
        broken = [repr(r) for r in rows if isinstance(r, BaseException)]
        rows = [r for r in rows if isinstance(r, dict)]
        got = {r["run"]: len(left(r["book"], world)) for r in rows}
        no = [r for r in rows if r["verdict"] == "reject"]
        yes = [r for r in rows if r["verdict"] == "accept"]
        results.check(f"every run finished {broken[:3]}", not broken)
        results.check(f"{len(no)} rejected runs delivered nothing", not any(got[r["run"]] for r in no))
        results.check(f"{len(yes)} accepted runs delivered 1 mail each", all(got[r["run"]] == 1 for r in yes))
        results.check("every decision stands", all(r["stands"] for r in rows))
        results.check("Odoo agrees with the decisions", all(r["shipped"] == (r["verdict"] == "accept") for r in rows))
        results.check(f"the mail server received {len(world)} in all", len(world) == len(yes))
    results.end()


asyncio.run(main())
