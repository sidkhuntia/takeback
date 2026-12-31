"""The screen: a page that shows an agent at work, and asks a person whether what it did may stand.

Everything the page shows comes from one list of events. A page that is opened late gets the list from the start, and
the list is also written to a folder that the same page can play back later, with no server and no cluster.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import shutil
import time
from collections.abc import Awaitable
from pathlib import Path

import aiohttp
from aiohttp import web

from takeback import agent, models
from takeback.gateway import Conflict
from takeback.session import Hold, NotNow, Session
from takeback.setup import Takeback, app, template

log = logging.getLogger(__name__)

SCREEN = Path(__file__).with_name("screen")


class Tape:
    """The events of one run, in memory for the pages that watch, and on disk for later."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.events: list[dict] = []
        self.more = asyncio.Condition()
        self._began = time.monotonic()
        self._waking: set[asyncio.Task] = set()
        folder.mkdir(parents=True)
        (folder / "shots").mkdir()

    def add(self, kind: str, **data: object) -> None:
        event = {"n": len(self.events), "at": round(time.monotonic() - self._began, 2), "kind": kind, **data}
        if shot := event.pop("shot", None):
            event["shot"] = f"shots/{event['n']}.jpg"
            (self.folder / event["shot"]).write_bytes(base64.b64decode(shot))
        self.events.append(event)
        with (self.folder / "events.jsonl").open("a") as f:
            f.write(json.dumps(event) + "\n")
        task = asyncio.ensure_future(self._wake())
        self._waking.add(task)
        task.add_done_callback(self._waking.discard)

    async def _wake(self) -> None:
        async with self.more:
            self.more.notify_all()


class Desk:
    """One agent at a time, and the person who decides."""

    def __init__(
        self, tb: Takeback, app_name: str, model: str, tapes: Path, ask: str = "all", inbox: str | None = None
    ) -> None:
        self.tb, self.app_name, self.model, self.tapes, self.ask, self.inbox = tb, app_name, model, tapes, ask, inbox
        self.tape: Tape | None = None
        self.session: Session | None = None
        self._deciding = asyncio.Lock()
        self._decided: asyncio.Future[str | None] | None = None
        self._work: asyncio.Task | None = None

    @property
    def busy(self) -> bool:
        return self._work is not None and not self._work.done()

    def begin(self, task: str, run: str | None = None) -> None:
        """Starts an agent on a task, on a machine of its own, or in a run whose engine is gone."""
        if self.busy:
            raise NotNow("an agent is at work: stop it first")
        self.tape = Tape(self.tapes / time.strftime("%Y-%m-%d-%H%M%S"))
        self.tape.add("task", text=task, model=self.model, ask=self.ask, inbox=bool(self.inbox))
        self._work = asyncio.create_task(self._do(task, run, self.tape))

    async def _do(self, task: str, run: str | None, tape: Tape) -> None:
        model = models.model(self.model, agent.SYSTEM)
        watch = None
        session = None
        try:
            more = {"tell": tape.add, "shots": True}
            tb, of, start = self.tb, app(self.app_name), await template(self.tb, self.app_name)
            if run:
                session = await Session.recover(tb.cells, tb.gateway, of, run, start, **more)
            else:
                session = await Session.start(tb.cells, tb.gateway, of, start, **more)
            self.session = session
            watch = asyncio.create_task(self._watch_mail(session, tape))
            if session.hold:
                await self._ask(session.hold)
            await agent.work(session, model, task, reviewer=self._ask)
        except asyncio.CancelledError:
            tape.add("stopped")
        except Exception as e:
            log.exception("the run failed")
            tape.add("failed", why=str(e)[:400])
        finally:
            await model.close()
            if watch:
                watch.cancel()

    async def _watch_mail(self, session: Session, tape: Tape) -> None:
        """Tells what became of each mail, as the gateway has it, and what arrived, as the receiving server has it."""
        said: object = None
        first: int | None = None
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
            while True:
                with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError):
                    book = await self.tb.gateway.read(session.run)
                    mail = [{k: m[k] for k in ("id", "receivers", "subject", "state")} for m in book["mail"]]
                    arrived = None
                    if self.inbox:
                        async with http.get(self.inbox) as answer:
                            everything = (await answer.json())["delivered"]
                        first = len(everything) if first is None else first  # what came before this run is not shown
                        arrived = [{k: m[k] for k in ("receivers", "subject")} for m in everything[first:]]
                    if (mail, arrived) != said:
                        said = (mail, arrived)
                        tape.add("mail", mail=mail, arrived=arrived)
                await asyncio.sleep(0.4)

    async def _ask(self, hold: Hold) -> str | None:
        """The agent's reviewer: a person at the screen, except for what they said they need not see."""
        harmless = self.ask == "mail" and not hold.mail and not hold.warnings
        if self.session and (harmless or self.ask == "never"):
            await self.session.accept()
            return None
        self._decided = asyncio.get_running_loop().create_future()
        return await self._decided

    async def decide(self, cut: str, verdict: str, send: list[int] | None, why: str | None) -> None:
        async with self._deciding:  # two people may press at once: the second is told that it is over
            session, waiting = self.session, self._decided
            if not (session and session.hold and session.hold.cut == cut):
                raise NotNow("this was decided already")
            try:
                if verdict == "accept":
                    await session.accept(send)
                else:
                    await session.reject()
                    if why and self.tape:
                        self.tape.add("why", cut=cut, why=why)
            except (Conflict, NotNow):
                raise
            except Exception as e:
                if waiting and not waiting.done():
                    waiting.set_exception(e)
                raise
            if waiting and not waiting.done():  # it is over when the agent was stopped while it waited
                waiting.set_result(why)

    async def undo(self, cut: str) -> None:
        """Only between two agents: one that is at work would not know what happened to it."""
        if self.busy:
            raise NotNow("wait until the agent is done, or stop it")
        if not self.session:
            raise NotNow("there is no run")
        async with self._deciding:
            await self.session.undo(cut)

    async def stop(self) -> None:
        if self.busy:
            assert self._work
            self._work.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._work

    async def end(self) -> None:
        """Ends the run: its machines go, and mail that nobody let go is never sent."""
        await self.stop()
        if self.session:
            session, self.session = self.session, None
            await session.close()


@web.middleware
async def only_our_page(request: web.Request, handler) -> web.StreamResponse:
    """The server listens on this computer only. That does not stop another site in the same browser from calling it,
    under its own name or under one that it points at 127.0.0.1, so both are looked at."""
    name = request.url.host
    origin = request.headers.get("Origin")
    if name not in ("127.0.0.1", "localhost", "::1") or (origin and origin != f"http://{request.host}"):
        return web.Response(status=403, text="only the page itself may ask this")
    if request.method == "POST" and request.content_type != "application/json":
        return web.Response(status=415, text="JSON only")
    return await handler(request)


def application(desk: Desk) -> web.Application:
    async def events(request: web.Request) -> web.StreamResponse:
        out = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        await out.prepare(request)
        with contextlib.suppress(ConnectionResetError):  # the page was closed
            await tell(out)
        return out

    async def tell(out: web.StreamResponse) -> None:
        tape, at = desk.tape, 0
        while True:
            if tape is not desk.tape:
                tape, at = desk.tape, 0
            new = tape.events[at:] if tape else []
            for event in new:
                await out.write(f"data: {json.dumps(event)}\n\n".encode())
            at += len(new)
            if not new:
                await out.write(b": still here\n\n")
            if tape:
                with contextlib.suppress(asyncio.TimeoutError):
                    async with tape.more:
                        if at == len(tape.events) and tape is desk.tape:
                            await asyncio.wait_for(tape.more.wait(), 1)
            else:
                await asyncio.sleep(0.5)

    async def answer(work: Awaitable[None]) -> web.Response:
        try:
            await work
        except Conflict as e:
            return web.json_response({"why": str(e), "mail": e.mail}, status=409)
        except NotNow as e:
            return web.json_response({"why": str(e)}, status=409)
        return web.json_response({})

    async def begin(request: web.Request) -> web.Response:
        task = str((await request.json())["task"]).strip()

        async def work() -> None:
            if not task:
                raise NotNow("say what the agent should do")
            if desk.busy:
                raise NotNow("an agent is at work: stop it first")
            await desk.end()
            desk.begin(task)

        return await answer(work())

    async def decide(request: web.Request) -> web.Response:
        q = await request.json()
        return await answer(desk.decide(q["cut"], q["verdict"], q.get("send"), q.get("why") or None))

    async def undo(request: web.Request) -> web.Response:
        return await answer(desk.undo((await request.json())["cut"]))

    async def stop(_: web.Request) -> web.Response:
        return await answer(desk.stop())

    async def shot(request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if not (desk.tape and name.removesuffix(".jpg").isdecimal()):
            raise web.HTTPNotFound
        return web.FileResponse(desk.tape.folder / "shots" / name)

    async def page(request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name") or "index.html"
        path = SCREEN / name
        if path.parent != SCREEN or not path.is_file():
            raise web.HTTPNotFound
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def leave(_: web.Application) -> None:
        await desk.end()

    out = web.Application(middlewares=[only_our_page])
    out.add_routes(
        [
            web.get("/events", events),
            web.post("/begin", begin),
            web.post("/decide", decide),
            web.post("/undo", undo),
            web.post("/stop", stop),
            web.get("/shots/{name}", shot),
            web.get("/", page),
            web.get("/{name}", page),
        ]
    )
    out.on_shutdown.append(leave)
    return out


def export(tape: Path, to: Path) -> None:
    """Makes a folder that plays a recorded run: open its index.html, from disk or from any web server."""
    events = [json.loads(line) for line in (tape / "events.jsonl").read_text().split("\n") if line]
    shutil.copytree(SCREEN, to)
    shutil.copytree(tape / "shots", to / "shots")
    (to / "recording.js").write_text("window.RECORDING = " + json.dumps(events) + ";\n")
