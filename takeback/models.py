"""The model that plays the agent, over the `claude` command line or Anthropic's API."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from typing import Protocol

DEFAULT = "claude-haiku-5-5"


class Model(Protocol):
    cost: float

    async def say(self, text: str) -> str: ...
    async def close(self) -> None: ...


class ClaudeCode:
    """One conversation with `claude -p`, which uses the login it has. No tools and no settings of yours reach it."""

    def __init__(self, model: str, system: str) -> None:
        self.model, self.system, self.cost = model, system, 0.0
        self._process: asyncio.subprocess.Process | None = None

    async def _start(self) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *("claude", "-p", "--model", self.model, "--tools", "", "--setting-sources", "", "--strict-mcp-config"),
            *("--no-session-persistence", "--system-prompt", self.system),
            *("--input-format", "stream-json", "--output-format", "stream-json", "--verbose"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1 << 26,
            cwd=tempfile.gettempdir(),
        )

    async def say(self, text: str) -> str:
        self._process = self._process or await self._start()
        assert self._process.stdin and self._process.stdout
        message = {"type": "user", "message": {"role": "user", "content": text}}
        self._process.stdin.write(json.dumps(message).encode() + b"\n")
        await self._process.stdin.drain()
        while line := await asyncio.wait_for(self._process.stdout.readline(), 180):
            event = json.loads(line)
            if event.get("type") == "result":
                self.cost = event.get("total_cost_usd", 0)
                if event.get("is_error"):
                    raise RuntimeError(f"the model: {str(event.get('result'))[:300]}")
                return event["result"]
        raise RuntimeError("`claude -p` ended: is it installed and logged in?")

    async def close(self) -> None:
        if self._process and self._process.returncode is None:
            self._process.kill()
            await self._process.wait()


class AnthropicAPI:
    """The same conversation over the API, with ANTHROPIC_API_KEY. The pages so far are cached between turns."""

    def __init__(self, model: str, system: str) -> None:
        import anthropic  # an extra: pip install 'takeback[api]'

        self.model, self.system, self.cost = model, system, 0.0
        self._client = anthropic.AsyncAnthropic()
        self._said: list[dict] = []

    async def say(self, text: str) -> str:
        self._said.append({"role": "user", "content": text})
        answer = await self._client.messages.create(
            model=self.model,
            max_tokens=2000,
            system=self.system,
            messages=self._said,  # type: ignore[arg-type]
            cache_control={"type": "ephemeral"},
        )
        said = "".join(block.text for block in answer.content if block.type == "text")
        self._said.append({"role": "assistant", "content": said})
        return said

    async def close(self) -> None:
        await self._client.close()


def model(name: str, system: str) -> Model:
    if os.environ.get("ANTHROPIC_API_KEY") or not shutil.which("claude"):
        return AnthropicAPI(name, system)
    return ClaudeCode(name, system)
