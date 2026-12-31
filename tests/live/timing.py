"""How long saving and going back take with one machine at work and nothing else: 20 deliveries, each taken back."""

import asyncio
import statistics

from takeback.session import Session
from takeback.setup import app, connect, template
from tests.live.common import Results, alone, open_delivery, ship


async def main() -> None:
    results = Results("timing")
    seen: dict[str, list[int]] = {"capture_ms": [], "rewind_ms": []}

    def tell(kind: str, **data) -> None:
        for name, values in seen.items():
            if name in data and kind != "act":
                values.append(data[name])

    async with connect() as tb:
        await alone(tb)
        session = await Session.start(tb.cells, tb.gateway, app("odoo"), await template(tb, "odoo"), tell=tell)
        try:
            await open_delivery(session)
            for _ in range(20):
                await ship(session)
                await session.reject()
        finally:
            await session.close()
    for name, values in seen.items():
        values.sort()
        results.line(measure=name, n=len(values), median=statistics.median(values), max=values[-1], all=values)
    results.end()


asyncio.run(main())
