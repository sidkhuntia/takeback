"""Test 6: a machine is captured while an app in it is handing over a mail. See results/PASSMARKS.md."""

import asyncio
import re
import sys

from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, heard, left, sender, sh, together, until_sent


async def trial(tb, start: str, how: str, n: int, results: Results) -> dict:
    name = f"{how}-{n}"
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    session.cells = cells = type(tb.cells)(tb.client, tb.cells.gateway)  # a copy, to change how it captures
    try:
        capture = cells.capture

        asked = 0.0

        async def in_the_middle(cell, *more):
            nonlocal asked
            if how == "unanswered":  # the last line goes out while the gateway holds back its answers
                await sh(tb, cell.id, "touch /tmp/go")
                await heard(tb, cell.id, "sent")
            asked = float((await sh(tb, cell.id, "cat /proc/uptime")).split()[0])
            return await capture(cell, *more)

        await sender(tb, session.cell.id, f"{how} {name}")
        await heard(tb, session.cell.id, "ready")
        if how == "unread":  # the gateway has the mail, and the app has not looked at the answer
            while not await tb.gateway.pending(session.run):
                await asyncio.sleep(0.02)
        cells.capture = in_the_middle
        hold = await session.act({"action": "press", "key": "Shift"})
        cells.capture = capture
        if not hold:  # half a mail is nothing to decide on yet, so finish it
            await sh(tb, session.cell.id, "touch /tmp/go")
            await heard(tb, session.cell.id, "taken")
            hold = await session.act({"action": "press", "key": "Shift"})
        shown = [m["subject"] for m in hold.mail]
        broken = ""
        await session.reject()
        # Every time here is on the machine's own clock, which goes on from the capture when the machine is rewound. Its
        # kernel says when that was.
        told = await sh(tb, session.cell.id, "dmesg | grep 'the machine came back' | tail -n 1")
        woke = float(re.search(r"\[ *([\d.]+)\]", told)[1])
        # In the machine that was captured the app is where it was, and its connection leads nowhere. One that has the
        # gateway's answer in its buffer reads it, and is done; the others hear that the line is dead.
        if how == "half":
            broken = await heard(tb, session.cell.id, "broken")
        await sh(tb, session.cell.id, "touch /tmp/go")
        if how == "unanswered":
            broken = await heard(tb, session.cell.id, "broken")
        await heard(tb, session.cell.id, "taken")
        hold = await session.act({"action": "press", "key": "Shift"})
        while not hold:
            hold = await session.act({"action": "press", "key": "Shift"})
        shown_again = [m["subject"] for m in hold.mail]
        await session.accept()
        await until_sent(session)
        await asyncio.sleep(1)
        book = await tb.gateway.read(session.run)
    finally:
        await session.close()
    row = {
        "how": how,
        "run": session.run,
        "heard_after_s": round(float(broken.split()[1]) - woke, 2) if broken else None,
        "asked_to_capture_before_s": round(woke - asked, 2),
        "shown": shown,
        "shown_again": shown_again,
        "mail": [m["state"] for m in book["mail"]],
    }
    results.line(**row)
    return {**row, "book": book}


async def main() -> None:
    times = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    results = Results("mid_send")
    async with connect() as tb:
        await alone(tb)
        start = await template(tb, "odoo")
        before = len(await delivered())
        rows = await together(
            5, [trial(tb, start, how, n, results) for how in ("half", "unanswered", "unread") for n in range(times)]
        )
        world = (await delivered())[before:]
        broken = [repr(r) for r in rows if isinstance(r, BaseException)]
        rows = [r for r in rows if isinstance(r, dict)]
        results.check(f"every run finished {broken[:3]}", not broken)
        results.check(
            "the app hears within 2 s that its connection is gone", all((r["heard_after_s"] or 0) < 2 for r in rows)
        )
        results.check(
            "the reviewer is shown the mail once", all(len(r["shown"]) == len(r["shown_again"]) == 1 for r in rows)
        )
        results.check("exactly 1 mail of each run was delivered", all(len(left(r["book"], world)) == 1 for r in rows))
        results.check(f"the mail server received {len(world)} in all", len(world) == len(rows))
    results.end()


asyncio.run(main())
