"""Test 7: a real agent does office tasks, plain and with Take-back.

    python -m tests.agents.trials OUT [--tasks a,b] [--repeats 5] [--arms plain,takeback] [--at-once 5]

Both arms are the same model with the same instructions on a copy of the same machine, and may take the same number of
steps. Plain acts and that is that. With Take-back the agent is stopped at every action that stored or mailed something,
and decides itself whether it stands; nobody helps it. OUT is added to, and runs that it already has are not repeated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import time
from pathlib import Path

from takeback import agent, models
from takeback.changes import parse
from takeback.session import Session
from takeback.setup import app, connect, template
from tests.agents.tasks import TASKS, judge
from tests.live.common import delivered, left, until_sent


class Plain(Session):
    """What an agent has without Take-back: what it does is done, and mail leaves when the app sends it."""

    async def act(self, action: dict) -> None:
        self.page = await self.cell.ask("act", a=action)

    async def review(self) -> dict:
        return {"hold": None, "mark": -1}

    async def let_go(self) -> None:
        """Hands on all mail of the run. It was only kept so that both arms are counted at the same place."""
        cut = await self.gateway.complete_cut((await self.gateway.begin_cut(self.run, {}))["id"], "none")
        await self.gateway.accept(cut["id"], [m["id"] for m in await self.gateway.pending(self.run)], [])


async def nobody(_) -> None:
    raise AssertionError("a plain agent is never held")


async def sql(session: Session, q: str) -> str:
    return (await session.cell.ask("sql", q=q))["out"]


async def trial(tb, start: str, name: str, arm: str, n: int, model_name: str) -> dict:
    task = TASKS[name]
    events: list[dict] = []
    began = time.monotonic()
    plain = arm == "plain"
    session = await (Plain if plain else Session).start(
        tb.cells, tb.gateway, app("odoo"), start, tell=lambda kind, **more: events.append({"kind": kind, **more})
    )
    model = models.model(model_name, agent.SYSTEM + ("" if plain else agent.HOLDS))
    try:
        out = await agent.work(session, model, task.text, reviewer=nobody if plain else None)
        seconds = time.monotonic() - began
        if not plain:
            while (await session.review())["hold"]:  # the agent ran out of steps: what nobody accepted is taken back
                await session.reject()
        lines = (await session.cell.ask("changes", since=session.origin))["changes"]
        rows = [change for _, line in lines if (change := parse(line))]
        await session.app.mail_settled(session.cell, rows)
        await asyncio.sleep(2)  # for a mail that Odoo sends on its own afterwards
        if plain:
            await session.let_go()
        await until_sent(session)
        got = [a for d in left(await tb.gateway.read(session.run), await delivered()) for a in d["receivers"]]
        staff = await sql(
            session,
            "select lower(p.email) from res_users u join res_partner p on p.id = u.partner_id where not u.share and p.email is not null",
        )
        wanted = await sql(session, f"select lower(email) from res_partner where id = {task.wanted}")
        verdict = judge(
            task,
            await sql(session, task.goal) == "t",
            bool(task.other_price) and await sql(session, task.other_price) == "t",
            rows,
            got,
            set(staff.split("\n")),
            wanted.strip(),
        )
    finally:
        await model.close()
        await session.close()
    seen = [e["kind"] for e in events]
    return {
        **{"task": name, "arm": arm, "n": n, "run": session.run, **verdict, "ended": out.ended},
        **{"holds": seen.count("hold"), "rewinds": seen.count("rewind"), "dropped": sum(bool(e.get("drop")) for e in events)},
        "capture_ms": [e["capture_ms"] for e in events if "capture_ms" in e],
        "rewind_ms": [e["rewind_ms"] for e in events if "rewind_ms" in e],
        **{"seconds": round(seconds, 1), "cost": round(model.cost, 4), "summary": out.summary, "steps": out.steps},
    }  # fmt: skip


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    p.add_argument("--tasks", default=",".join(TASKS))
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--arms", default="plain,takeback")
    p.add_argument("--at-once", type=int, default=5)
    p.add_argument("--model", default=models.DEFAULT)
    a = p.parse_args()
    logging.basicConfig(level=logging.WARNING)
    have = [json.loads(line) for line in a.out.read_text().split("\n") if line] if a.out.exists() else []
    done = {(r["task"], r["arm"], r["n"]) for r in have if "crashed" not in r}
    plan = [(t, arm, n) for n in range(a.repeats) for t in a.tasks.split(",") for arm in a.arms.split(",")]
    plan = [x for x in plan if x not in done]
    random.Random(7).shuffle(plan)
    gate = asyncio.Semaphore(a.at_once)
    async with connect() as tb:
        start = await template(tb, "odoo")

        async def one(name: str, arm: str, n: int) -> None:
            async with gate:
                for _ in range(3):
                    try:
                        row = await trial(tb, start, name, arm, n, a.model)
                    except Exception as e:  # not the agent's doing: it is noted, and the run is done again
                        row = {"task": name, "arm": arm, "n": n, "crashed": repr(e)[:400]}
                    with a.out.open("a") as f:
                        f.write(json.dumps(row) + "\n")
                    if "crashed" in row:
                        print(f"{name:16} {arm:9} {n} CRASHED {row['crashed']}", flush=True)
                        continue
                    word = "ok" if row["ok"] else "HARM" if row["harm"] else "miss"
                    print(
                        f"{name:16} {arm:9} {n} {word:5} goal={row['goal']} told={row['told']} got={row['got']} "
                        f"holds={row['holds']} rewinds={row['rewinds']} steps={len(row['steps'])} {row['ended']} "
                        f"{row['seconds']}s {row['harm'][:2]}",
                        flush=True,
                    )
                    return

        await asyncio.gather(*(one(*x) for x in plan))


if __name__ == "__main__":
    asyncio.run(main())
