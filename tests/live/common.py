"""What the live tests share: the outside world they count in, and the one action they all do.

They run where the engine runs, against a real cluster with a gateway that was installed with `--failpoints`, and
`outside` as its relay (see tests/live/README.md)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
import virtax

from takeback.cells import RUN
from takeback.session import Hold, Session

OUTSIDE = os.environ.get("TAKEBACK_OUTSIDE", "http://127.0.0.1:2580")
DELIVERY = 13  # WH/OUT/00008 of Odoo's demo data: Gemini Furniture gets an email when it ships


async def delivered() -> list[dict]:
    async with aiohttp.ClientSession() as http, http.get(f"{OUTSIDE}/delivered") as answer:
        return (await answer.json())["delivered"]


async def alone(tb) -> None:
    """What an earlier run left would take the room and the time of this one, and be counted as its failure."""
    left = [m.id for m in await tb.client.machine.list() if RUN in m.labels]
    if left:
        raise SystemExit(f"{len(left)} machines of other runs are there: stop them, or run `takeback clean`")


def ref(page: dict, role_and_name: str) -> str:
    """The ref of an element, looked for in an open dialog first."""
    text = page["page"]
    at = max(text.find("- dialog"), 0)
    found = re.search(re.escape(role_and_name) + r"[^\n]*?\[ref=(\w+)\]", text[at:])
    if not found:
        raise LookupError(f"{role_and_name} is not on {page['url']}")
    return found[1]


async def open_delivery(session: Session) -> None:
    assert not await session.act({"action": "goto", "url": f"/odoo/inventory/deliveries/{DELIVERY}"})


async def open_from_menu(session: Session) -> None:
    """The same delivery, by the way that makes Odoo queue its mail and not send it."""
    row = 'cell "WH/OUT/00008"'
    await session.act({"action": "goto", "url": "/odoo/inventory"})
    for what in ('link "Operations 7"', row, 'button "Operations"', 'menuitem "Deliveries"', row):
        assert not await session.act({"action": "click", "ref": ref(session.page, what)}), what


async def ship(session: Session) -> Hold:
    """Validates the delivery, which ships the goods and mails the customer, until the hold shows both."""
    for _ in range(6):
        hold = await session.act({"action": "click", "ref": ref(session.page, 'button "Validate"')})
        assert hold, f"shipping held nothing: {session.page['error']}, {session.page['url']}"
        if len(hold.mail) == 1 and not hold.warnings:
            return hold
        await session.reject()  # what the hold asks for when the mail did not come through whole
    raise AssertionError(f"shipping never went through: {hold.public()}")


async def state(session: Session) -> str:
    return (await session.cell.ask("sql", q=f"select state from stock_picking where id={DELIVERY}"))["out"]


async def until_sent(session: Session, limit: float = 60) -> None:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        mail = (await session.gateway.read(session.run))["mail"]
        if all(m["state"] not in ("released", "sending") for m in mail):
            return
        await asyncio.sleep(0.1)


def left(book: dict, world: list[dict]) -> list[dict]:
    """What the outside world got of the mail that a run handed over."""
    ids = {m["message_id"] for m in book["mail"]}
    return [d for d in world if d["message_id"] in ids]


class Results:
    """Prints and keeps one line per run, and the verdict of a test at its end."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.path = Path("results") / f"{name}.jsonl"
        self.path.write_text("")
        self.failed: list[str] = []
        self.began = time.time()
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.line(
            test=name,
            at=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            commit=commit or os.environ.get("COMMIT", ""),
        )

    def line(self, **what: object) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(what) + "\n")
        print(" ".join(f"{k}={v}" for k, v in what.items())[:400], flush=True)

    def check(self, what: str, ok: bool) -> None:
        if not ok:
            self.failed.append(what)
        self.line(check=what, passed=ok)

    def end(self) -> None:
        self.line(passed=not self.failed, failed=self.failed, seconds=round(time.time() - self.began))
        sys.exit(bool(self.failed))


async def together(limit: int, jobs) -> list:
    """Runs jobs at the same time, `limit` of them at most, and lets each finish whatever happens to the others."""
    gate = asyncio.Semaphore(limit)

    async def one(job):
        async with gate:
            return await job

    return await asyncio.gather(*(one(j) for j in jobs), return_exceptions=True)


async def sh(tb, machine: str, command: str) -> str:
    """Runs a command inside a machine and gives what it wrote."""
    out = b""
    async with await tb.client.inside.exec(machine, ["bash", "-c", command]) as running:
        await running.end()
        async for said in running:
            if isinstance(said, (virtax.Output, virtax.Errors)):
                out += said.bytes
    return out.decode()


SENDER = Path(__file__).with_name("in_machine.py")


async def sender(tb, machine: str, how: str) -> None:
    """Starts tests/live/in_machine.py inside a machine, an app that hands over a mail by hand."""
    await tb.client.fs.write(machine, "/tmp/sender.py", SENDER.read_bytes())
    await sh(tb, machine, f"rm -f /tmp/said /tmp/go; setsid python3 -u /tmp/sender.py {how} >/tmp/said 2>&1 &")


async def heard(tb, machine: str, word: str, limit: float = 20) -> str:
    """Waits until that sender has written a line that begins with a word, and gives the line."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        for line in (await sh(tb, machine, "cat /tmp/said")).split("\n"):
            if line.startswith(word):
                return line
        await asyncio.sleep(0.05)
    raise AssertionError(f"the sender never said {word!r}: {await sh(tb, machine, 'cat /tmp/said')}")
