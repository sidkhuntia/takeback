"""The screen's server, with a session that only pretends: who may ask, who decides, and what a page is told."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from takeback.server import Desk, Tape, application, export
from takeback.session import Hold, in_words

HERE = {"Content-Type": "application/json"}


class Pretend:
    def __init__(self) -> None:
        self.hold = Hold("cut-1", {"action": "click"}, ["changes a"], [{"id": 4}], [], {}, {})
        self.did: list = []

    async def accept(self, send=None):
        await asyncio.sleep(0.01)
        self.did.append(("accept", send))
        self.hold = None

    async def reject(self):
        await asyncio.sleep(0.01)
        self.did.append(("reject",))
        self.hold = None

    async def close(self):
        self.did.append(("close",))


def with_desk(tmp_path, test):
    async def go():
        desk = Desk(SimpleNamespace(), "odoo", "m", tmp_path)  # type: ignore[arg-type]
        desk.tape, desk.session = Tape(tmp_path / "run"), Pretend()  # type: ignore[assignment]
        async with TestClient(TestServer(application(desk), host="127.0.0.1")) as page:
            await test(desk, page)

    asyncio.run(go())


def test_the_first_of_two_people_decides(tmp_path):
    async def test(desk, page):
        waiting = asyncio.create_task(desk._ask(desk.session.hold))
        await asyncio.sleep(0)
        said = await asyncio.gather(
            page.post("/decide", json={"cut": "cut-1", "verdict": "reject", "why": "no email"}),
            page.post("/decide", json={"cut": "cut-1", "verdict": "accept", "send": [4]}),
        )
        assert sorted(r.status for r in said) == [200, 409]
        assert desk.session.did == [("reject",)]
        assert await waiting == "no email"

    with_desk(tmp_path, test)


def test_a_decision_about_an_older_hold_does_nothing(tmp_path):
    async def test(desk, page):
        assert (await page.post("/decide", json={"cut": "cut-0", "verdict": "accept"})).status == 409
        assert desk.session.did == []

    with_desk(tmp_path, test)


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://evil.example", **HERE},
        {"Host": "evil.example", **HERE},  # a name that somebody else points at 127.0.0.1
        {"Content-Type": "text/plain"},  # what a form on another site can send without asking
    ],
)
def test_other_sites_can_not_decide(tmp_path, headers):
    async def test(desk, page):
        body = json.dumps({"cut": "cut-1", "verdict": "accept"})
        assert (await page.post("/decide", data=body, headers=headers)).status in (403, 415)
        assert desk.session.did == []

    with_desk(tmp_path, test)


def test_only_the_files_of_the_page_are_served(tmp_path):
    async def test(desk, page):
        assert (await page.get("/screen.js")).status == 200
        for path in ("/..%2fserver.py", "/shots/..%2fevents.jsonl", "/shots/x.jpg"):
            assert (await page.get(path)).status == 404

    with_desk(tmp_path, test)


def test_a_page_that_comes_late_is_told_everything(tmp_path):
    async def test(desk, page):
        desk.tape.add("task", text="t", shot=base64.b64encode(b"picture").decode())
        stream = await page.get("/events")
        first = json.loads((await stream.content.readline())[6:])
        assert (first["kind"], first["n"], first["shot"]) == ("task", 0, "shots/0.jpg")
        assert await (await page.get("/shots/0.jpg")).read() == b"picture"
        await stream.content.readline()
        desk.tape.add("done", summary="s")
        assert json.loads((await asyncio.wait_for(stream.content.readline(), 5))[6:])["kind"] == "done"
        stream.close()
        export(desk.tape.folder, tmp_path / "out")
        assert '"kind": "done"' in (tmp_path / "out" / "recording.js").read_text()

    with_desk(tmp_path, test)


def test_actions_in_words():
    page = {
        "page": '- main [ref=f1e1]:\n  - button "Validate \\"all\\"" [disabled] [ref=f1e2] [cursor=pointer]\n  - textbox [ref=f1e23]'
    }
    assert in_words({"action": "click", "ref": "f1e2"}, page) == 'Clicks “Validate \\"all\\"”'
    assert in_words({"action": "fill", "ref": "f1e23", "text": "5"}, page) == "Writes “5” in a textbox"
    assert in_words({"action": "click", "ref": "gone"}, page) == "Clicks the page"
    assert in_words({"action": "goto", "url": "/odoo"}, page) == "Opens /odoo"
