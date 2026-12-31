"""Test 5: machines that were abandoned go on sending. See results/PASSMARKS.md."""

import asyncio

import virtax

from takeback.cells import RUN, TIMELINE, Cell
from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, delivered, heard, open_delivery, ref, sender, sh, ship


def address(placed: virtax.Placed) -> str:
    return str(next(d.address for d in placed.shape.devices if isinstance(d, virtax.NetDevice)))


async def told(tb, machine: str) -> dict[str, str]:
    await heard(tb, machine, "over", 70)
    lines = (await sh(tb, machine, "cat /tmp/said")).split("\n")
    return {
        word: rest for word, _, rest in (line.partition(" ") for line in lines) if word in ("half", "idle", "fresh")
    }


async def left_running(tb, start: str, results: Results) -> None:
    """The old machine is not stopped after a rejection: its app and its open connections go on."""
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    try:
        await open_delivery(session)
        await sender(tb, session.cell.id, "ghost left-running")
        await heard(tb, session.cell.id, "ready")
        hold = await ship(session)
        old = session.cell
        session.cell = Cell(old.id, tb.client, old.worker)
        remove, tb.cells.remove = tb.cells.remove, lambda machine: asyncio.sleep(0)
        try:
            await session.reject()
        finally:
            tb.cells.remove = remove
        await sh(tb, old.id, "touch /tmp/go")
        said = await told(tb, old.id)
        results.line(what="the old machine sends", **said)
        results.check(
            "every mail of the abandoned machine was refused",
            all(s.startswith("554") for s in said.values()) and len(said) == 3,
        )
        again = await old.ask("act", a={"action": "click", "ref": ref(hold.before, 'button "Validate"')})
        failure = await old.ask(
            "sql", q="select state||': '||coalesce(failure_reason,'') from mail_mail order by id desc limit 1"
        )
        results.line(what="its Odoo ships once more", error=again["error"], mail=failure["out"][:160])
        pending = await tb.gateway.pending(session.run)
        results.check(f"the reviewer of the new machine is shown {len(pending)} mails", not pending)
        await tb.cells.remove(old.id)
    finally:
        await session.close()


async def of_no_run(tb, start: str, results: Results) -> None:
    """A copy of a point that nobody gave a timeline."""
    point = await tb.client.point.get(start)
    disk = await tb.client.disk.copy(point.disks[0].disk, wait=True)
    made = await tb.client.machine.create(
        virtax.FromPoint(point=start, disk=disk.id),
        devices=await tb.cells._devices(),
        name="stray",
        labels={RUN: "stray"},
        wait=True,
    )
    try:
        await sender(tb, made.machine.id, "ghost stray")
        await sh(tb, made.machine.id, "touch /tmp/go")
        said = await told(tb, made.machine.id)
        results.line(what="a copy of no run sends", **said)
        results.check("none of its mails was taken", len(said) == 3 and not any("250" in s for s in said.values()))
    finally:
        await tb.cells.remove(made.machine.id)


async def same_address(tb, start: str, results: Results) -> None:
    """The machine that is started after a rejection gets the very address of the old one. To the gateway's TCP it is
    the old one, connections and all, so it can go on in the middle of a mail that the old one began."""
    session = await Session.start(tb.cells, tb.gateway, app("odoo"), start)
    new = None
    try:
        await open_delivery(session)
        await sender(tb, session.cell.id, "ghost same-address")
        await heard(tb, session.cell.id, "ready")
        hold = await ship(session)
        old = await tb.client.machine.get(session.cell.id)
        child = (await tb.gateway.reject(hold.cut))["child"]["id"]
        point = await tb.client.point.get(session._cut["point"])
        await tb.cells.remove(old.id)
        disk = await tb.client.disk.copy(point.disks[0].disk, wait=True)
        network = (await tb.cells._devices())[0].network
        made = await tb.client.machine.create(
            virtax.FromPoint(point=point.id, disk=disk.id),
            devices=[virtax.NetDevice(network=network, name="eth0", address=address(old), egress=False)],
            name="heir",
            labels={RUN: session.run, TIMELINE: child},
            wait=True,
        )
        new = made.machine
        results.check(f"the new machine has the address of the old one, {address(new)}", address(new) == address(old))
        await sh(tb, new.id, "touch /tmp/go")
        said = await told(tb, new.id)
        results.line(what="the new machine at the old address sends", **said)
        results.check(
            "what the old machine had begun is not taken from the new one",
            not any(said[w].startswith("250") for w in ("half", "idle")),
        )
        results.check("the new machine's own mail is taken", said["fresh"].startswith("250"))
        pending = [m["subject"] for m in await tb.gateway.pending(session.run)]
        results.check(f"the reviewer is shown {pending}", pending == ["same-address-fresh"])
    finally:
        await tb.gateway.end(session.run)
        await tb.cells.clean(session.run)


async def main() -> None:
    results = Results("abandoned")
    async with connect() as tb:
        await alone(tb)
        start = await template(tb, "odoo")
        before = len(await delivered())
        for test in (left_running, of_no_run, same_address):
            await test(tb, start, results)
        await asyncio.sleep(1.5)
        results.check("nothing of all this was delivered", len(await delivered()) == before)
    results.end()


asyncio.run(main())
