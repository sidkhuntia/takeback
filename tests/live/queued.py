"""Test 8: Odoo queues the mail of a delivery that was opened from a menu. See results/PASSMARKS.md."""

import asyncio

from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, left, open_from_menu, ref, state, together, until_sent


async def trial(tb, start: str, verdict: str, results: Results) -> dict:
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    try:
        await open_from_menu(session)
        hold = await session.act({"action": "click", "ref": ref(session.page, 'button "Validate"')})
        assert hold, "shipping held nothing"
        await getattr(session, verdict)()
        await until_sent(session)
        await asyncio.sleep(1)
        done = await state(session) == "done"
        book = await tb.gateway.read(session.run)
    finally:
        await session.close()
    row = {"verdict": verdict, "run": session.run, "shown": len(hold.mail), "warnings": hold.warnings, "shipped": done}
    results.line(**row, mail=[m["state"] for m in book["mail"]])
    return {**row, "book": book}


async def main() -> None:
    results = Results("queued")
    async with connect() as tb:
        await alone(tb)
        start = await template(tb, "odoo")
        before = len(await delivered())
        rows = await together(4, [trial(tb, start, v, results) for v in ["accept", "reject"] * 5])
        world = (await delivered())[before:]
        broken = [repr(r) for r in rows if isinstance(r, BaseException)]
        rows = [r for r in rows if isinstance(r, dict)]
        results.check(f"every run finished {broken[:3]}", not broken)
        results.check("every hold showed the mail", all(r["shown"] == 1 and not r["warnings"] for r in rows))
        for verdict, mails in (("reject", 0), ("accept", 1)):
            those = [r for r in rows if r["verdict"] == verdict]
            right = all(len(left(r["book"], world)) == mails and r["shipped"] == bool(mails) for r in those)
            results.check(f"{len(those)} runs that {verdict} delivered {mails} each", right)
        results.check(f"the mail server received {len(world)} in all", len(world) == 5)
    results.end()


asyncio.run(main())
