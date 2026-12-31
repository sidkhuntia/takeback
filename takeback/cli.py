"""The `takeback` command."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import aiohttp
import virtax

from takeback import agent, models
from takeback import setup as cluster
from takeback.session import Hold, NotNow, Session

TAPES = Path(os.environ.get("TAKEBACK_HOME", Path.home() / ".takeback")) / "runs"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="takeback", description="Undo for AI agents.")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("setup", help="put the gateway's key in the cluster, and print the lines for cluster.toml")
    c.add_argument("--image", required=True, help="the gateway's image, where the cluster can pull it")
    c.add_argument("--relay", required=True, help="the mail server that gets what is let go, as host:port")
    c.add_argument("--idempotency-header", default="", help="if that server knows one, such as Resend-Idempotency-Key")
    c.add_argument("--failpoints", action="store_true", help="for the tests: lets them kill the gateway")

    c = sub.add_parser("template", help="boot an app once and keep the machine for runs to start from")
    c.add_argument("app")
    c.add_argument("image")

    sub.add_parser("check", help="say whether the cluster, the gateway and the templates are there")

    for name, about in (("serve", "show the screen, where a person decides"), ("run", "do one task in this terminal")):
        c = sub.add_parser(name, help=about)
        c.add_argument("--app", default="odoo")
        c.add_argument("--model", default=models.DEFAULT)
        if name == "serve":
            c.add_argument("--port", type=int, default=8400)
            c.add_argument(
                "--ask",
                choices=["all", "mail", "never"],
                default="all",
                help="which holds a person decides; never keeps everything, to see what an agent does by itself",
            )
            c.add_argument("--inbox", help="where `outside` tells what arrived, to show it too")
            c.add_argument("--resume", metavar="RUN", help="take up a run whose engine is gone")
            c.add_argument("--task", help="with --resume: what the agent was doing")
        else:
            c.add_argument("task")
            c.add_argument("--ask", action="store_true", help="decide yourself; otherwise the agent does")

    c = sub.add_parser("export", help="make a folder that plays a recorded run in any browser")
    c.add_argument("run", type=Path, help=f"a folder in {TAPES}")
    c.add_argument("to", type=Path)

    sub.add_parser("clean", help="remove what every run left in the cluster, and never send their mail")
    return p


async def _setup(a: argparse.Namespace) -> None:
    print(await cluster.stanza(a.image, a.relay, a.idempotency_header, a.failpoints))
    print("# Put these lines in cluster.toml, then run `virtax-install up`.", file=sys.stderr)


async def _template(a: argparse.Namespace) -> None:
    async with cluster.connect() as tb:
        print(await cluster.make_template(tb, a.app, a.image, lambda what: print(what, file=sys.stderr, flush=True)))


async def _check(_: argparse.Namespace) -> None:
    async with cluster.connect() as tb:
        await tb.gateway.health()
        print("the gateway answers")
        points = [p for p in await tb.client.point.list() if p.name and p.name.startswith("takeback-") and p.ready]
        for p in points:
            print("template", p.name.removeprefix("takeback-"), p.id)
        if not points:
            print("no template yet: run `takeback template odoo IMAGE`")


async def _serve(a: argparse.Namespace) -> None:
    from aiohttp import web

    from takeback.server import Desk, application

    if a.resume and not a.task:
        raise SystemExit("--resume needs --task")
    async with cluster.connect() as tb:
        await tb.gateway.health()
        desk = Desk(tb, a.app, a.model, TAPES, a.ask, a.inbox)
        if a.resume:
            desk.begin(a.task, a.resume)
        runner = web.AppRunner(application(desk))
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", a.port, shutdown_timeout=2).start()
        print(f"http://127.0.0.1:{a.port}", flush=True)
        end = asyncio.Event()
        for sign in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sign, end.set)
        try:
            await end.wait()
        finally:
            await runner.cleanup()  # ends a run that is under way, too


async def _run(a: argparse.Namespace) -> None:
    def tell(kind: str, **data: object) -> None:
        match kind:
            case "say":
                print(f"\n  {data['thought']}")
            case "act":
                print(f"{data['label']}" + (f" (failed: {data['error']})" if data["error"] else ""))
            case "accept":
                print(f"  kept, {len(data['send'])} emails let go, {len(data['drop'])} deleted")  # type: ignore[arg-type]
            case "rewind":
                print(f"  taken back in {data['rewind_ms']} ms")

    async def person(hold: Hold) -> str | None:
        while True:
            answer = (await asyncio.to_thread(input, "Keep it? [y]es, [d]elete its email, [n]o: ")).strip().lower()
            if answer in ("y", "d"):
                await session.accept([] if answer == "d" else None)
                return None
            if answer == "n":
                await session.reject()
                return (await asyncio.to_thread(input, "Tell the agent why (or nothing): ")).strip() or None

    def show(kind: str, **data: object) -> None:
        tell(kind, **data)
        if kind == "hold":
            assert session.hold
            print("  HELD\n  " + agent.held_text(session.hold).replace("\n", "\n  "))

    async with cluster.connect() as tb:
        start = await cluster.template(tb, a.app)
        session = await Session.start(tb.cells, tb.gateway, cluster.app(a.app), start, tell=tell)
        session.tell = show
        model = models.model(a.model, agent.SYSTEM + ("" if a.ask else agent.HOLDS))
        try:
            out = await agent.work(session, model, a.task, reviewer=person if a.ask else None)
            if session.hold:
                await session.reject()  # it ran out of steps, and nobody accepted this
            print(f"\n{out.ended}: {out.summary}")
        finally:
            await model.close()
            await session.close()


async def _export(a: argparse.Namespace) -> None:
    from takeback.server import export

    export(a.run, a.to)
    print(a.to / "index.html")


async def _clean(_: argparse.Namespace) -> None:
    async with cluster.connect() as tb:
        print("removed", await cluster.clean(tb), "machines, points and disks")


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    a = _parser().parse_args()
    try:
        asyncio.run(globals()[f"_{a.command}"](a))
    except KeyboardInterrupt:
        pass
    except NotNow as e:
        raise SystemExit(str(e)) from None
    except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
        raise SystemExit(
            "the gateway does not answer: is it in cluster.toml, and did `virtax-install up` go well?"
        ) from None
    except virtax.VirtaxError as e:
        raise SystemExit(f"virtax: {e}") from None
