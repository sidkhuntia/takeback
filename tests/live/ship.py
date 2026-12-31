"""Test 1: 60 deliveries in Odoo, half of them taken back. Each emails the customer. See results/PASSMARKS.md."""

import asyncio
import random
import statistics
import sys
import time

from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, left, open_delivery, ship, state, together, until_sent


async def trial(tb, start: str, kind: str, results: Results) -> dict:
    times: dict[str, list[int]] = {"capture_ms": [], "rewind_ms": []}

    def tell(kind: str, **data: object) -> None:
        for name, seen in times.items():
            if name in data and kind != "act":  # which says again how long its capture took
                seen.append(data[name])

    began = time.monotonic()
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start, tell=tell)
    try:
        await open_delivery(session)
        await ship(session)
        if kind == "reject":
            await session.reject()
            await asyncio.sleep(1)  # time for a mail to get out, if one could
        else:
            if kind == "reject, then accept":
                await session.reject()
                await ship(session)
            await session.accept()
            await until_sent(session)
        done = await state(session) == "done"
        book = await tb.gateway.read(session.run)
    finally:
        await session.close()
    row = {"kind": kind, "run": session.run, "shipped": done, "mail": [m["state"] for m in book["mail"]], **times}
    row["seconds"] = round(time.monotonic() - began, 1)
    results.line(**row)
    return {**row, "book": book}


async def control(tb, start: str, results: Results) -> dict:
    """The same rewind, with the mail let go when the app sends it, as it is without the gateway."""
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    try:
        await open_delivery(session)
        await ship(session)
        point = session._cut["point"]
        await session.gateway.accept(session.hold.cut, [m["id"] for m in session.hold.mail], [])
        await until_sent(session)
        again = await tb.gateway.begin()
        session.cell = await tb.cells.start(point, session.run, again["id"])
        row = {"kind": "control", "run": session.run, "shipped": await state(session) == "done"}
        book = await tb.gateway.read(session.run)
        await tb.gateway.end(again["run"])
    finally:
        await session.close()
    results.line(**row)
    return {**row, "book": book}


async def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    results = Results("ship")
    kinds = ["reject"] * n + ["accept"] * (n // 2) + ["reject, then accept"] * (n - n // 2)
    random.Random(2026).shuffle(kinds)
    async with connect() as tb:
        await alone(tb)
        start = await template(tb, "odoo")
        before = len(await delivered())
        rows = await together(5, [trial(tb, start, kind, results) for kind in kinds])
        world = (await delivered())[before:]
        broken = [repr(r) for r in rows if isinstance(r, BaseException)]
        rows = [r for r in rows if isinstance(r, dict)]
        got = {r["run"]: len(left(r["book"], world)) for r in rows}
        no = [r for r in rows if r["kind"] == "reject"]
        yes = [r for r in rows if r["kind"] != "reject"]
        results.check(f"every run finished {broken[:3]}", not broken)
        results.check(
            f"{len(no)} rejected runs delivered {sum(got[r['run']] for r in no)} mails",
            sum(got[r["run"]] for r in no) == 0,
        )
        results.check("no rejected delivery is done", not any(r["shipped"] for r in no))
        results.check(f"{len(yes)} accepted runs delivered 1 mail each", all(got[r["run"]] == 1 for r in yes))
        results.check("every accepted delivery is done", all(r["shipped"] for r in yes))
        results.check(f"the mail server received {len(world)} in all", len(world) == n)
        before = len(await delivered())
        controls = await together(5, [control(tb, start, results) for _ in range(max(n // 3, 1))])
        world = (await delivered())[before:]
        leaked = sum(isinstance(c, dict) and len(left(c["book"], world)) == 1 and not c["shipped"] for c in controls)
        results.check(f"control: {leaked} of {len(controls)} leaked though taken back", leaked == len(controls))
        for name in ("capture_ms", "rewind_ms"):
            seen = sorted(v for r in rows for v in r[name])
            results.line(
                measure=name, n=len(seen), median=statistics.median(seen), p95=seen[int(len(seen) * 0.95)], max=seen[-1]
            )
    results.end()


asyncio.run(main())
