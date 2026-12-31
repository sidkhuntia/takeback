"""What the session does when the cluster's storage gets full."""

import asyncio
from types import SimpleNamespace

import pytest
import virtax

from takeback.cells import CellFailed
from takeback.session import Session


class Full:
    """A pool in which each point takes a gigabyte."""

    def __init__(self, room: int) -> None:
        self.left, self.gone = room * virtax.GiB, []

    async def room(self) -> int:
        return self.left

    async def forget(self, point: str) -> None:
        self.gone.append(point)
        self.left += virtax.GiB


def session(cells: Full, kept: list) -> Session:
    return Session(cells, None, SimpleNamespace(), "run", None, "t", "0/0", _kept=kept)  # type: ignore[arg-type]


def test_the_oldest_undo_goes_first():
    cells, kept = Full(-1), [("c1", "p1"), ("c2", "p2"), ("c3", "p3")]
    asyncio.run(session(cells, kept)._make_room())
    assert cells.gone == ["p1", "p2"]
    assert kept == [("c3", "p3")]


def test_it_says_that_there_is_no_room():
    with pytest.raises(CellFailed, match=r"storage has 0\.0 GiB left"):
        asyncio.run(session(Full(-3), [("c1", "p1")])._make_room(patience=0))
