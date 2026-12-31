"""Test 3: the engine is killed before and after each of its calls, and another process takes over.

    engine_killed.py               all of it
    engine_killed.py one VERDICT N one run in a process that dies at its Nth step; odd is before a call, even after
    engine_killed.py resume VERDICT RUN

See results/PASSMARKS.md.
"""

import asyncio
import functools
import os
import signal
import sys

from takeback.cells import RUN, Cell, Cells
from takeback.gateway import Gateway
from takeback.session import NotNow, Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, left, open_delivery, ship, state, together, until_sent

steps = 0


def die_at(n: int) -> None:
    """Makes the process kill itself at its nth step, where every call to the gateway, to virtax and to the machine
    is two: before it is made, and after it was answered."""

    def deadly(owner: type, name: str) -> None:
        call = getattr(owner, name)

        def step(when: str) -> None:
            global steps
            steps += 1
            if steps == n:
                print("dies", when, name, flush=True)
                os.kill(os.getpid(), signal.SIGKILL)

        @functools.wraps(call)
        async def wrapped(*args, **kwargs):
            step("before")
            try:
                return await call(*args, **kwargs)
            finally:
                step("after")

        setattr(owner, name, wrapped)

    for owner, names in {
        Gateway: ("begin", "begin_cut", "complete_cut", "accept", "reject", "pending", "end"),
        Cells: ("capture", "start", "remove", "forget"),
        Cell: ("ask",),
    }.items():
        for name in names:
            deadly(owner, name)


async def finish(session: Session, verdict: str) -> None:
    """Does what is left to do, wherever the run is."""
    book = await session.gateway.read(session.run)
    if verdict == "reject" and any(c["state"] == "rewound" for c in book["cuts"]):
        return
    if session.hold and not (len(session.hold.mail) == 1 and not session.hold.warnings):
        await session.reject()  # half done
    if not session.hold:
        if await state(session) == "done":
            await until_sent(session)
            return
        await open_delivery(session)
        await ship(session)
    if verdict == "reject":
        await session.reject()
    else:
        await session.accept()
        await until_sent(session)


async def one(verdict: str, n: int) -> None:
    begin = Gateway.begin

    async def and_say(self):
        first = await begin(self)
        print("run", first["run"], flush=True)
        return first

    Gateway.begin = and_say
    die_at(n)
    async with connect() as tb:
        session = await Session.start(tb.cells, tb.gateway, app("odoo"), await template(tb, "odoo"))
        await finish(session, verdict)
        await session.close()
    print("steps", steps)


async def resume(verdict: str, run: str) -> None:
    async with connect() as tb:
        try:
            session = await Session.recover(tb.cells, tb.gateway, app("odoo"), run, await template(tb, "odoo"))
        except NotNow:  # it died while it was tidying up
            await tb.cells.clean(run)
            return
        await finish(session, verdict)
        await session.close()


async def process(*args: str) -> str:
    p = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "tests.live.engine_killed", *args),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(p.communicate(), 150)
    except asyncio.TimeoutError:
        p.kill()
        return "timed out"
    return out.decode()


def said(out: str, word: str) -> str:
    return next((line[len(word) + 1 :] for line in out.split("\n") if line.startswith(word + " ")), "")


async def trial(tb, verdict: str, n: int, results: Results) -> dict:
    out = await process("one", verdict, str(n))
    run, died = said(out, "run"), said(out, "dies")
    row = {"verdict": verdict, "step": n, "died": died, "run": run}
    if run and died:
        after = await process("resume", verdict, run)
        if after:
            row["trouble"] = after[-600:]
    elif not died and not said(out, "steps"):
        row["trouble"] = out[-600:]
    book = await tb.gateway.read(run) if run else {"mail": []}
    row["remains"] = (
        len(await tb.cells.of(run))
        + len(await tb.client.point.list(labels={RUN: run}))
        + len(await tb.client.disk.list(labels={RUN: run}))
        if run
        else 0
    )
    results.line(**row)
    return {**row, "book": book, "steps": int(said(out, "steps") or 0)}


async def main() -> None:
    part, parts = (int(x) for x in (sys.argv[1] if len(sys.argv) > 1 else "0/1").split("/"))
    results = Results("engine_killed" + (f"_{part}" if parts > 1 else ""))
    async with connect() as tb:
        await alone(tb)
        counts = await asyncio.gather(*(process("one", v, "0") for v in ("accept", "reject")))
        plan = [
            (v, n)
            for v, out in zip(("accept", "reject"), counts, strict=True)
            for n in range(1, int(said(out, "steps")) + 1)
        ]
        results.line(steps={v: int(said(out, "steps")) for v, out in zip(("accept", "reject"), counts, strict=True)})
        rows = await together(6, [trial(tb, v, n, results) for v, n in plan[part::parts]])
        world = await delivered()
        broken = [repr(r) for r in rows if isinstance(r, BaseException)] + [
            r["trouble"] for r in rows if isinstance(r, dict) and "trouble" in r
        ]
        rows = [r for r in rows if isinstance(r, dict)]
        dead = [r for r in rows if r["died"] and r["run"]]
        results.check(f"every run was taken up and finished {broken[:2]}", not broken)
        for verdict, want in (("accept", 1), ("reject", 0)):
            of = [r for r in dead if r["verdict"] == verdict]
            wrong = [(r["step"], len(left(r["book"], world))) for r in of if len(left(r["book"], world)) != want]
            results.check(f"{len(of)} runs that {verdict} delivered {want} each {wrong[:5]}", bool(of) and not wrong)
        results.check("nothing is left in the cluster", not any(r["remains"] for r in rows))
    results.end()


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["one", verdict, n]:
            asyncio.run(one(verdict, int(n)))
        case ["resume", verdict, run]:
            asyncio.run(resume(verdict, run))
        case _:
            asyncio.run(main())
