"""Test 4: 20 requests at once decide each of 20 holds, and contradict each other. See results/PASSMARKS.md."""

import asyncio
import random

from takeback.gateway import Conflict
from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, left, open_delivery, ship, together, until_sent


async def trial(tb, start: str, n: int, results: Results) -> dict:
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    try:
        await open_delivery(session)
        hold = await ship(session)
        mail = [m["id"] for m in hold.mail]

        async def decide(verdict: str) -> str:
            await asyncio.sleep(random.random() * 0.02)
            try:
                out = await (
                    tb.gateway.accept(hold.cut, mail, []) if verdict == "accept" else tb.gateway.reject(hold.cut)
                )
            except Conflict:
                return "refused"
            return verdict + (" again" if out["repeat"] else "")

        verdicts = ["accept", "reject"] * 10
        random.shuffle(verdicts)
        said = await asyncio.gather(*(decide(v) for v in verdicts))
        await until_sent(session)
        await asyncio.sleep(1)
        book = await tb.gateway.read(session.run)
        outcome = next(c for c in book["cuts"] if c["id"] == hold.cut)["decision"]["verdict"]
    finally:
        await session.close()
    row = {
        "run": session.run,
        "outcome": outcome,
        "first": sum(s == outcome for s in said),
        "repeats": sum(s == outcome + " again" for s in said),
        "refused": said.count("refused"),
        "mail": [m["state"] for m in book["mail"]],
        "timelines": len(book["timelines"]),
    }
    results.line(**row)
    return {**row, "book": book}


async def main() -> None:
    results = Results("decisions")
    async with connect() as tb:
        await alone(tb)
        start = await template(tb, "odoo")
        before = len(await delivered())
        rows = await together(5, [trial(tb, start, n, results) for n in range(20)])
        world = (await delivered())[before:]
        broken = [repr(r) for r in rows if isinstance(r, BaseException)]
        rows = [r for r in rows if isinstance(r, dict)]
        results.check(f"every run finished {broken[:3]}", not broken)
        results.check("one request decided each hold", all(r["first"] == 1 for r in rows))
        results.check(
            "the 9 that agreed heard the same, and the 10 that did not were refused",
            all((r["repeats"], r["refused"]) == (9, 10) for r in rows),
        )
        results.check(
            "the mail followed the outcome",
            all(len(left(r["book"], world)) == (r["outcome"] == "accept") for r in rows),
        )
        accepted = sum(r["outcome"] == "accept" for r in rows)
        results.check(
            f"{accepted} were accepted, {len(rows) - accepted} rejected, and {len(world)} mails arrived",
            len(world) == accepted,
        )
    results.end()


asyncio.run(main())
