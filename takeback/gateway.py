"""The mail gateway's control API (gateway/control/control.go), as the engine calls it."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp


class Conflict(Exception):
    """The gateway refused, because of what already happened. `mail` is the mail that is in the way, if any is."""

    def __init__(self, why: str, mail: list[dict] | None = None) -> None:
        super().__init__(why)
        self.mail = mail or []


class Gateway:
    """Each call is tried again while the gateway does not answer, because it is started again when it dies. That is
    safe for every call here: a repeated decision answers what was decided, and a capture that was cut short is
    refused, never used."""

    def __init__(self, url: str, key: str, patience: float = 40.0) -> None:
        self._url = url.rstrip("/")
        self._key = key
        self._patience = patience
        self._http: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> Gateway:
        self._http = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {self._key}"}, timeout=aiohttp.ClientTimeout(total=20)
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._http:
            await self._http.close()

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        assert self._http, "use it in `async with`"
        end = asyncio.get_running_loop().time() + self._patience
        wait = 0.05
        while True:
            try:
                async with self._http.request(method, self._url + path, json=body) as answer:
                    said = (
                        await answer.json(content_type=None) if answer.status != 403 else {"why": await answer.text()}
                    )
                    if answer.status == 409:
                        raise Conflict(said["why"], said.get("mail"))
                    if answer.status == 404:
                        raise LookupError(said["why"])
                    if answer.status >= 400:
                        raise RuntimeError(f"{method} {path}: {answer.status} {said.get('why', '')}")
                    return said
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
                if asyncio.get_running_loop().time() > end:
                    raise
                await asyncio.sleep(wait)
                wait = min(wait * 2, 1)

    async def health(self) -> None:
        await self._call("GET", "/health")

    async def begin(self) -> dict:
        return await self._call("POST", "/runs")

    async def read(self, run: str) -> dict:
        return await self._call("GET", f"/runs/{run}")

    async def end(self, run: str) -> None:
        await self._call("DELETE", f"/runs/{run}")

    async def pending(self, run: str) -> list[dict]:
        return await self._call("GET", f"/runs/{run}/pending")

    async def begin_cut(self, run: str, note: dict) -> dict:
        return await self._call("POST", f"/runs/{run}/cuts", note)

    async def complete_cut(self, cut: str, point: str) -> dict:
        return await self._call("POST", f"/cuts/{cut}/complete", {"point": point})

    async def abort_cut(self, cut: str) -> None:
        await self._call("DELETE", f"/cuts/{cut}")

    async def note(self, cut: str, note: dict) -> None:
        await self._call("PUT", f"/cuts/{cut}/note", note)

    async def accept(self, cut: str, send: list[int], drop: list[int]) -> dict:
        return await self._call("POST", f"/cuts/{cut}/decide", {"verdict": "accept", "send": send, "drop": drop})

    async def reject(self, cut: str) -> dict:
        return await self._call("POST", f"/cuts/{cut}/decide", {"verdict": "reject"})

    async def undo(self, cut: str) -> dict:
        return await self._call("POST", f"/cuts/{cut}/undo")

    async def resolve(self, mail: int, arrived: bool) -> None:
        await self._call("POST", f"/mail/{mail}/resolve", {"arrived": arrived})

    async def failpoint(self, name: str, nth: int = 1) -> None:
        await self._call("POST", "/failpoint", {"name": name, "nth": nth})
