"""One agent at work, with every action it takes held open until somebody says that it may stand.

    act     capture the machine, do the action once, and look at what was committed and what was mailed
              nothing: carry on
              something: a Hold, which must be decided before anything else happens
    accept  keep the state the machine is in, and let go the mail the reviewer was shown
    reject  go back: the ledger voids the mail and shuts out the machine, then the captured one is started

The session keeps nothing that matters. The gateway's ledger holds the tree of timelines, the cuts with their virtax
points, and every decision, and it is written before anything is done about it. `Session.recover` reads the rest of
the way from there, wherever the process before it stopped.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import ModuleType

import virtax

from takeback.cells import RUN, TIMELINE, Cell, CellFailed, Cells
from takeback.changes import parse
from takeback.gateway import Conflict, Gateway

log = logging.getLogger(__name__)

KEEP = 8  # how many accepted actions can still be undone: each keeps a point
ROOM = virtax.GiB  # what a capture may need: about 0.4 GiB for Odoo, more when an action touches much memory


class NotNow(Exception):
    """Asked for something that the state of the session does not allow."""


def in_words(action: dict, page: dict) -> str:
    """An action as a person would say it: the ref of an element becomes the name it has on the page."""
    kind, text = action["action"], str(action.get("text", ""))[:80]
    found = re.search(
        rf"- (\w+)(?: \"((?:[^\"\\]|\\.)*)\")?[^\n]*\[ref={re.escape(str(action.get('ref')))}\]", page.get("page", "")
    )
    name = re.sub("[\ue000-\uf8ff]", "", found[2] or "").strip()[:60] if found else ""
    what = f"“{name}”" if name else f"a {found[1]}" if found and found[1] != "generic" else "the page"
    match kind:
        case "click":
            return f"Clicks {what}"
        case "fill" | "type":
            return f"Writes “{text}” in {what}"
        case "press":
            return f"Presses {action.get('key')}"
        case "goto":
            return f"Opens {action.get('url')}"
        case "back":
            return "Goes back a page"
    return kind.capitalize()


@dataclass
class Hold:
    """An action that stored or mailed something, and waits to be decided."""

    cut: str
    action: dict
    changes: list[str]
    mail: list[dict]
    warnings: list[str]
    before: dict  # the page as it was
    after: dict  # the page as it is
    late: bool = False  # it showed only after the action had looked finished

    def public(self) -> dict:
        return {
            "cut": self.cut,
            "action": self.action,
            "changes": self.changes,
            "mail": [{k: m[k] for k in ("id", "receivers", "subject")} for m in self.mail],
            "warnings": self.warnings,
            "late": self.late,
        }


@dataclass
class Session:
    cells: Cells
    gateway: Gateway
    app: ModuleType
    run: str
    cell: Cell
    timeline: str
    origin: str  # where in the database's log the run began
    page: dict = field(default_factory=dict)
    hold: Hold | None = None
    deleted: int = 0  # how many emails the last decision kept from leaving, though what made them stands
    shots: bool = False
    tell: Callable[..., None] = lambda kind, **data: None
    _cut: dict | None = None  # open, and nothing has shown yet
    _kept: list[tuple[str, str]] = field(default_factory=list)  # accepted cuts with their points, oldest first
    _behind: set[asyncio.Task] = field(default_factory=set)

    # Starting and finding the way back

    @classmethod
    async def start(cls, cells: Cells, gateway: Gateway, app: ModuleType, template: str, **more: object) -> Session:
        """A run of its own, on a machine started from the template point."""
        first = await gateway.begin()
        try:
            cell = await cells.start(template, first["run"], first["id"])
            origin = (await cell.ask("mark"))["lsn"]
        except BaseException:  # such as a cluster that is full: nobody has a session yet that could be closed
            await gateway.end(first["run"])
            await cells.clean(first["run"])
            raise
        self = cls(cells, gateway, app, first["run"], cell, first["id"], origin, **more)  # type: ignore[arg-type]
        self.page = await cell.ask("look", shot=self.shots)
        self.tell("start", run=self.run, timeline=self.timeline, machine=cell.id, shot=self.page.get("shot"))
        return self

    @classmethod
    async def recover(
        cls, cells: Cells, gateway: Gateway, app: ModuleType, run: str, template: str | None = None, **more: object
    ) -> Session:
        """Takes up a run whose session is gone, from what the ledger and the cluster say. `template` is needed only
        when it went before the run's first machine was made."""
        book = await gateway.read(run)
        live = next((t for t in book["timelines"] if t["id"] == book["live"]), None)
        if live is None:
            raise NotNow("this run has ended")
        cuts = {c["id"]: c for c in book["cuts"]}
        parent = cuts.get(live.get("parent", ""))
        mine = [m for m in await cells.of(run) if m.labels.get(TIMELINE) == live["id"] and m.wanted == "running"]
        if mine:
            cell = Cell(mine[0].id, cells.client, mine[0].on)
            await cell.ready()
            await cell.ask("cut-connections")
        elif parent:  # it was decided to go back, and nobody got to do it
            cell = await cells.start(parent["point"], run, live["id"])
        elif template and not cuts:
            cell = await cells.start(template, run, live["id"])
        else:
            raise CellFailed("the first machine of this run is gone, and there is no point to start it from")
        self = cls(cells, gateway, app, run, cell, live["id"], "", **more)  # type: ignore[arg-type]
        for m in await cells.of(run):  # those of abandoned timelines, and one that was asked for in the last moment
            if m.id != cell.id:
                await cells.remove(m.id)
        here = [c for c in book["cuts"] if c["timeline"] == live["id"]]
        for c in here:
            if c["state"] == "capturing":
                await gateway.abort_cut(c["id"])
        there = await cells.points(run)
        self._kept = [
            (c["id"], c["point"]) for c in book["cuts"] if c["state"] == "accepted" and c.get("point") in there
        ]
        self.origin = (
            next((c["note"]["origin"] for c in book["cuts"] if c["note"].get("origin")), None)
            or (await cell.ask("mark"))["lsn"]
        )
        self.page = await cell.ask("look", shot=self.shots)
        self.tell("recover", run=run, timeline=self.timeline, machine=cell.id, shot=self.page.get("shot"))
        still_open = next((c for c in here if c["state"] == "open"), None)
        if still_open:
            # The action may have been done, in part or whole, or not at all. What it left behind says which.
            self._cut = still_open
            await self._look(late=False, before={"url": still_open["note"].get("url", ""), "title": "", "page": ""})
        return self

    # An action

    async def act(self, action: dict) -> Hold | None:
        """Does one action of the agent. Afterwards `page` is what it sees, and the Hold, if there is one, what has to
        be decided first. When something of the action before shows only now, that is held, and this one is not done."""
        if self.hold:
            raise NotNow("decide on the last action first")
        if self._cut:
            if await self._look(late=True, before=self.page):
                return self.hold
            await self._let_stand()
        if action["action"] == "wait":  # does nothing, so there is nothing to take back
            self.page = await self.cell.ask("act", a=action, shot=self.shots)
            self.tell("wait", shot=self.page.get("shot"))
            return None
        began = time.monotonic()
        cut = self._cut = await self._capture(action)
        captured = time.monotonic()
        before = self.page
        label = in_words(action, before)
        self.tell("capture", cut=cut["id"], label=label, capture_ms=round((captured - began) * 1000))
        self.page = await self.cell.ask("act", a=action, shot=self.shots)
        done = time.monotonic()
        self.tell(
            "act",
            cut=cut["id"],
            action=action,
            label=label,
            error=self.page.get("error"),
            box=self.page.get("box"),
            shot=self.page.get("shot"),
            capture_ms=round((captured - began) * 1000),
            act_ms=round((done - captured) * 1000),
        )
        return await self._look(late=False, before=before)

    async def _capture(self, action: dict) -> dict:
        await self._make_room()
        lsn = (await self.cell.ask("mark"))["lsn"]
        note = {"action": action, "lsn": lsn, "origin": self.origin, "url": self.page.get("url", "")}
        for attempt in range(3):
            cut = await self.gateway.begin_cut(self.run, note)
            try:
                point = await self.cells.capture(self.cell, cut["id"], {RUN: self.run})
            except BaseException:
                await self.gateway.abort_cut(cut["id"])
                raise
            try:
                return await self.gateway.complete_cut(cut["id"], point)
            except Conflict:  # mail may have been answered during the capture, so it is no clean cut
                log.warning("capture %d of %s was cut short", attempt + 1, self.run)
                self._later(self.cells.forget(point))
        raise CellFailed("three captures in a row were cut short")

    async def _make_room(self, patience: float = 60) -> None:
        """Gives up the oldest undo first when the storage gets full. A machine that finds it full stands still in
        the middle of something, so it is better not to begin."""
        end = time.monotonic() + patience
        while (room := await self.cells.room()) < ROOM:
            if self._kept:
                _, point = self._kept.pop(0)
                await self.cells.forget(point)
            elif time.monotonic() > end:
                raise CellFailed(
                    f"the cluster's storage has {max(room, 0) / virtax.GiB:.1f} GiB left for running machines, and a "
                    f"capture may need {ROOM // virtax.GiB}: remove points or machines, or make the pool larger"
                )
            else:
                await asyncio.sleep(0.5)  # others may be tidying up

    async def _look(self, *, late: bool, before: dict) -> Hold | None:
        """What was committed and mailed since the open cut."""
        assert self._cut
        lines = (await self.cell.ask("changes", since=self._cut["note"]["lsn"]))["changes"]
        rows = [change for _, line in lines if (change := parse(line))]
        warnings = await self.app.mail_settled(self.cell, rows)
        mail = await self.gateway.pending(self.run)
        changes = self.app.describe(rows)
        if not (changes or mail or warnings):
            return None
        self.hold = Hold(self._cut["id"], self._cut["note"]["action"], changes, mail, warnings, before, self.page, late)
        self.tell("hold", **self.hold.public())
        return self.hold

    async def _let_stand(self) -> None:
        """Closes a cut that nothing came of. There is nothing to undo, so its point goes."""
        cut, self._cut = self._cut, None
        assert cut
        await self.gateway.accept(cut["id"], [], [])
        self._later(self.cells.forget(cut["point"]))

    # Deciding

    def _held(self) -> Hold:
        if not self.hold:
            raise NotNow("nothing is waiting to be decided")
        return self.hold

    async def accept(self, send: list[int] | None = None) -> dict:
        """Keeps what was done. Of the mail that was shown, `send` names what to let go, and the rest is dropped; all
        of it goes unless it is given."""
        hold = self._held()
        shown = [m["id"] for m in hold.mail]
        send = shown if send is None else send
        if unknown := set(send) - set(shown):
            raise NotNow(f"mail {sorted(unknown)} is not part of this decision")
        drop = [m for m in shown if m not in send]
        await self.gateway.accept(hold.cut, send, drop)
        assert self._cut
        self._kept.append((hold.cut, self._cut["point"]))
        for _, point in self._kept[:-KEEP]:
            self._later(self.cells.forget(point))
        self._kept = self._kept[-KEEP:]
        self.hold = self._cut = None
        self.deleted = len(drop)
        self.tell("accept", cut=hold.cut, send=send, drop=drop)
        return self.page

    async def reject(self) -> dict:
        """Takes it back: the machine is again the one it was before the action."""
        hold = self._held()
        began = time.monotonic()
        # From here on the old machine can mail nothing, and a crash can not bring it back.
        out = await self.gateway.reject(hold.cut)
        assert self._cut
        await self._go_to(out["child"], self._cut["point"], hold.cut, began)
        return self.page

    async def undo(self, cut: str | None = None) -> dict:
        """Goes back to before an action that was accepted: the last one, or the one named. The gateway refuses when
        a mail sent since may have left."""
        if self.hold:
            raise NotNow("decide on the last action first")
        if not self._kept:
            raise NotNow("there is no accepted action to undo")
        cut = cut or self._kept[-1][0]
        at = next((i for i, (c, _) in enumerate(self._kept) if c == cut), None)
        if at is None:
            raise NotNow("this action can not be undone any more")
        began = time.monotonic()
        out = await self.gateway.undo(cut)
        point = self._kept[at][1]
        for _, newer in self._kept[at + 1 :]:
            self._later(self.cells.forget(newer))
        self._kept = self._kept[:at]
        await self._go_to(out["child"], point, cut, began)
        return self.page

    async def _go_to(self, child: dict, point: str, cut: str, began: float) -> None:
        old, self.hold, self._cut = self.cell, None, None
        self.timeline = child["id"]
        self.cell = await self.cells.start(point, self.run, child["id"], old.worker)
        self.page = await self.cell.ask("look", shot=self.shots)
        self.tell(
            "rewind",
            cut=cut,
            timeline=self.timeline,
            machine=self.cell.id,
            shot=self.page.get("shot"),
            rewind_ms=round((time.monotonic() - began) * 1000),
        )
        self._later(self.cells.remove(old.id))
        self._later(self.cells.forget(point))

    # Ending

    async def review(self) -> dict:
        """Everything that is different from when the run began, and the mail that was let go. An undecided action was
        never accepted, so it is taken back first."""
        if self.hold:
            await self.reject()
        if self._cut:
            if await self._look(late=True, before=self.page):
                return {"hold": self.hold}
            await self._let_stand()
        lines = (await self.cell.ask("changes", since=self.origin))["changes"]
        rows = [change for _, line in lines if (change := parse(line))]
        gone = ("released", "sending", "sent", "unknown")
        book = await self.gateway.read(self.run)
        mail = [m for m in book["mail"] if m["state"] in gone]
        return {"hold": None, "changes": self.app.describe(rows), "mail": mail, "mark": len(rows)}

    async def close(self) -> None:
        """Ends the run and removes what it had in the cluster. Mail that nobody let go is never sent."""
        await self.gateway.end(self.run)
        await self.settle()
        await self.cells.clean(self.run)
        self.tell("end")

    def _later(self, work) -> None:
        """Tidying up, which nobody has to wait for. What it misses, `Cells.clean` finds by its labels."""

        async def quietly() -> None:
            try:
                await work
            except Exception as e:
                log.warning("tidying up: %r", e)

        task = asyncio.create_task(quietly())
        self._behind.add(task)
        task.add_done_callback(self._behind.discard)

    async def settle(self) -> None:
        while self._behind:
            await asyncio.gather(*self._behind)
