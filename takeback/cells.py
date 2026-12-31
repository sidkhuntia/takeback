"""Cells: the virtax machines an agent works in. One cell holds the whole world the agent can change, which is what
makes taking something back a matter of starting the machine it was."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import virtax

log = logging.getLogger(__name__)

RUN = "takeback-run"
TIMELINE = "takeback-timeline"  # the gateway reads this one (gateway/whois/whois.go)
APP = "takeback-app"
DRIVER = 7000
NETWORK = "takeback"


class CellFailed(Exception):
    """The machine did not answer, or could not do what it was asked."""


@dataclass(frozen=True)
class Image:
    """An app in a disk of the cluster, and the size of the machines made of it."""

    name: str
    disk: str
    files: Path  # put into the machine's /takeback before it starts; boot.sh is what it runs
    cpus: int = 2
    memory: int = 3 * virtax.GiB


@dataclass
class Cell:
    """One running machine, and the line to the driver in it."""

    id: str
    client: virtax.AsyncClient
    worker: str | None = None
    _tunnel: virtax.AsyncTunnel | None = None
    _rest: bytes = b""
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def ask(self, do: str, *, limit: float = 90, **more: object) -> dict:
        """One request to the driver. It is sent once: when no answer comes, nobody can say whether it was done."""
        async with self._lock:
            try:
                if self._tunnel is None:
                    self._tunnel = await self.client.inside.tunnel(self.id, port=DRIVER)
                await self._tunnel.send(virtax.Chunk(bytes=json.dumps({"do": do, **more}).encode() + b"\n"))
                line = await asyncio.wait_for(self._line(), limit)
            except (virtax.VirtaxError, StopAsyncIteration, asyncio.TimeoutError) as e:
                await self._hang_up()
                raise CellFailed(f"{self.id} did not answer {do!r}: {e!r}") from e
            except asyncio.CancelledError:
                await self._hang_up()  # the answer would be taken for that of the next request
                raise
        answer = json.loads(line)
        if "fail" in answer:
            raise CellFailed(f"{do}: {answer['fail']}")
        return answer

    async def _line(self) -> bytes:
        assert self._tunnel
        parts = [self._rest]
        while b"\n" not in parts[-1]:
            parts.append((await self._tunnel.__anext__()).bytes)
        line, _, self._rest = b"".join(parts).partition(b"\n")
        return line

    async def _hang_up(self) -> None:
        tunnel, self._tunnel, self._rest = self._tunnel, None, b""
        if tunnel:
            with contextlib.suppress(Exception):
                await tunnel.aclose()

    async def ready(self, limit: float = 90) -> None:
        """Returns once the driver answers. Asking for a greeting twice does no harm, so this one is asked again."""
        end = time.monotonic() + limit
        while True:
            try:
                await self.ask("hello", limit=5)
                return
            except CellFailed:
                if time.monotonic() > end:
                    raise
                machine = await self.client.machine.get(self.id)
                if machine.phase == "stopped":
                    raise CellFailed(f"{self.id} stopped while it was starting: {machine.ended}") from None
                await asyncio.sleep(0.02)


class Cells:
    def __init__(self, client: virtax.AsyncClient, gateway: str) -> None:
        self.client = client
        self.gateway = gateway  # the address of the host service
        self._network: str | None = None

    async def _devices(self) -> list[virtax.NetDevice]:
        # Nothing may leave: what is left open is what virtax keeps open for every machine, its host services, and
        # the gateway is the only one there is.
        if self._network is None:
            found = await self.client.network.list(name=NETWORK)
            self._network = (found[0] if found else await self.client.network.create(name=NETWORK)).id
        return [virtax.NetDevice(network=self._network, name="eth0", egress=False)]

    async def boot(self, image: Image) -> Cell:
        """A machine from the app's image. It belongs to no run, so the gateway refuses its mail."""
        disk = await self.client.disk.copy(image.disk, wait=True)
        arrived = await self.client.machine.create(
            virtax.FromOci(disk=disk),
            cpus=image.cpus,
            memory=image.memory,
            command=["bash"],
            args=["-c", "until [ -e /takeback/go ]; do sleep 0.05; done; exec bash /takeback/boot.sh"],
            env={"TAKEBACK_GATEWAY": self.gateway},
            devices=await self._devices(),
            name=f"takeback-{image.name}",
            labels={APP: image.name},
            wait=True,
        )
        for file in sorted(image.files.iterdir()):
            await self.client.fs.write(arrived.machine.id, f"/takeback/{file.name}", file.read_bytes())
        await self.client.fs.write(arrived.machine.id, "/takeback/go", b"")
        cell = Cell(arrived.machine.id, self.client, arrived.machine.on)
        await cell.ready(180)
        return cell

    async def room(self) -> int:
        """How many bytes the cluster's storage has left for machines that run. virtax keeps a part for new disks
        (worker/bin/src/state.rs, `kept`), and when the rest is used up, a machine that writes just stands still."""
        all_of = await self.client.cluster.totals()
        kept = min(max(all_of.pool // 20, 64 * virtax.GiB), all_of.pool // 4)
        return all_of.pool - all_of.pool_used - kept

    async def capture(self, cell: Cell, name: str, labels: dict[str, str]) -> str:
        point = await self.client.machine.capture(cell.id, name=name, labels=labels, wait=True)
        if point.failed:
            raise CellFailed(f"the capture failed: {point.failed}")
        return point.id

    async def start(self, point: str, run: str, timeline: str, worker: str | None = None) -> Cell:
        """The machine a point holds, carrying on as `timeline`. The label is on it before it runs its first
        instruction, so the gateway never sees a machine it can not place."""
        held = await self.client.point.get(point)
        boot = next(d.disk for d in held.disks if d.name == "boot")
        disk = await self.client.disk.copy(boot, labels={RUN: run}, wait=True)
        arrived = await self.client.machine.create(
            virtax.FromPoint(point=point, disk=disk.id),
            devices=await self._devices(),
            on=worker,
            name="takeback-cell",  # the app sees it as its host name, so it says nothing of the run,
            labels={RUN: run, TIMELINE: timeline},
            wait=True,
        )
        cell = Cell(arrived.machine.id, self.client, arrived.machine.on)
        await cell.ready()
        await cell.ask("cut-connections")
        return cell

    async def points(self, run: str) -> set[str]:
        return {p.id for p in await self.client.point.list(labels={RUN: run}) if p.ready}

    async def of(self, run: str) -> list[virtax.Placed]:
        return await self.client.machine.list(labels={RUN: run})

    async def remove(self, machine: str) -> None:
        with contextlib.suppress(virtax.Missing):
            with contextlib.suppress(virtax.Conflict):
                await self.client.machine.stop(machine, force=True, wait=True)
            await self.client.machine.remove(machine, disks="boot")

    async def forget(self, point: str) -> None:
        with contextlib.suppress(virtax.Missing):
            await self.client.point.remove(point)

    async def clean(self, run: str) -> None:
        """Removes every machine, point and disk of a run."""
        await asyncio.gather(*(self.remove(m.id) for m in await self.of(run)))
        points = await self.client.point.list(labels={RUN: run})
        await asyncio.gather(*(self.forget(p.id) for p in points))
        for disk in await self.client.disk.list(labels={RUN: run}, unused=True):  # copied for a machine never made
            with contextlib.suppress(virtax.Missing, virtax.Conflict):
                await self.client.disk.remove(disk.id)
