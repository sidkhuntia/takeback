"""What Take-back needs in a cluster, and how it gets there."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import virtax

from takeback.cells import APP, RUN, Cells, Image
from takeback.gateway import Gateway

ADDRESS = "10.64.255.25"  # where every machine finds the gateway; virtax gives this address to no machine
STORE = "takeback"
SECRET = "gateway-key"

STANZA = """\
[[cluster.host_services]]
name = "takeback"
at = "{address}"
image = "{image}"
config = {{ relay = {{ at = "{relay}", idempotency_header = "{header}" }}, failpoints = {failpoints} }}
variables = {{ TAKEBACK_KEY = {{ store = "{store}", name = "{secret}" }} }}
"""


def key_file() -> Path:
    return Path(os.environ.get("TAKEBACK_HOME", Path.home() / ".takeback")) / "gateway-key"


def key() -> str:
    """The key that decides over mail: from TAKEBACK_KEY, or the file that `takeback setup` makes."""
    if given := os.environ.get("TAKEBACK_KEY"):
        return given
    path = key_file()
    if not path.exists():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.touch(0o600)
        path.write_text(secrets.token_urlsafe(32))
    return path.read_text().strip()


def app(name: str) -> ModuleType:
    return importlib.import_module(f"apps.{name}.app")


@dataclass
class Takeback:
    client: virtax.AsyncClient
    cells: Cells
    gateway: Gateway


@contextlib.asynccontextmanager
async def connect() -> AsyncIterator[Takeback]:
    """The cluster and the gateway in it. VIRTAX_API and VIRTAX_API_KEY say which, as for virtax's own tools."""
    address = os.environ.get("TAKEBACK_GATEWAY", ADDRESS)
    async with virtax.AsyncClient() as client, Gateway(f"http://{address}:8025", key()) as gateway:
        yield Takeback(client, Cells(client, address), gateway)


async def stanza(image: str, relay: str, header: str, failpoints: bool) -> str:
    """Puts the gateway's key in the cluster's secrets, and gives the lines that cluster.toml needs."""
    async with virtax.AsyncClient() as client:
        stores = [s for s in await client.secret.list_stores() if s.name == STORE]
        value = key().encode()
        if stores:
            store = stores[0]
            await client.secret.set(store, SECRET, value)
        else:
            store = await client.secret.create_store(name=STORE, secrets={SECRET: value})
    return STANZA.format(
        address=ADDRESS,
        image=image,
        relay=relay,
        header=header,
        failpoints=str(failpoints).lower(),
        store=store.id,
        secret=SECRET,
    )


def template_name(name: str) -> str:
    return f"takeback-{name}"


async def make_template(tb: Takeback, name: str, image: str, say=print) -> str:
    """Boots the app once and keeps it as a point, signed in and warm, for every run to start from."""
    credentials = None
    registry = image.split("/")[0]
    for c in await tb.client.registry_credential.list():
        if c.registry == registry:
            credentials = c
    say(f"making a disk of {image}")
    unfinished = [d for d in await tb.client.disk.list(name=template_name(name)) if not d.failed]
    disk = (
        unfinished[0]
        if unfinished
        else await tb.client.disk.from_image(image, name=template_name(name), credentials=credentials)
    )
    while not (disk.ready or disk.failed):
        await asyncio.sleep(1)
        disk = await tb.client.disk.get(disk.id)
    if disk.failed:
        raise RuntimeError(f"the image could not be made into a disk: {disk.failed}")
    say("booting it")
    cell = await tb.cells.boot(Image(name, disk.id))
    try:
        await app(name).warm(cell)
        say("capturing it")
        old = await tb.client.point.list(name=template_name(name))
        point = await tb.cells.capture(cell, template_name(name), {APP: name})
        for p in old:
            await tb.cells.forget(p.id)
    finally:
        await tb.cells.remove(cell.id)
    await tb.client.disk.remove(disk.id)
    return point


async def template(tb: Takeback, name: str) -> str:
    points = [p for p in await tb.client.point.list(name=template_name(name)) if p.ready]
    if not points:
        raise SystemExit(f"there is no template of {name} yet: run `takeback template {name} IMAGE`")
    return points[0].id


async def clean(tb: Takeback) -> int:
    """Removes the machines and points of every run, whoever left them."""
    machines = [m for m in await tb.client.machine.list() if RUN in m.labels]
    points = [p for p in await tb.client.point.list() if RUN in p.labels]
    for run in {m.labels[RUN] for m in machines} | {p.labels[RUN] for p in points}:
        with contextlib.suppress(LookupError):
            await tb.gateway.end(run)
        await tb.cells.clean(run)
    return len(machines) + len(points)
